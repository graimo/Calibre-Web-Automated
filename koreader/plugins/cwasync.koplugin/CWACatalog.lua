local Client = require("CWALibraryClient")
local Index = require("CWACatalogIndex")
local Views = require("CWACatalogViews")
local Library = require("CWALibrary")
local Notebook = require("CWANotebook")
local Collections = require("CWALibraryCollections")
local Status = require("CWALibraryStatus")
local Blitbuffer = require("ffi/blitbuffer")
local Button = require("ui/widget/button")
local ButtonDialog = require("ui/widget/buttondialog")
local CenterContainer = require("ui/widget/container/centercontainer")
local ConfirmBox = require("ui/widget/confirmbox")
local DataStorage = require("datastorage")
local Device = require("device")
local Geom = require("ui/geometry")
local ImageWidget = require("ui/widget/imagewidget")
local InputDialog = require("ui/widget/inputdialog")
local LuaSettings = require("luasettings")
local Menu = require("ui/widget/menu")
local NetworkMgr = require("ui/network/manager")
local Notification = require("ui/widget/notification")
local ReadCollection = require("readcollection")
local RenderImage = require("ui/renderimage")
local Size = require("ui/size")
local TextViewer = require("ui/widget/textviewer")
local Trapper = require("ui/trapper")
local UIManager = require("ui/uimanager")
local VerticalGroup = require("ui/widget/verticalgroup")
local md5 = require("ffi/sha2").md5
local ffiutil = require("ffi/util")
local T = ffiutil.template
local util = require("util")
local _ = require("gettext")

local Catalog = {}
local storage = LuaSettings:open(DataStorage:getSettingsDir() .. "/cwa-catalog.lua")
local Z_RESULTS = "cwasync_zlibrary_results"
local CATALOG_REFRESH_INTERVAL = 5 * 60
local REMOTE_INK_BACKGROUND = Blitbuffer.Color8(0xEE)
local fetching, local_files
local remote_covers, cover_order = {}, {}
local choose

local function notify(text)
    Notification:notify(text, Notification.SOURCE_ALWAYS_SHOW)
end

local function configuration(plugin)
    local settings = plugin.settings
    local server = Client.serverAddress(settings.server)
    if server and settings.username and settings.password then
        return { server = server, username = settings.username, password = settings.password },
            md5(server .. "\n" .. settings.username)
    end
end

local function text(value)
    return type(value) == "string" and value or ""
end

local function format(book)
    for _, item in ipairs(type(book.formats) == "table" and book.formats or {}) do
        if type(item) == "table" and text(item.format):upper() == "EPUB" then return item end
    end
end

local function authors(book)
    return type(book.authors) == "table" and table.concat(book.authors, ", ") or text(book.author)
end

local function fold(value)
    return util.stringLower(value)
end

local function searchPrompt(title, old_query, search, description)
    local dialog
    dialog = InputDialog:new{
        title = title,
        input = old_query,
        description = description or _("Title or author"),
        buttons = {{
            { text = _("Cancel"), id = "close", callback = function() UIManager:close(dialog) end },
            { text = _("Search"), is_enter_default = true, callback = function()
                local query = dialog:getInputText():match("^%s*(.-)%s*$")
                UIManager:close(dialog)
                search(query)
            end },
        }},
    }
    UIManager:show(dialog)
    dialog:onShowKeyboard()
end

local function menu(title, rows, options)
    options = options or { items_max_lines = 3 }
    options.title = title
    options.item_table = rows
    options.width = Device.screen:getWidth()
    options.height = options.height or Device.screen:getHeight()
    options.covers_fullscreen = true
    options.is_borderless = true
    options.is_popout = false
    options.onMenuSelect = function(_, item)
        if item.callback then item.callback() end
        return true
    end
    options.onMenuHold = function(_, item)
        if item.hold then item.hold() end
        return true
    end
    local view = Menu:new(options)
    UIManager:show(view)
    return view
end

local function background(task, callback)
    if fetching then
        notify(_("A catalog request is already running."))
        return
    end
    fetching = true
    Trapper:wrap(function()
        local ok, completed, result, err, status, code = pcall(Trapper.dismissableRunInSubprocess,
            Trapper, task, {})
        fetching = nil
        callback(ok and completed and result or nil, err, status, code, ok and not completed)
    end)
end

local function openBook(plugin, path)
    local ui = plugin.ui
    if plugin.closed then return end
    if ui.document then
        if ui.document.file ~= path then ui:switchDocument(path) end
    else
        require("apps/reader/readerui"):showReader(path)
    end
end

local function editShelves(plugin, book, changed, previous, change)
    local config, key = configuration(plugin)
    if not config or not NetworkMgr:isConnected() then
        notify(_("Connect to Wi-Fi to edit CWA shelves."))
        return
    end
    background(function() return Client.catalogShelves(config, book.id, change) end, function(result, _error, status)
        local _config, current_key = configuration(plugin)
        if plugin.closed or current_key ~= key then return end
        if type(result) ~= "table" or result.uuid ~= book.uuid or type(result.shelves) ~= "table" then
            notify(status == 404 and _("This book or the shelf service is unavailable.")
                or _("Could not update CWA shelves."))
            return
        end
        local rows, names, view = {}, {}
        for _, shelf in ipairs(result.shelves) do
            if type(shelf.name) == "string" then
                if shelf.included then names[#names + 1] = shelf.name end
                rows[#rows + 1] = {
                    text = shelf.name,
                    mandatory = shelf.included and "✓" or nil,
                    dim = not shelf.editable,
                    callback = function()
                        if shelf.editable then
                            editShelves(plugin, book, changed, view, {
                                id = shelf.id, uuid = book.uuid, included = not shelf.included,
                            })
                        end
                    end,
                }
            end
        end
        book.shelves = names
        storage:flush()
        if change then
            Library.refreshBookCollections(plugin, book)
            if changed then changed() end
        end
        if #rows == 0 then rows[1] = { text = _("Create a shelf in CWA to add books to it.") } end
        if previous and not UIManager:isWidgetShown(previous) then return end
        if previous then UIManager:close(previous) end
        view = menu(_("CWA shelves"), rows)
    end)
end

local function editFinished(plugin, book, changed)
    local config, key = configuration(plugin)
    if not config or not NetworkMgr:isConnected() then
        notify(_("Connect to Wi-Fi to edit CWA reading status."))
        return
    end
    local was_finished = book.read_status == "finished"
    background(function()
        return Client.syncFinished(config, {{
            id = book.id, uuid = book.uuid, finished = not was_finished, expected = was_finished,
        }})
    end, function(result, _error, status)
        local _config, current_key = configuration(plugin)
        if plugin.closed or current_key ~= key then return end
        local state = type(result) == "table" and type(result.books) == "table" and result.books[1]
        if type(state) ~= "table" or state.uuid ~= book.uuid or type(state.finished) ~= "boolean" then
            notify(status == 404 and _("This book or the reading status service is unavailable.")
                or _("Could not update CWA reading status."))
            return
        end
        book.read_status = state.finished and "finished" or "unread"
        storage:flush()
        local saved = Library.setFinishedLocal(plugin, book, state.finished)
        if saved then Library.refreshBookCollections(plugin, book) end
        if changed then changed() end
        notify(not saved and _("Saved in CWA. Could not update the Kindle book yet.")
            or (state.finished and _("Marked as read in CWA.") or _("Marked as unread in CWA.")))
    end)
end

local function shareBook(plugin, book, selected)
    local config, key = configuration(plugin)
    if not config or not NetworkMgr:isConnected() then
        notify(_("Connect to Wi-Fi to share a CWA book."))
        return
    end
    background(function()
        return Client.catalogShare(config, book.id, book.uuid, selected and selected.id)
    end, function(result, _error, status, _code, cancelled)
        local _config, current_key = configuration(plugin)
        if plugin.closed or current_key ~= key or cancelled then return end
        if type(result) ~= "table" or result.uuid ~= book.uuid then
            if status == 403 or status == 404 then
                notify(_("Sharing is unavailable for this book."))
            else
                notify(selected and _("Could not share the book in CWA.")
                    or _("Could not load CWA users."))
            end
            return
        end
        if selected then
            notify(result.recipient_id == selected.id and T(_("Shared with %1."), selected.name)
                or _("Could not share the book in CWA."))
            return
        end
        local rows, picker = {}, nil
        for _index, account in ipairs(type(result.recipients) == "table" and result.recipients or {}) do
            if type(account.id) == "number" and text(account.name) ~= "" then
                rows[#rows + 1] = { text = account.name, callback = function()
                    UIManager:show(ConfirmBox:new{
                        text = T(_("Share “%1” with %2?"), text(book.title), account.name),
                        ok_text = _("Share book"),
                        ok_callback = function()
                            local _current, confirm_key = configuration(plugin)
                            if plugin.closed or confirm_key ~= key then return end
                            UIManager:close(picker)
                            shareBook(plugin, book, account)
                        end,
                    })
                end }
            end
        end
        if #rows == 0 then
            notify(_("There are no other CWA users to share this book with."))
            return
        end
        picker = menu(_("Share with"), rows)
    end)
end

local function showBook(plugin, book, details, changed, local_path)
    local path = local_path or Library.localPath(plugin, book)
    local edition = format(book)
    local body = {}
    if authors(book) ~= "" then body[#body + 1] = authors(book) end
    if text(book.series) ~= "" then body[#body + 1] = book.series end
    if details and type(details.languages) == "table" and #details.languages > 0 then
        body[#body + 1] = table.concat(details.languages, ", ")
    end
    if details and text(details.publisher) ~= "" then body[#body + 1] = details.publisher end
    if edition and type(edition.size) == "number" then
        body[#body + 1] = T(_("EPUB · %1 MiB"), string.format("%.1f", edition.size / 1024 / 1024))
    end
    if not path and not edition then
        body[#body + 1] = _("An EPUB is required to download this book to Kindle.")
    end
    if type(book.shelves) == "table" and #book.shelves > 0 then
        body[#body + 1] = T(_("Shelves: %1"), table.concat(book.shelves, ", "))
    end
    if text(book.shared_by) ~= "" then
        body[#body + 1] = T(_("Shared by: %1"), book.shared_by)
    end
    if book.read_status == "finished" then body[#body + 1] = _("Read") end
    body[#body + 1] = path and _("On this Kindle") or _("Not downloaded")
    if details and text(details.description) ~= "" then
        body[#body + 1] = "\n" .. details.description
    end
    local viewer
    local buttons = {{ { text = _("Close"), callback = function() UIManager:close(viewer) end } }}
    if path then
        buttons[1][2] = {
            text = _("Open"),
            callback = function() UIManager:close(viewer); openBook(plugin, path) end,
        }
    elseif edition and type(edition.url) == "string" and edition.url ~= "" then
        buttons[1][2] = {
            text = _("Download"),
            callback = function()
                UIManager:close(viewer)
                Library.sync(plugin, true, book, function()
                    if not plugin.closed and changed then changed() end
                end)
            end,
        }
    end
    if path then
        buttons[2] = {{
            text = _("Highlights"),
            callback = function() UIManager:close(viewer); Notebook.showPassages(plugin, path) end,
        }}
    end
    if NetworkMgr:isConnected() then
        buttons[2] = buttons[2] or {}
        buttons[2][#buttons[2] + 1] = {
            text = _("CWA actions"),
            callback = function()
                local function action(fn)
                    return function() UIManager:close(viewer); fn(plugin, book, changed) end
                end
                local choices = {
                    { book.read_status == "finished" and _("Mark as unread") or _("Mark as read"),
                        action(editFinished) },
                    { _("CWA shelves"), action(editShelves) },
                }
                if details and details.can_share == true then
                    choices[#choices + 1] = { _("Share book"), function()
                        UIManager:close(viewer)
                        shareBook(plugin, book)
                    end }
                end
                choose(_("CWA actions"), choices)
            end,
        }
    end
    buttons[#buttons + 1] = {{text = _("Ask about this book"), callback = function()
        UIManager:close(viewer)
        require("CWAReadingAssistant").show(plugin, book)
    end}}
    viewer = TextViewer:new{
        title = text(book.title),
        title_multilines = true,
        text = table.concat(body, "\n"),
        buttons_table = buttons,
        show_menu = false,
    }
    UIManager:show(viewer)
end

local function detailsFor(plugin, catalog, book, changed, local_path)
    catalog.details = catalog.details or {}
    local previous = catalog.details[book.uuid]
    local config, key = configuration(plugin)
    local fresh = previous and os.time() - (previous.checked_at or 0) < CATALOG_REFRESH_INTERVAL
    if fresh or not config or not NetworkMgr:isConnected() then
        showBook(plugin, book, previous, changed, local_path)
        return
    end
    background(function() return Client.catalogDetails(config, book.id) end, function(details, _error, _status, _code, cancelled)
        local _config, current_key = configuration(plugin)
        if plugin.closed or current_key ~= key or cancelled then return end
        if type(details) == "table" and details.uuid == book.uuid then
            details.modified = text(book.last_modified)
            details.checked_at = os.time()
            catalog.details[book.uuid] = details
            storage:flush()
        else
            details = previous
        end
        showBook(plugin, book, details, changed, local_path)
    end)
end

local function editionFacts(book)
    local fields = {}
    for _, value in ipairs({ text(book.language), text(book.year),
            type(book.pages) == "number" and T(_("%1 pages"), book.pages) or "",
            text(book.format), text(book.size) }) do
        if value ~= "" then fields[#fields + 1] = value end
    end
    return table.concat(fields, " · ")
end

local function coverWidget(data, width, height)
    if not data then return end
    local ok, image = pcall(RenderImage.renderImageData, RenderImage, data, #data, false)
    if ok and image then
        return ImageWidget:new{ image = image, width = width, height = height, scale_factor = 0 }
    end
end

local function importExternalBook(plugin, book, changed)
    if plugin.zlibrary_import or fetching then
        notify(_("A CWA catalog request is already running."))
        return
    end
    local config, key = configuration(plugin)
    if not config then
        notify(_("Log in to CWA to import books."))
        return
    end
    if not NetworkMgr:isConnected() then
        notify(_("Connect to Wi-Fi to import this book into CWA."))
        return
    end

    local deadline = os.time() + 180
    local queued = false
    plugin.zlibrary_import = true
    notify(T(_("Downloading %1 into CWA…"), book.title))
    local function check(start)
        local _config, current_key = configuration(plugin)
        if plugin.closed or current_key ~= key then
            plugin.zlibrary_import = nil
            return
        end
        if os.time() >= deadline or not NetworkMgr:isConnected() then
            plugin.zlibrary_import = nil
            notify(_("Check the CWA library for this book, or tap Download into CWA to check again."))
            return
        end
        if fetching then
            UIManager:scheduleIn(4, check, start)
            return
        end
        background(function() return Client.importZLibrary(config, book.import_token, start) end, function(result, _error, status, code)
            local _config, active_key = configuration(plugin)
            if plugin.closed or active_key ~= key then
                plugin.zlibrary_import = nil
                return
            end
            if result and result.state == "queued" then queued = true end
            if result and (result.state == "queued" or result.state == "waiting" or result.state == "missing") then
                UIManager:scheduleIn(4, check, not queued and (start or result.state == "missing"))
                return
            end
            if not result and not status then
                -- The server can finish the transfer even if its response was interrupted.
                UIManager:scheduleIn(4, check, false)
                return
            end
            plugin.zlibrary_import = nil
            if result and result.state == "ready" and type(result.id) == "number" and type(result.uuid) == "string" then
                if result.processed ~= true then
                    notify(_("Update CWA on the server to confirm the EPUB has finished processing."))
                    return
                end
                book.cwa_book = { id = result.id, uuid = result.uuid, title = book.title }
                book.can_download = result.can_download == true
                notify(T(_("%1 was added to CWA."), book.title))
                if changed then changed() end
                Catalog.refresh(plugin, function()
                    if book.can_download and not Library.localPath(plugin, book.cwa_book) then
                        Library.sync(plugin, true, book.cwa_book, changed)
                    end
                end, book.cwa_book.uuid)
                return
            end
            local messages = {
                upload_forbidden = _("Your CWA account needs upload permission to import books."),
                epub_upload_disabled = _("EPUB uploads are disabled in CWA."),
                invalid_result = _("Search again to refresh this Z-Library result."),
                not_configured = _("Z-Library is not configured on the CWA server."),
                provider_sign_in = _("Reconnect the Z-Library account in CWA."),
                provider_limit = _("The Z-Library download limit has been reached. Try again later."),
                provider_book_unavailable = _("This edition is no longer available from Z-Library."),
                provider_invalid_epub = _("Z-Library did not return a valid EPUB."),
                provider_invalid_source = _("The file does not match the format of the selected edition."),
                conversion_disabled = _("CWA is not configured to convert this format to EPUB."),
                conversion_failed = _("CWA could not convert this edition to EPUB. Try another edition."),
                ingest_unavailable = _("CWA could not write to its import folder."),
                ingest_incomplete = _("CWA did not finish processing this book."),
            }
            local message = messages[code]
            if status == 404 and not message then message = _("Update CWA on the server to import books from Z-Library.") end
            if status == 401 then message = _("CWA rejected the login.") end
            notify(message or _("Could not add this book to CWA."))
        end)
    end
    check(true)
end

local function externalAction(plugin, book, results, changed)
    local path = book.cwa_book and Library.localPath(plugin, book.cwa_book)
    if path then return _("Open"), function() openBook(plugin, path) end end
    if book.cwa_book then
        if book.can_download then
            return _("To Kindle"), function() Library.sync(plugin, true, book.cwa_book, changed) end
        end
        return _("In CWA"), nil, _("The EPUB is in your CWA library.")
    end
    if book.import_token then
        return _("Download"), function() importExternalBook(plugin, book, changed) end
    end
    if text(book.format) ~= "" and text(book.format):upper() ~= "EPUB" then
        return _("Preview"), nil, _("This edition is available for preview only.")
    end
    local reason
    if results.import_block == "epub_upload_disabled" then
        reason = _("EPUB uploads are disabled in CWA.")
    elseif results.import_enabled == false then
        reason = _("Your CWA account needs upload permission to import books.")
    elseif results.import_enabled == nil then
        reason = _("Update CWA on the server to import books from Z-Library.")
    else
        reason = _("Z-Library did not provide a download reference for this edition.")
    end
    return _("Download"), nil, reason
end

local function showExternalBook(plugin, book, results, changed)
    local fields = {}
    if text(book.author) ~= "" then fields[#fields + 1] = book.author end
    local facts = editionFacts(book)
    if facts ~= "" then fields[#fields + 1] = facts end
    if text(book.series) ~= "" then fields[#fields + 1] = T(_("Series: %1"), book.series) end
    if text(book.publisher) ~= "" then fields[#fields + 1] = T(_("Publisher: %1"), book.publisher) end
    if text(book.isbn) ~= "" then fields[#fields + 1] = T(_("ISBN: %1"), book.isbn) end
    if book.cwa_book then
        fields[#fields + 1] = "\n" .. _("In your CWA library")
    end
    local label, action, reason = externalAction(plugin, book, results, changed)
    if reason then fields[#fields + 1] = "\n" .. reason end
    if text(book.description) ~= "" then fields[#fields + 1] = "\n" .. book.description end
    local viewer
    local buttons = {{ { text = _("Close"), callback = function() UIManager:close(viewer) end } }}
    if action then
        if not book.cwa_book then label = _("Download into CWA")
        elseif label == _("To Kindle") then label = _("Download to Kindle") end
        buttons[1][2] = { text = label, callback = function()
            UIManager:close(viewer)
            action()
        end }
    end
    viewer = TextViewer:new{
        title = text(book.title),
        title_multilines = true,
        text = table.concat(fields, "\n"),
        buttons_table = buttons,
        show_menu = false,
    }
    UIManager:show(viewer)
end

local function externalResults(plugin, query, results, page, search, edit_search, previous, cached)
    local compact = plugin.settings.zlibrary_compact == true
    local screen = Device.screen
    local per_page = compact and 8 or (screen:getHeight() >= screen:getWidth() and 4 or 3)
    local cover_h = math.min(screen:scaleBySize(74), math.floor(screen:getHeight() / (per_page + 2)))
    local cover_w = math.floor(cover_h * 2 / 3)
    local action_w = screen:scaleBySize(88)
    local rows, view = {}
    cached = cached or {}
    local cover_queue = { running = false }
    local function changed()
        if UIManager:isWidgetShown(view) then view:updateItems(nil, true) end
    end

    local function visibleCovers()
        if compact or cover_queue.running or plugin.closed or not UIManager:isWidgetShown(view)
                or not NetworkMgr:isConnected() then return end
        local first = (view.page - 1) * per_page + 1
        local queue = {}
        for index = first, math.min(first + per_page - 1, #rows) do
            local address = rows[index].cover
            if address and cached[address] == nil then queue[#queue + 1] = address end
        end
        if #queue == 0 then return end
        cover_queue.running = true
        Trapper:wrap(function()
            for _, address in ipairs(queue) do
                if plugin.closed or not UIManager:isWidgetShown(view) then break end
                if cached[address] == nil then
                    local ok, completed, data = pcall(Trapper.dismissableRunInSubprocess,
                        Trapper, function() return Client.externalCover(address) end, cover_queue, true)
                    cover_queue.dismiss_callback = nil
                    if not ok or not completed then break end
                    cached[address] = data or false
                end
                if (view.page - 1) * per_page + 1 ~= first then break end
            end
            cover_queue.running = false
            if not plugin.closed and UIManager:isWidgetShown(view) then
                view:updateItems(nil, true)
            end
        end)
    end

    if page > 1 then rows[#rows + 1] = {
        text = _("Previous results"), callback = function() search(query, page - 1, view) end,
    } end
    for _, book in ipairs(results.books) do
        local title = text(book.title)
        if title ~= "" then
            local lines = { title }
            if text(book.author) ~= "" then lines[#lines + 1] = book.author end
            if not compact then
                local facts = editionFacts(book)
                if facts ~= "" then lines[#lines + 1] = facts end
                if text(book.series) ~= "" then
                    lines[#lines + 1] = book.series
                elseif text(book.publisher) ~= "" then
                    lines[#lines + 1] = book.publisher
                end
            end
            rows[#rows + 1] = {
                text = table.concat(lines, "\n"),
                mandatory = compact and text(book.language) or nil,
                cover = type(book.cover) == "string" and book.cover or nil,
                book = book,
                callback = function() showExternalBook(plugin, book, results, changed) end,
            }
        end
    end
    if #results.books == 0 then rows[#rows + 1] = { text = _("No books match this search.") } end
    if results.more == true then rows[#rows + 1] = {
        text = _("More results"), callback = function() search(query, page + 1, view) end,
    } end
    local options = {
        name = Z_RESULTS,
        subtitle = T(_("Page %1"), page),
        items_per_page = per_page,
        items_font_size = compact and 18 or 16,
        multilines_forced = true,
        title_bar_left_icon = "appbar.menu",
        state_w = action_w + Size.padding.default,
        close_callback = function()
            if cover_queue.dismiss_callback then cover_queue.dismiss_callback() end
        end,
        updateItems = function(self, ...)
            local start = (self.page - 1) * per_page + 1
            for index = start, math.min(start + per_page - 1, #rows) do
                local row = rows[index]
                if row.book then
                    local label, action = externalAction(plugin, row.book, results, changed)
                    if label == _("Preview") then action = row.callback end
                    local button = Button:new{ text = label, width = action_w,
                        text_font_size = 13, padding_h = Size.padding.tiny, padding_v = Size.padding.small,
                        enabled = action ~= nil, callback = action }
                    local data = not compact and row.cover and cached[row.cover]
                    local image = coverWidget(data, cover_w, cover_h)
                    if data and not image then cached[row.cover] = false end
                    row.state = image and VerticalGroup:new{ align = "center",
                        CenterContainer:new{ dimen = Geom:new{ w = action_w, h = cover_h }, image }, button,
                    } or button
                end
            end
            Menu.updateItems(self, ...)
            -- Menu owns the visible widgets. Keep only encoded bytes for revisiting a page.
            for _, row in ipairs(rows) do row.state = nil end
            if view then UIManager:nextTick(visibleCovers) end
        end,
    }
    local core = package.loaded["infra/sui_core"]
    if plugin.cwa_library and core and core.fitToContentArea then core.fitToContentArea(options) end
    options.onLeftButtonTap = function()
        local function switchMode()
            plugin.settings.zlibrary_compact = not compact
            G_reader_settings:saveSetting("cwasync", plugin.settings)
            G_reader_settings:flush()
            externalResults(plugin, query, results, page, search, edit_search, view, cached)
        end
        choose(_("Z-Library results"), {
            { compact and _("Show covers and details") or _("Show compact list"), switchMode },
            { _("Edit search"), function() edit_search(query, view) end },
        })
    end
    if previous then previous:onClose() end
    view = menu(T(_("Z-Library · %1"), query), rows, options)
    if not compact then UIManager:nextTick(visibleCovers) end
end

local openZSearch

local function searchZ(plugin, filters, query, page, previous)
    if plugin.closed then return end
    if query == "" then return end
    if #query > 200 then notify(_("Enter a shorter search.")); return end
    local config = configuration(plugin)
    if not config then notify(_("Log in to CWA to search Z-Library.")); return end
    if not NetworkMgr:isConnected() then
        return notify(_("Connect to Wi-Fi to search Z-Library."))
    end
    background(function() return Client.searchZLibrary(config, query, page, filters) end, function(results, _error, status, code)
        if plugin.closed then return end
        if not results or type(results.books) ~= "table" then
            local error_text = ({
                not_configured = _("Z-Library is not configured on the CWA server."),
                provider_sign_in = _("Z-Library refused the account configured in CWA."),
                provider_limit = _("Z-Library is limiting searches. Try again later."),
            })[code]
            if status == 404 then error_text = _("Update the CWA server to search Z-Library.") end
            notify(error_text or _("Could not search Z-Library."))
            return
        end
        if not results.filters and (#filters.languages > 0 or #filters.formats ~= 1 or filters.formats[1] ~= "epub") then
            return notify(_("Update CWA on the server to filter Z-Library results."))
        end
        if not previous or UIManager:isWidgetShown(previous) then
            externalResults(plugin, query, results, page, function(value, new_page, view)
                searchZ(plugin, filters, value, new_page, view)
            end, function(value, view) openZSearch(plugin, value, filters, view) end, previous)
        end
    end)
end

local function zOption(kind, option)
    if kind == "languages" then return option[1], option[2] end
    return option, option:upper()
end

local function zFilterLabel(options, kind, selected)
    if #selected == 0 then return kind == "languages" and _("Any language") or _("All formats") end
    local key = selected[1]
    local label = kind == "languages" and key:gsub("_", " ") or key:upper()
    for _, option in ipairs(options and options[kind] or {}) do
        local value, name = zOption(kind, option)
        if value == key then label = name; break end
    end
    return #selected == 1 and label or T(_("%1 and %2 more"), label, #selected - 1)
end

local function zFilterPicker(kind, options, selected, done, cancel)
    local active, view = {}, nil
    local language = kind == "languages"
    for _, value in ipairs(selected) do active[value] = true end
    local function apply()
        local values = {}
        for _index, option in ipairs(options) do
            local value = zOption(kind, option)
            if active[value] then values[#values + 1] = value end
        end
        UIManager:close(view)
        done(values)
    end
    local function rows(query)
        local items = {
            { text = _("Apply"), callback = apply },
            { text = language and _("Any language") or _("All formats"), callback = function()
                active = {}
                apply()
            end },
        }
        if language then
            items[#items + 1] = { text = _("Find a language"), callback = function()
                searchPrompt(_("Find a language"), query, function(value)
                    view:switchItemTable(nil, rows(value), 1)
                end, _("Language name"))
            end }
        end
        local needle = util.stringLower(query)
        for _index, option in ipairs(options) do
            local value, label = zOption(kind, option)
            if needle == "" or util.stringLower(label .. " " .. value):find(needle, 1, true) then
                local item = { text = label, mandatory = active[value] and _("Selected") or "" }
                item.callback = function()
                    active[value] = not active[value] or nil
                    item.mandatory = active[value] and _("Selected") or ""
                    view:updateItems(nil, true)
                end
                items[#items + 1] = item
            end
        end
        return items
    end
    view = menu(language and _("Languages") or _("Formats"), rows(""), {
        title_bar_left_icon = "check", onLeftButtonTap = apply, close_callback = cancel,
    })
end

openZSearch = function(plugin, query, current, previous)
    local filters = { languages = current.languages, formats = current.formats }
    local options = plugin.zlibrary_filter_options
    local dialog
    local function edit(kind)
        local function show_picker(available)
            if plugin.closed or not UIManager:isWidgetShown(dialog) then return end
            local draft = dialog:getInputText()
            UIManager:close(dialog)
            zFilterPicker(kind, available[kind], filters[kind], function(values)
                filters[kind] = values
                openZSearch(plugin, draft, filters, previous)
            end, function() openZSearch(plugin, draft, filters, previous) end)
        end
        if options then return show_picker(options) end
        local config = configuration(plugin)
        if not config then return notify(_("Log in to CWA to search Z-Library.")) end
        if not NetworkMgr:isConnected() then return notify(_("Connect to Wi-Fi to load the search filters.")) end
        background(function() return Client.zlibraryFilters(config) end, function(available, _error, status)
            if plugin.closed then return end
            if not available or type(available.languages) ~= "table" or type(available.formats) ~= "table" then
                return notify(status == 404 and _("Update CWA on the server to filter Z-Library results.")
                    or _("Could not load Z-Library filters."))
            end
            plugin.zlibrary_filter_options = available
            show_picker(available)
        end)
    end
    dialog = InputDialog:new{
        title = _("Search Z-Library"), input = query, description = _("Title or author"),
        buttons = {
            {
                { text = T(_("Language · %1"), zFilterLabel(options, "languages", filters.languages)),
                    callback = function() edit("languages") end },
                { text = T(_("Format · %1"), zFilterLabel(options, "formats", filters.formats)),
                    callback = function() edit("formats") end },
            },
            {
                { text = _("Cancel"), id = "close", callback = function() UIManager:close(dialog) end },
                { text = _("Search"), is_enter_default = true, callback = function()
                    local value = dialog:getInputText():match("^%s*(.-)%s*$")
                    UIManager:close(dialog)
                    plugin.zlibrary_search_filters = filters
                    searchZ(plugin, filters, value, 1, previous)
                end },
            },
        },
    }
    UIManager:show(dialog)
    dialog:onShowKeyboard()
end

function Catalog.searchZLibrary(plugin, query)
    local filters = plugin.zlibrary_search_filters or { languages = {}, formats = {"epub"} }
    if query and query ~= "" then return searchZ(plugin, filters, query, 1) end
    openZSearch(plugin, "", filters)
end

local function shelfSection(shelf, name, label)
    return {
        name = name,
        title = label,
        includes = function(book)
            for _, item in ipairs(type(book.shelves) == "table" and book.shelves or {}) do
                if item == shelf then return true end
            end
            return false
        end,
    }
end

local AVAILABILITY = {
    { "all", _("All books") }, { "local", _("On Kindle") }, { "remote", _("CWA only") },
}
local list, loadLibrary

local function availabilityLabel(state)
    for _, filter in ipairs(AVAILABILITY) do
        if filter[1] == state.availability then return filter[2] end
    end
end

local function catalogScope(state)
    if state.query ~= "" then return T(_("Search results for %1"), state.query) end
    if state.new_only then return _("To Be Read") end
    if state.section then return state.section.title end
    if state.sharer then
        return state.sharer == true and _("Shared with me") or T(_("Shared by %1"), state.sharer)
    end
    return availabilityLabel(state)
end

choose = function(title, choices)
    local sheet = package.loaded["engines/sui_action_sheet"]
    if sheet then
        local items = {}
        for _, choice in ipairs(choices) do
            items[#items + 1] = { text = choice[1], callback = choice[2], value = choice[3] }
        end
        return sheet.show{ title = title, sections = { sheet.list(items) }, auto_close = true }
    end
    local dialog, buttons = nil, {}
    for _, choice in ipairs(choices) do
        buttons[#buttons + 1] = {{ text = choice[1], callback = function()
            UIManager:close(dialog)
            choice[2]()
        end }}
    end
    dialog = ButtonDialog:new{ title = title, buttons = buttons }
    UIManager:show(dialog)
end

local function shelfOptions(catalog)
    local seen = {}
    local function add(shelf)
        if text(shelf) ~= "" then seen[shelf] = true end
    end
    for _, shelf in ipairs(catalog.shelves or {}) do add(shelf) end
    for _, book in ipairs(catalog.books or {}) do
        for _, shelf in ipairs(type(book.shelves) == "table" and book.shelves or {}) do add(shelf) end
    end
    local names = {}
    for name in pairs(seen) do names[#names + 1] = name end
    table.sort(names, function(a, b) return fold(a) < fold(b) end)
    local options = { { _("All shelves") } }
    for _, name in ipairs(names) do
        options[#options + 1] = { name, shelfSection(name, Collections.shelfName(name), name) }
    end
    return options
end

local function sharerOptions(catalog)
    local names, seen = {}, {}
    for _, book in ipairs(catalog.books or {}) do
        local person = text(book.shared_by)
        if person ~= "" and not seen[person] then
            seen[person] = true
            names[#names + 1] = person
        end
    end
    table.sort(names, function(a, b) return fold(a) < fold(b) end)
    local options = { { _("Everyone") } }
    if #names > 0 then options[2] = { _("Shared with me"), true } end
    for _, name in ipairs(names) do options[#options + 1] = { name, name } end
    return options
end

local function matches(state, entry, reading, title, author, series)
    local book, path = entry.book, entry.local_path
    if state.new_only and reading.been_opened then return false end
    local shared_by = text(book.shared_by)
    if state.availability == "local" and not path or state.availability == "remote" and path then return false end
    if state.sharer == true and shared_by == "" or type(state.sharer) == "string" and shared_by ~= state.sharer then
        return false
    end
    local section = state.section
    if section and not section.includes(book) then
        if not (path and ReadCollection:isFileInCollection(path, section.name)) then return false end
    end
    local shelves = type(book.shelves) == "table" and table.concat(book.shelves, " ") or ""
    return state.query == "" or fold(table.concat({ title, author, series, shared_by, shelves, path or "" }, "\n"))
        :find(fold(state.query), 1, true) ~= nil
end

local function catalogActions(plugin, state, view)
    local draft = { section = state.section, availability = state.availability, sharer = state.sharer,
        new_only = state.new_only, query = "" }
    local sheet = package.loaded["engines/sui_action_sheet"]
    local window, render
    local function preview()
        if not state.catalog.books then
            return state.loading and _("Loading your library…") or _("No saved CWA catalog.")
        end
        local count = 0
        for _, entry in ipairs(Index.merge(plugin, state.catalog.books, local_files or {})) do
            local book = entry.book
            local reading = Status.bookInfo(book, entry.local_path)
            if matches(draft, entry, reading, text(book.title), authors(book), text(book.series))
                    and (not state.native or state.native:showsBook(entry.local_path, reading.status == "complete")) then
                count = count + 1
            end
        end
        return count == 1 and _("1 matching book") or T(_("%1 matching books"), count)
    end
    local function pick(title, options, key)
        local choices, items = {}, {}
        for _index, option in ipairs(options) do
            local value = option[2]
            local callback = function()
                draft[key] = value
                render()
            end
            choices[#choices + 1] = { option[1], callback }
            local current = draft[key]
            local selected = value == current or (key == "section" and value and current and value.name == current.name)
            items[#items + 1] = { text = option[1], toggle = selected == true, callback = callback }
        end
        if window then sheet.pick{ parent = window, title = title, items = items }
        else choose(title, choices) end
    end
    local function apply()
        state.section, state.availability, state.sharer = draft.section, draft.availability, draft.sharer
        state.new_only = draft.new_only
        list(plugin, state, view)
    end
    local function clear()
        draft.section, draft.availability, draft.sharer, draft.new_only = nil, "all", nil, nil
        render()
    end
    render = function()
        local shelves, availability, shared = _("CWA shelves"), _("Availability"), _("Shared by")
        local actions = {
            { _("To Be Read"), function()
                draft.new_only = not draft.new_only
                render()
            end, _("New"), draft.new_only == true },
            { shelves, function() pick(shelves, shelfOptions(state.catalog), "section") end,
                draft.section and draft.section.title or _("All shelves") },
            { availability, function()
                local modes = {}
                for _, filter in ipairs(AVAILABILITY) do modes[#modes + 1] = { filter[2], filter[1] } end
                pick(availability, modes, "availability")
            end, availabilityLabel(draft) },
            { shared, function() pick(shared, sharerOptions(state.catalog), "sharer") end,
                draft.sharer == true and _("Shared with me") or draft.sharer or _("Everyone") },
        }
        local function close()
            if window then window:close(); window = nil end
        end
        actions[#actions + 1] = state.native and { _("View and sort"), function()
            close()
            require("features/library/sui_sort_sheet").show(state.native.fm, "normal")
        end } or { _("Search Z-Library"), function() close(); Catalog.searchZLibrary(plugin) end }
        actions[#actions + 1] = { _("Refresh library"), function()
            close()
            loadLibrary(plugin, state, view, true)
        end }
        local message = preview()
        if not (sheet and sheet.pick) then
            if draft.new_only then actions[1][1] = _("To Be Read (enabled)") end
            actions[#actions + 1] = { _("Clear filters"), clear }
            actions[#actions + 1] = { _("Apply filters"), apply }
            actions[#actions + 1] = { _("Cancel"), function() end }
            return choose(_("Library filters") .. "\n" .. message, actions)
        end
        local items = {}
        for _, action in ipairs(actions) do
            items[#items + 1] = { text = action[1], value = action[3], toggle = action[4], callback = action[2] }
        end
        local clear_enabled = draft.new_only or draft.section ~= nil or draft.availability ~= "all" or draft.sharer ~= nil
        local fields = { message = message, sections = { sheet.list(items) }, footer = {
            { text = _("Clear filters"), enabled = clear_enabled, callback = clear },
            { text = _("Apply filters"), primary = true, callback = function() close(); apply() end },
        } }
        if window then
            window:update(fields)
        else
            fields.title, fields.flow = _("Library filters"), true
            window = sheet.show(fields)
        end
    end
    render()
end

local function shown(state, view)
    if state.native then return state.native:active() and state.native.fm.file_chooser == view end
    return UIManager:isWidgetShown(view)
end

local function loadCovers(plugin, view, state)
    local key = state.key
    local config, current_key = configuration(plugin)
    if view.cwa_closing or not config or key ~= current_key or not NetworkMgr:isConnected()
            or not shown(state, view) then return end
    local start = (view.page - 1) * view.perpage + 1
    local queue = {}
    for index = start, math.min(start + view.perpage - 1, #view.item_table) do
        local row = view.item_table[index]
        if row.remote and remote_covers[row.cover_key] == nil then queue[#queue + 1] = row end
        for _, member in ipairs(row.series_items or {}) do
            if member.remote and remote_covers[member.cover_key] == nil then queue[#queue + 1] = member end
        end
    end
    if #queue == 0 or view.cwa_cover_request then return end
    local page = view.page
    local request = {}
    view.cwa_cover_request = request
    Trapper:wrap(function()
        for _, row in ipairs(queue) do
            local _, active_key = configuration(plugin)
            if plugin.closed or view.cwa_closing or key ~= active_key or view.page ~= page
                    or not shown(state, view) then break end
            if remote_covers[row.cover_key] == nil then
                local ok, completed, bytes = pcall(Trapper.dismissableRunInSubprocess, Trapper,
                    function() return Client.libraryCover(config, row.book.id) end, request, true)
                request.dismiss_callback = nil
                if not ok or not completed then break end
                remote_covers[row.cover_key] = bytes or false
                cover_order[#cover_order + 1] = row.cover_key
                if #cover_order > 48 then remote_covers[table.remove(cover_order, 1)] = nil end
            end
        end
        view.cwa_cover_request = nil
        if not view.cwa_closing and shown(state, view) then
            if view.page == page then
                view.cwa_cover_finished = page
                view:updateItems(nil, true)
            else
                loadCovers(plugin, view, state)
            end
        end
    end)
end

local function catalogRows(plugin, state, getView)
    local rows = {}
    local function redraw(keep_page)
        local view = getView()
        if shown(state, view) then list(plugin, state, view, keep_page and view.page) end
    end
    local books, files = state.catalog.books or {}, local_files or {}
    local entries
    if state.local_search then
        entries = Index.localEntries(plugin, books, files, (plugin.settings.library_accounts or {})[state.key])
    else
        entries = Index.merge(plugin, books, files)
    end
    for _index, entry in ipairs(entries) do
        local book, path = entry.book, entry.local_path
        local title, author, series = text(book.title), authors(book), text(book.series)
        local reading = Status.bookInfo(book, path)
        if matches(state, entry, reading, title, author, series) then
            local edition = format(book)
            local can_download = edition and text(edition.url) ~= ""
            local shared = text(book.shared_by)
            local remote = not path
            local modified = text(book.last_modified)
            local suffix = edition and "epub" or (book.formats and book.formats[1]
                and text(book.formats[1].format):lower())
            suffix = type(suffix) == "string" and suffix:match("^%w+$") or "epub"
            local display_filename = remote and title:gsub("[/\\%c]", " ")
            local row = {
                title = title, author = author, series = series, book = book, remote = remote, is_file = true,
                cwa_shared_by = shared:find("%S") and shared:gsub("%c", " ") or nil,
                size = edition and edition.size or nil,
                modified = modified,
                finished = reading.status == "complete", reading = reading,
                path = path or ("/__cwa_catalog/" .. book.id .. "/" .. display_filename .. "." .. suffix),
                cover_key = remote and (state.key .. ":" .. book.uuid .. ":" .. text(book.last_modified)) or nil,
                text_bgcolor = remote and REMOTE_INK_BACKGROUND or nil,
            }
            local function update()
                local active, percent
                if remote then active, percent = Library.downloadProgress(book) end
                local badge = path and _("On Kindle") or (can_download and _("Download") or _("CWA only"))
                if active then badge = percent and T(_("Downloading %1%"), percent) or _("Downloading…") end
                row.badge = badge
                row.mandatory = badge
                if row.cwa_share_byline then
                    row.mandatory = T(_("%1 · %2"), row.cwa_share_byline, badge)
                    row.file_mandatory = row.mandatory
                end
                if not state.native then
                    local label = row.finished and _("Read") or (not reading.been_opened and _("New"))
                    if label then row.mandatory = T(_("%1 · %2"), badge, label) end
                    row.text = title .. (author ~= "" and "\n" .. author or "")
                        .. (shared ~= "" and "\n" .. T(_("Shared by %1"), shared) or "")
                end
                return active
            end
            local function details()
                if state.local_search then
                    local cached = state.catalog.details and state.catalog.details[book.uuid]
                    return showBook(plugin, book, cached, function() redraw(true) end, path)
                end
                detailsFor(plugin, state.catalog, book, function() redraw(true) end, path)
            end
            row.hold = details
            row.callback = function()
                local view = getView()
                if path then
                    if not state.native then UIManager:close(view) end
                    return openBook(plugin, path)
                end
                if not can_download then return details() end
                if Library.downloadProgress(book) then return end
                if not NetworkMgr:isConnected() then return notify(_("Connect to Wi-Fi to download this book.")) end
                local function poll()
                    if not shown(state, view) then return end
                    local old = row.badge
                    local active = update()
                    if old ~= row.badge then view:updateItems(nil, true) end
                    if active then UIManager:scheduleIn(1, poll) end
                end
                Library.sync(plugin, true, book, function() redraw(true) end)
                UIManager:scheduleIn(0.4, poll)
            end
            update()
            rows[#rows + 1] = row
        end
    end
    return rows
end

local function emptyLibrary(state)
    if state.local_search then return _("No matching books on this Kindle.") end
    return state.loading and _("Loading your library…")
        or (not state.catalog.books and not NetworkMgr:isConnected() and _("Connect to Wi-Fi to load the CWA catalog."))
        or _("No books match this view.")
end

local function loadSavedCatalog(state)
    local saved = state.key and storage:readSetting(state.key)
    if saved and state.catalog ~= saved then
        state.catalog = saved
        state.cached = not NetworkMgr:isConnected()
        if saved.updated_at then
            state.loaded_at, state.loading = saved.updated_at, false
        end
        return true
    end
end

list = function(plugin, state, previous, page)
    if plugin.closed then return end
    if state.native then
        state.native:refresh(not page)
        return state.native.fm.file_chooser
    end
    loadSavedCatalog(state)
    local view
    local rows = catalogRows(plugin, state, function() return view end)
    table.sort(rows, function(a, b)
        local at, bt = fold(a.title), fold(b.title)
        return at == bt and a.path < b.path or at < bt
    end)
    local count = #rows
    if count == 0 then rows[1] = { text = emptyLibrary(state), dim = true } end
    local summary = { T(_("%1 books"), count) }
    for _, filter in ipairs(AVAILABILITY) do
        if filter[1] == state.availability and filter[1] ~= "all" then summary[#summary + 1] = filter[2] end
    end
    if state.sharer then summary[#summary + 1] = state.sharer == true and _("Shared with me") or state.sharer end
    if state.query ~= "" then summary[#summary + 1] = state.query end
    if state.cached and not state.local_search then summary[#summary + 1] = _("Saved catalog") end
    local options = {
        name = "cwasync_catalog", items_max_lines = 3,
        subtitle = table.concat(summary, " · "),
        title_shrink_font_to_fit = true,
        onCWALibraryFilesChanged = function()
            UIManager:nextTick(function()
                if shown(state, view) then list(plugin, state, view, view.page) end
            end)
        end,
    }
    if not state.search_only then
        options.title_bar_left_icon = "appbar.menu"
        options.onLeftButtonTap = function() catalogActions(plugin, state, view) end
    end
    if previous then UIManager:close(previous) end
    view = menu(state.search_only and _("Search results") or catalogScope(state), rows, options)
    state.view = view
    if page and page > 1 and view.page_num > 1 then view:onGotoPage(math.min(page, view.page_num)) end
    return view
end

local function saveCatalog(cache_key, books, shelves)
    local old = storage:readSetting(cache_key) or {}
    local catalog = { books = books, shelves = shelves, details = {}, updated_at = os.time() }
    for _, book in ipairs(books) do
        local detail = old.details and old.details[book.uuid]
        if detail and detail.modified == text(book.last_modified) then catalog.details[book.uuid] = detail end
    end
    storage:saveSetting(cache_key, catalog)
    storage:flush()
    return catalog
end

loadLibrary = function(plugin, state, view, explicit)
    if plugin.closed or state.fetching or not shown(state, view) then return end
    local config, key = configuration(plugin)
    if state.key ~= key then return end
    if explicit and config and not NetworkMgr:isConnected() then
        NetworkMgr:runWhenOnline(function()
            if NetworkMgr:isConnected() then loadLibrary(plugin, state, view, true) end
        end)
        return
    end
    if fetching then
        state.fetching = true
        UIManager:scheduleIn(1, function()
            state.fetching = false
            loadLibrary(plugin, state, state.native and state.native.fm.file_chooser or view, explicit)
        end)
        return
    end
    local online = not state.local_search and config and NetworkMgr:isConnected()
    state.fetching = true
    background(function()
        local body, _error, status
        if online then body, _error, status = Client.fetch(config, true) end
        return { body = body, status = status, files = Index.scan(local_files or {}) }
    end, function(result)
        local _config, current = configuration(plugin)
        if plugin.closed or key ~= current then return end
        state.fetching, state.loading, state.loaded_at = false, false, os.time()
        if result then
            local_files = result.files
            local books, _decode_error, shelves
            if result.body then books, _decode_error, shelves = Client.decodeFeed(result.body) end
            if books then state.catalog = saveCatalog(key, books, shelves) end
            state.cached = state.catalog.books ~= nil and not books
            if online and not books and (explicit or not state.cached) then
                notify(result.status == 401 and _("CWA rejected the login.") or _("Could not refresh the CWA catalog."))
            end
        end
        if state.native then
            if state.native:active() then
                state.native:refresh()
            end
            return
        end
        local function redraw()
            local current_view = state.view
            if plugin.closed or not current_view or not shown(state, current_view) then return end
            local top = UIManager:getTopmostVisibleWidget()
            if top ~= current_view then
                if top and not top.covers_fullscreen then UIManager:scheduleIn(0.6, redraw) end
                return
            end
            list(plugin, state, current_view, current_view.page)
        end
        redraw()
    end)
end

local function newState(plugin)
    local config, key = configuration(plugin)
    local catalog = key and storage:readSetting(key) or {}
    return { catalog = catalog, key = key, query = "", availability = "all", loading = true,
        cached = catalog.books ~= nil and (not config or not NetworkMgr:isConnected()) }
end

local function openCatalogView(plugin, state, previous)
    local view = list(plugin, state, previous)
    UIManager:nextTick(function() loadLibrary(plugin, state, view) end)
    return view, state
end

function Catalog.connected(plugin)
    local state = plugin.cwa_library
    if NetworkMgr:isConnected() and state and not state.fetching and state.native:active()
            and (state.cached or not state.loaded_at or os.time() - state.loaded_at >= CATALOG_REFRESH_INTERVAL) then
        loadLibrary(plugin, state, state.native.fm.file_chooser)
    end
end

function Catalog.searchLibrary(plugin, query, previous, submitted)
    local function search(value)
        if plugin.closed or value == "" then return end
        local state = newState(plugin)
        state.query, state.search_only = value, true
        openCatalogView(plugin, state, previous)
    end
    if submitted and query and query ~= "" then return search(query) end
    searchPrompt(_("Search my library"), query or "", search)
end

function Catalog.searchLocal(plugin, query)
    if plugin.closed or query == "" then return end
    local state = newState(plugin)
    state.query, state.search_only, state.local_search = query, true, true
    state.availability, state.loading = "local", false
    local view = list(plugin, state)
    -- Linked and downloaded copies already have paths. A cold index also needs
    -- to recognize other local copies by their checksums, without fetching the feed.
    if not local_files and state.catalog.books and #state.catalog.books > 0 then
        UIManager:nextTick(function() loadLibrary(plugin, state, view) end)
    end
    return view
end

function Catalog.refresh(plugin, on_refreshed, imported_uuid)
    if plugin.closed then return end
    local config, key = configuration(plugin)
    if not config then return notify(_("Log in to CWA to browse your library.")) end
    if not NetworkMgr:isConnected() then
        if imported_uuid then
            local state = plugin.cwa_library
            if state and state.key == key then state.loaded_at = nil end
            return
        end
        NetworkMgr:runWhenOnline(function()
            if NetworkMgr:isConnected() then Catalog.refresh(plugin, on_refreshed) end
        end)
        return
    end
    local attempts = 0
    local function refresh()
        local _config, current_key = configuration(plugin)
        if current_key ~= key or (plugin.closed and not imported_uuid) then return end
        if imported_uuid and fetching then
            UIManager:scheduleIn(1, refresh)
            return
        end
        attempts = attempts + 1
        background(function() return Client.fetch(config, true) end, function(body, _error, status)
            local _, active_key = configuration(plugin)
            if active_key ~= key or (plugin.closed and not imported_uuid) then return end
            local books, _decode_error, shelves
            if body then books, _decode_error, shelves = Client.decodeFeed(body) end
            local state = not plugin.closed and plugin.cwa_library
            local ready = not imported_uuid
            if imported_uuid and books then
                for _, book in ipairs(books) do
                    if book.uuid == imported_uuid then ready = true; break end
                end
            end
            if not (books and ready) then
                if imported_uuid then
                    if attempts < 3 and status ~= 401 and NetworkMgr:isConnected() then
                        UIManager:scheduleIn(2, refresh)
                    elseif state and state.key == key then
                        state.loaded_at = nil
                    end
                else
                    notify(status == 401 and _("CWA rejected the login.") or _("Could not refresh the CWA catalog."))
                end
                return
            end
            local catalog = saveCatalog(key, books, shelves)
            if state and state.key == key then
                loadSavedCatalog(state)
                state.native:refresh()
            end
            if on_refreshed then on_refreshed(catalog) end
        end)
    end
    refresh()
end

function Catalog.show(plugin)
    if plugin.closed then return end
    local state = plugin.cwa_library
    if state and configuration(plugin) then
        local home = package.loaded["screens/sui_homescreen"]
        if home and home._instance then home.close() end
        state.native:goHome()
        return state.native:refresh(true)
    end
    return openCatalogView(plugin, newState(plugin))
end

function Catalog.isConfigured(plugin)
    return configuration(plugin) ~= nil
end

function Catalog.installLibraryTab(plugin)
    if plugin.closed or plugin.ui.document or plugin.cwa_library then return end
    local state = newState(plugin)
    local function readActiveCatalog()
        local _, key = configuration(plugin)
        if state.key ~= key then
            local next_state = newState(plugin)
            state.catalog, state.key, state.cached = next_state.catalog, next_state.key, next_state.cached
            state.loaded_at, state.fetching, state.loading = nil, false, true
            state.section, state.availability, state.sharer, state.new_only = nil, "all", nil, nil
            return true
        end
        return loadSavedCatalog(state)
    end
    local function scheduleLoad()
        if state.fetching or (state.loaded_at and os.time() - state.loaded_at < CATALOG_REFRESH_INTERVAL) then return end
        state.fetching = true
        UIManager:nextTick(function()
            state.fetching = false
            loadLibrary(plugin, state, state.native.fm.file_chooser)
        end)
    end
    local bridge = Views.install(plugin, {
        enabled = function() return not plugin.closed and configuration(plugin) ~= nil end,
        rows = function(view)
            readActiveCatalog()
            scheduleLoad()
            return catalogRows(plugin, state, function() return view end)
        end,
        on_title_update = function()
            -- SimpleUI can return to an already open Library without rebuilding its rows.
            if readActiveCatalog() then UIManager:nextTick(function() state.native:refresh() end) end
            scheduleLoad()
        end,
        covers = function(view)
            if view.cwa_cover_finished ~= view.page then loadCovers(plugin, view, state) end
            view.cwa_cover_finished = nil
        end,
        scope = function() return catalogScope(state) end,
        empty = function() return emptyLibrary(state) end,
        filters = function()
            if not configuration(plugin) then return notify(_("Log in to CWA to browse your library.")) end
            catalogActions(plugin, state, state.native.fm.file_chooser)
        end,
    }, remote_covers)
    if bridge then
        state.native = bridge
        plugin.cwa_library = state
        local core = package.loaded["infra/sui_core"]
        if core and core.BarInjection then
            core.BarInjection.register{ id = Z_RESULTS, widget_name = Z_RESULTS, is_pageable = true }
        end
        plugin.restore_library_tab = function()
            bridge:close()
            if core and core.BarInjection then core.BarInjection.unregister(Z_RESULTS) end
            plugin.cwa_library = nil
        end
    end
end

function Catalog.installSearch(plugin)
    local searcher = plugin.ui.filesearcher
    if plugin.ui.document or not searcher or not searcher.onShowFileSearch then return end
    -- SimpleUI 3.1.1 calls this instance method for its magnifying glass.
    -- Resolve the original at tap time so it includes SimpleUI's class wrapper.
    local instance_method = rawget(searcher, "onShowFileSearch")
    local function showSearch(self, search_string)
        local function searchFiles()
            local original = instance_method or getmetatable(self).onShowFileSearch
            return original(self, search_string)
        end
        if plugin.closed or search_string ~= nil then
            return searchFiles()
        end
        require("CWAReadingAssistant").show(plugin)
        return true
    end
    searcher.onShowFileSearch = showSearch
    plugin.restore_file_search = function()
        if searcher.onShowFileSearch == showSearch then
            searcher.onShowFileSearch = instance_method
        end
    end
end

function Catalog.activeBook(plugin)
    local path = plugin.ui.document and plugin.ui.document.file
    if not path then return end
    local state = newState(plugin)
    for _, book in ipairs(state.catalog.books or {}) do
        if Library.localPath(plugin, book) == path then return book end
    end
end

function Catalog.assistantSource(plugin, card, key, leave_chat)
    if card.kind == "external" then
        return showExternalBook(plugin, card, {import_enabled = card.import_block ~= "upload_forbidden", import_block = card.import_block})
    elseif (card.kind == "passage" or card.kind == "selection") and card.book_id and type(card.text) == "string" and card.text:find("%S") and card.uuid then
        local id = {id=card.book_id, uuid=card.uuid}
        local function findBook(catalog)
            for _, entry in ipairs(catalog.books or {}) do
                if entry.id == id.id and entry.uuid == id.uuid then return entry end
            end
        end
        local viewer
        local function visible()
            local _, active_key = configuration(plugin)
            return not plugin.closed and active_key == key and UIManager:isWidgetShown(viewer)
        end
        local function read()
            if not visible() then return end
            local path = Library.localPath(plugin, id)
            if not path then return notify(_("This EPUB is unavailable on the Kindle.")) end
            UIManager:close(viewer)
            if leave_chat then leave_chat() end
            require("CWAAnnotationVisit").openExcerpt(plugin, path, card.text, true)
        end
        local function download(catalog)
            if not visible() then return end
            local book = findBook(catalog)
            if not book or not format(book) then return notify(_("This EPUB is no longer available.")) end
            Library.sync(plugin, true, book, read)
        end
        local action = {text=_("Read passage"), callback=read}
        if not Library.localPath(plugin, id) then
            action = {text=_("Download and read passage"), callback=function() Catalog.refresh(plugin, download) end}
        end
        local buttons = {{{text=_("Close"), callback=function() UIManager:close(viewer) end}, action},
            {{text=_("Book details"), callback=function()
                Catalog.refresh(plugin, function(catalog)
                    if not visible() then return end
                    local book = findBook(catalog)
                    if not book then return notify(_("This book is no longer available.")) end
                    UIManager:close(viewer)
                    detailsFor(plugin, catalog, book)
                end)
            end}}}
        viewer = TextViewer:new{title=card.chapter or card.title, text=card.text, show_menu=false, buttons_table=buttons}
        return UIManager:show(viewer)
    elseif card.kind == "note" then
        local viewer
        viewer = TextViewer:new{title = card.title, text = table.concat({text(card.chapter), text(card.text), text(card.note)}, "\n\n"),
            buttons_table = {{{text = _("Close"), callback = function() UIManager:close(viewer) end},
                {text = _("Open highlight"), callback = function() UIManager:close(viewer); Notebook.showSource(plugin, card, key) end}}}}
        return UIManager:show(viewer)
    elseif card.book_id then
        local function open(catalog)
            for _, book in ipairs(catalog.books or {}) do
                if book.id == card.book_id and book.uuid == card.uuid then return detailsFor(plugin, catalog, book) end
            end
            notify(_("This book is no longer available."))
        end
        if card.text then
            local viewer
            viewer = TextViewer:new{title = card.chapter or card.title, text = card.text, buttons_table = {{
                {text = _("Close"), callback = function() UIManager:close(viewer) end},
                {text = _("Book details"), callback = function() UIManager:close(viewer); Catalog.refresh(plugin, open) end}}}}
            return UIManager:show(viewer)
        end
        return Catalog.refresh(plugin, open)
    end
    UIManager:show(TextViewer:new{title = card.title, text = card.text or
        T(_("%1 minutes · %2 active days · %3 pages"), card.minutes or 0, card.active_days or 0, card.pages or 0)})
end

return Catalog

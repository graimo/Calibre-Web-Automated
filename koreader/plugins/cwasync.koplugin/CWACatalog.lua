local Client = require("CWALibraryClient")
local Library = require("CWALibrary")
local Collections = require("CWALibraryCollections")
local Blitbuffer = require("ffi/blitbuffer")
local ButtonDialog = require("ui/widget/buttondialog")
local DataStorage = require("datastorage")
local Device = require("device")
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
local md5 = require("ffi/sha2").md5
local ffiutil = require("ffi/util")
local T = ffiutil.template
local util = require("util")
local _ = require("gettext")

local Catalog = {}
local storage = LuaSettings:open(DataStorage:getSettingsDir() .. "/cwa-catalog.lua")
local LIBRARY_TAB = "cwasync_library"
local REMOTE_INK_BACKGROUND = Blitbuffer.Color8(0xEE)
local fetching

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

local function searchPrompt(title, old_query, search)
    local dialog
    dialog = InputDialog:new{
        title = title,
        input = old_query,
        description = _("Title or author"),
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
        callback(ok and completed and result or nil, err, status, code)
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
        if changed then changed() end
        notify(not saved and _("Saved in CWA. Could not update the Kindle book yet.")
            or (state.finished and _("Marked as read in CWA.") or _("Marked as unread in CWA.")))
    end)
end

local function showBook(plugin, book, details, changed)
    local path = Library.localPath(plugin, book)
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
    if NetworkMgr:isConnected() then
        buttons[2] = {
            { text = book.read_status == "finished" and _("Mark as unread") or _("Mark as read"),
                callback = function() UIManager:close(viewer); editFinished(plugin, book, changed) end },
            { text = _("CWA shelves"),
                callback = function() UIManager:close(viewer); editShelves(plugin, book, changed) end },
        }
    end
    viewer = TextViewer:new{
        title = text(book.title),
        title_multilines = true,
        text = table.concat(body, "\n"),
        buttons_table = buttons,
        show_menu = false,
    }
    UIManager:show(viewer)
end

local function detailsFor(plugin, catalog, book, changed)
    catalog.details = catalog.details or {}
    local previous = catalog.details[book.uuid]
    local config = configuration(plugin)
    if previous or not config or not NetworkMgr:isConnected() then
        showBook(plugin, book, previous, changed)
        return
    end
    background(function() return Client.catalogDetails(config, book.id) end, function(details)
        if plugin.closed then return end
        if type(details) == "table" and details.uuid == book.uuid then
            details.modified = text(book.last_modified)
            catalog.details[book.uuid] = details
            storage:flush()
        else
            details = nil
        end
        showBook(plugin, book, details, changed)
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

local function importExternalBook(plugin, book)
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
            if result and (result.state == "queued" or result.state == "waiting") then
                UIManager:scheduleIn(4, check, start and result.state == "waiting")
                return
            end
            if not result and not status then
                -- The server can finish the transfer even if its response was interrupted.
                UIManager:scheduleIn(4, check, false)
                return
            end
            plugin.zlibrary_import = nil
            if result and result.state == "ready" and type(result.id) == "number" and type(result.uuid) == "string" then
                book.cwa_book = { id = result.id, uuid = result.uuid, title = book.title }
                book.can_download = result.can_download == true
                notify(T(_("%1 was added to CWA."), book.title))
                if book.can_download then
                    Catalog.refresh(plugin, nil, nil, nil, function()
                        local _config, refreshed_key = configuration(plugin)
                        if refreshed_key == key and not Library.localPath(plugin, book.cwa_book) then
                            Library.sync(plugin, true, book.cwa_book)
                        end
                    end)
                end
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
                ingest_unavailable = _("CWA could not write to its import folder."),
            }
            local message = messages[code]
            if status == 404 then message = _("Update CWA on the server to import books from Z-Library.") end
            if status == 401 then message = _("CWA rejected the login.") end
            notify(message or _("Could not add this EPUB to CWA."))
        end)
    end
    check(true)
end

local function showExternalBook(plugin, book, import_enabled)
    local fields = {}
    if text(book.author) ~= "" then fields[#fields + 1] = book.author end
    local facts = editionFacts(book)
    if facts ~= "" then fields[#fields + 1] = facts end
    if text(book.series) ~= "" then fields[#fields + 1] = T(_("Series: %1"), book.series) end
    if text(book.publisher) ~= "" then fields[#fields + 1] = T(_("Publisher: %1"), book.publisher) end
    if text(book.isbn) ~= "" then fields[#fields + 1] = T(_("ISBN: %1"), book.isbn) end
    if not book.import_token then
        local availability = import_enabled == false and _("Your CWA account needs upload permission to import books.")
            or import_enabled == nil and _("Update CWA on the server to import books from Z-Library.")
            or _("This edition is unavailable for import.")
        fields[#fields + 1] = "\n" .. availability
    elseif book.cwa_book then
        fields[#fields + 1] = "\n" .. _("In your CWA library")
    end
    if text(book.description) ~= "" then fields[#fields + 1] = "\n" .. book.description end
    local viewer
    local buttons = {{ { text = _("Close"), callback = function() UIManager:close(viewer) end } }}
    local path = book.cwa_book and Library.localPath(plugin, book.cwa_book)
    if path then
        buttons[1][2] = { text = _("Open"), callback = function()
            UIManager:close(viewer)
            openBook(plugin, path)
        end }
    elseif book.cwa_book and book.can_download then
        buttons[1][2] = { text = _("Download to Kindle"), callback = function()
            UIManager:close(viewer)
            Library.sync(plugin, true, book.cwa_book)
        end }
    elseif book.import_token and not book.cwa_book then
        buttons[1][2] = { text = _("Download into CWA"), callback = function()
            UIManager:close(viewer)
            importExternalBook(plugin, book)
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

local function externalResults(plugin, query, results, page, search, previous, cached)
    local compact = plugin.settings.zlibrary_compact == true
    local screen = Device.screen
    local per_page = compact and 8 or (screen:getHeight() >= screen:getWidth() and 5 or 3)
    local cover_h = math.min(screen:scaleBySize(84), math.floor(screen:getHeight() / (per_page + 2)))
    local cover_w = math.floor(cover_h * 2 / 3)
    local rows, view = {}
    cached = cached or {}
    local cover_queue = { running = false }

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
        text = _("Previous results"), callback = function() search(plugin, query, page - 1, view) end,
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
                callback = function() showExternalBook(plugin, book, results.import_enabled) end,
            }
        end
    end
    if #results.books == 0 then rows[#rows + 1] = { text = _("No EPUBs found.") } end
    if results.more == true then rows[#rows + 1] = {
        text = _("More results"), callback = function() search(plugin, query, page + 1, view) end,
    } end
    local options = {
        subtitle = T(_("Page %1"), page),
        items_per_page = per_page,
        items_font_size = compact and 18 or 16,
        multilines_forced = true,
        title_bar_left_icon = "appbar.menu",
        state_w = compact and 0 or (cover_w + Size.padding.default),
        close_callback = function()
            if cover_queue.dismiss_callback then cover_queue.dismiss_callback() end
        end,
        updateItems = function(self, ...)
            if not compact then
                local start = (self.page - 1) * per_page + 1
                for index = start, math.min(start + per_page - 1, #rows) do
                    local row = rows[index]
                    if row.book then
                        local data = row.cover and cached[row.cover]
                        local image = coverWidget(data, cover_w, cover_h)
                        if data and not image then cached[row.cover] = false end
                        row.state = image
                    end
                end
            end
            Menu.updateItems(self, ...)
            -- Menu owns the visible widgets. Keep only encoded bytes for revisiting a page.
            for _, row in ipairs(rows) do row.state = nil end
            if view then UIManager:nextTick(visibleCovers) end
        end,
    }
    options.onLeftButtonTap = function()
        local dialog
        local function switchMode()
            UIManager:close(dialog)
            plugin.settings.zlibrary_compact = not compact
            G_reader_settings:saveSetting("cwasync", plugin.settings)
            G_reader_settings:flush()
            externalResults(plugin, query, results, page, search, view, cached)
        end
        dialog = ButtonDialog:new{
            title = _("Z-Library results"),
            buttons = {
                {{ text = compact and _("Show covers and details") or _("Show compact list"), callback = switchMode }},
                {{ text = _("New Z-Library search"), callback = function()
                    UIManager:close(dialog)
                    searchPrompt(_("Search Z-Library"), query, function(value) search(plugin, value, 1, view) end)
                end }},
            },
        }
        UIManager:show(dialog)
    end
    if previous then previous:onClose() end
    view = menu(T(_("Z-Library · %1"), query), rows, options)
    if not compact then UIManager:nextTick(visibleCovers) end
end

local function searchZ(plugin, query, page, previous)
    if plugin.closed then return end
    if query == "" then return end
    if #query > 200 then notify(_("Enter a shorter search.")); return end
    local config = configuration(plugin)
    if not config then notify(_("Log in to CWA to search Z-Library.")); return end
    if not NetworkMgr:isConnected() then
        NetworkMgr:runWhenOnline(function()
            if NetworkMgr:isConnected() then searchZ(plugin, query, page, previous) end
        end)
        return
    end
    background(function() return Client.searchZLibrary(config, query, page) end, function(results, _error, status, code)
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
        if not previous or UIManager:isWidgetShown(previous) then
            externalResults(plugin, query, results, page, searchZ, previous)
        end
    end)
end

function Catalog.searchZLibrary(plugin)
    searchPrompt(_("Search Z-Library"), "", function(value) searchZ(plugin, value, 1) end)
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

local function toBeRead(plugin)
    return shelfSection(Library.tbrShelf(plugin.settings), Collections.to_be_read, _("To Be Read"))
end

local function sharedWithMe()
    return {
        name = Collections.shared,
        title = _("Shared with me"),
        includes = function(book) return text(book.shared_by) ~= "" end,
    }
end

local function libraryTabMenu(plugin, title, rows, tab, refresh, search)
    local options = {
        name = LIBRARY_TAB,
        title_bar_left_icon = "appbar.menu",
        title_shrink_font_to_fit = true,
        items_max_lines = 3,
        onLeftButtonTap = function(view)
            local dialog
            local function action(label, run)
                return {{ text = label, callback = function()
                    UIManager:close(dialog)
                    run()
                end }}
            end
            local buttons = {}
            if search then buttons[#buttons + 1] = action(_("Search this catalog"), function() search(view) end) end
            buttons[#buttons + 1] = action(_("Refresh CWA catalog"), function() refresh(view) end)
            buttons[#buttons + 1] = action(_("Search Z-Library"), function() Catalog.searchZLibrary(plugin) end)
            buttons[#buttons + 1] = action(_("Link existing EPUBs"), function() Library.linkExisting(plugin) end)
            buttons[#buttons + 1] = action(_("Browse Kindle files"), function()
                UIManager:close(view)
                tab.show_files()
            end)
            dialog = ButtonDialog:new{ title = title, buttons = buttons }
            UIManager:show(dialog)
        end,
    }
    tab.fit(options)
    return menu(title, rows, options)
end

local function list(plugin, catalog, query, previous, section, search, tab)
    if plugin.closed then return end
    local view
    local function searchCatalog()
        searchPrompt(_("Search this catalog"), query, function(value)
            list(plugin, catalog, value, view, section, nil, tab)
        end)
    end
    local function refreshCatalog(old_view)
        Catalog.refresh(plugin, old_view, query, section, tab and function(fresh)
            list(plugin, fresh, query, old_view, section, nil, tab)
        end)
    end
    local rows = {
        {
            text = search and _("New search") or _("Search this catalog"),
            callback = function()
                if search then
                    Catalog.searchLibrary(plugin, query, view)
                else
                    searchCatalog()
                end
            end,
        },
        {
            text = section and section.name and _("Downloaded collection") or _("CWA collections"),
            callback = function()
                if section and section.name then
                    local file_manager = require("apps/filemanager/filemanager").instance
                    if ReadCollection.coll[section.name] and next(ReadCollection.coll[section.name])
                            and file_manager and file_manager.collections then
                        file_manager.collections:onShowColl(section.name)
                    else
                        notify(_("No downloaded books in this collection."))
                    end
                else
                    Catalog.showCollections(plugin)
                end
            end,
        },
        {
            text = _("Refresh CWA catalog"),
            callback = function() refreshCatalog(view) end,
        },
    }
    if not section then
        rows[#rows + 1] = { text = _("Search Z-Library"), callback = function() Catalog.searchZLibrary(plugin) end }
    end
    if search then
        rows = { rows[1] }
        if search.cached then rows[#rows + 1] = { text = _("Showing the last saved CWA catalog."), dim = true } end
    elseif tab then
        if section then
            local collection = section.name and rows[2]
            rows = {{ text = _("All CWA books"), bold = true, callback = function()
                list(plugin, catalog, "", view, nil, nil, tab)
            end }}
            if collection then rows[#rows + 1] = collection end
        else
            rows = {}
            for _, group in ipairs({ toBeRead(plugin), sharedWithMe() }) do
                rows[#rows + 1] = { text = group.title, bold = true, callback = function()
                    list(plugin, catalog, "", view, group, nil, tab)
                end }
            end
            rows[#rows + 1] = { text = _("My shelves"), bold = true, callback = function()
                Catalog.showCollections(plugin, view, tab)
            end }
        end
    end
    local first_book = #rows + 1
    local matched = {}
    local needle = fold(query)
    local books = catalog.books or {}
    local linked_paths = {}
    for index = 1, #books do
        local book = books[index]
        local title, author = text(book.title), authors(book)
        local shelves = type(book.shelves) == "table" and table.concat(book.shelves, " ") or ""
        if (not section or section.includes(book)) and (needle == ""
                or fold(table.concat({ title, author, text(book.series), shelves }, "\n")):find(needle, 1, true)) then
            local path = Library.localPath(plugin, book)
            if search and path then linked_paths[ffiutil.realpath(path) or path] = true end
            local row = { sort_title = search and fold(title) or nil }
            local function update(quiet)
                local active, percent = Library.downloadProgress(book)
                local downloaded = Library.localPath(plugin, book) ~= nil
                local edition = format(book)
                local can_download = edition and text(edition.url) ~= ""
                local availability = downloaded and _("On Kindle") or (can_download and _("Download") or _("CWA only"))
                if active then
                    availability = percent and T(_("Downloading %1%"), percent) or _("Downloading…")
                end
                local heading = book.read_status == "finished" and T(_("Read · %1"), title) or title
                local description = heading .. (author ~= "" and "\n" .. author or "")
                if section and section.name == Collections.shared and text(book.shared_by) ~= "" then
                    description = description .. "\n" .. T(_("Shared by: %1"), book.shared_by)
                end
                local changed = row.text ~= description or row.dim == downloaded or row.mandatory ~= availability
                row.text, row.dim, row.mandatory = description, not downloaded, availability
                row.text_bgcolor = not downloaded and REMOTE_INK_BACKGROUND or nil
                if changed and not quiet and view and UIManager:isWidgetShown(view) then view:updateItems(nil, true) end
                return active, changed
            end
            row.updateAvailability = update
            local function details()
                detailsFor(plugin, catalog, book, function()
                    if view and UIManager:isWidgetShown(view) then update() end
                end)
            end
            row.hold = details
            row.callback = details
            if search or tab then
                row.callback = function()
                    local path = Library.localPath(plugin, book)
                    if path then
                        if tab then UIManager:close(view) end
                        return openBook(plugin, path)
                    end
                    if Library.downloadProgress(book) then return end
                    local edition = format(book)
                    if not edition or type(edition.url) ~= "string" or edition.url == "" then return details() end
                    if not NetworkMgr:isConnected() then
                        return notify(_("Connect to Wi-Fi to download this book."))
                    end
                    Library.sync(plugin, true, book, update)
                    local function poll()
                        if not plugin.closed and UIManager:isWidgetShown(view) and update() then
                            UIManager:scheduleIn(1, poll)
                        end
                    end
                    UIManager:scheduleIn(0.4, poll)
                    update()
                end
            end
            update()
            matched[#matched + 1] = row
        end
    end
    if search then
        for _index, entry in ipairs(search.files) do
            if not linked_paths[ffiutil.realpath(entry.path) or entry.path] then
                matched[#matched + 1] = {
                    text = entry.author ~= "" and entry.title .. "\n" .. entry.author or entry.title,
                    sort_title = fold(entry.title),
                    mandatory = _("On Kindle"),
                    callback = function() openBook(plugin, entry.path) end,
                }
            end
        end
        table.sort(matched, function(a, b) return a.sort_title < b.sort_title end)
    end
    for _, row in ipairs(matched) do rows[#rows + 1] = row end
    if #rows < first_book then
        if tab and not catalog.books then
            rows[first_book] = { text = _("Load CWA library"), callback = function() refreshCatalog(view) end }
        else
            rows[first_book] = { text = query ~= "" and _("No matching books.") or _("No books in this view.") }
        end
    end
    if previous then UIManager:close(previous) end
    local title = search and _("My library") or (section and section.title or (tab and _("Library") or _("CWA catalog")))
    if query ~= "" then title = title .. " · " .. query end
    view = tab and libraryTabMenu(plugin, title, rows, tab, refreshCatalog, searchCatalog) or menu(title, rows)
    function view:onCWALibraryFilesChanged()
        local changed = false
        for _, row in ipairs(matched) do
            if row.updateAvailability then
                local _active, updated = row.updateAvailability(true)
                changed = updated or changed
            end
        end
        if changed then self:updateItems(nil, true) end
    end
    return view
end

local function saveCatalog(cache_key, books, shelves)
    local old = storage:readSetting(cache_key) or {}
    local catalog = { books = books, shelves = shelves, details = {} }
    for _, book in ipairs(books) do
        local detail = old.details and old.details[book.uuid]
        if detail and detail.modified == text(book.last_modified) then catalog.details[book.uuid] = detail end
    end
    storage:saveSetting(cache_key, catalog)
    storage:flush()
    return catalog
end

local function searchFiles(plugin, home, query)
    local searcher = plugin.ui.filesearcher
    if not searcher or not searcher.getList then return {} end
    local class = require("apps/filemanager/filesearcher")
    -- KOReader's scanner already handles document types and its hidden-file rules.
    -- This runs in a subprocess, so its query does not replace native search state.
    class.search_path = home
    class.search_string = "*"
    local needle = fold(query)
    local files = {}
    searcher.getList({
        ui = searcher.ui,
        include_subfolders = true,
        isFileMatch = function(_, name, path, _, is_file)
            if not is_file then return false end
            local props = searcher.ui.bookinfo:getDocProps(path, nil, true)
            local title = text(props and props.title)
            local author = text(props and props.authors):gsub("\n", ", ")
            if fold(table.concat({ name, title, author, text(props and props.series) }, "\n")):find(needle, 1, true) then
                files[#files + 1] = { path = path, title = title ~= "" and title or name, author = author }
            end
            return false -- the only result needed is the list assembled above
        end,
    })
    return files
end

function Catalog.searchLibrary(plugin, query, previous)
    searchPrompt(_("Search my library"), query or "", function(value)
        if value == "" then return end
        local config, key = configuration(plugin)
        local online = config and NetworkMgr:isConnected()
        local home = not plugin.settings.cwa_home_active
            and require("apps/filemanager/filemanagerutil").getHomeFolder():gsub("/+$", "")
        if home == "" then home = "/" end
        background(function()
            local files = home and searchFiles(plugin, home, value) or {}
            local body = online and Client.fetch(config)
            return { files = files, body = body }
        end, function(result)
            local _config, current_key = configuration(plugin)
            if plugin.closed or current_key ~= key or (previous and not UIManager:isWidgetShown(previous)) then return end
            local books, shelves
            if type(result) == "table" and result.body then
                local _error
                books, _error, shelves = Client.decodeFeed(result.body)
            end
            local cached = key and storage:readSetting(key)
            local catalog = books and saveCatalog(key, books, shelves) or cached or {}
            if type(result) ~= "table" then notify(_("Could not search the Kindle.")) end
            if online and not books and not cached then notify(_("Could not reach the CWA catalog.")) end
            list(plugin, catalog, value, previous, nil, {
                files = type(result) == "table" and result.files or {},
                cached = cached ~= nil and not books,
            })
        end)
    end)
end

function Catalog.refresh(plugin, previous, query, section, on_refreshed)
    if plugin.closed then return end
    local config, cache_key = configuration(plugin)
    if not config then notify(_("Log in to CWA to browse your library.")); return end
    if not NetworkMgr:isConnected() then
        NetworkMgr:runWhenOnline(function()
            if NetworkMgr:isConnected() then Catalog.refresh(plugin, previous, query, section, on_refreshed) end
        end)
        return
    end
    background(function() return Client.fetch(config) end, function(body, _error, status)
        local _config, current_key = configuration(plugin)
        if plugin.closed or current_key ~= cache_key then return end
        local books, shelves
        if body then
            local _decode_error
            books, _decode_error, shelves = Client.decodeFeed(body)
        end
        if not books then
            if status == 401 then
                notify(_("CWA rejected the login."))
            else
                notify(_("Could not refresh the CWA catalog."))
            end
            return
        end
        local catalog = saveCatalog(cache_key, books, shelves)
        if not previous or UIManager:isWidgetShown(previous) then
            if on_refreshed then
                on_refreshed(catalog)
            else
                list(plugin, catalog, query or "", previous, section)
            end
        end
    end)
end

function Catalog.show(plugin, section)
    local config, key = configuration(plugin)
    if not config then notify(_("Log in to CWA to browse your library.")); return end
    local catalog = storage:readSetting(key)
    if catalog then
        list(plugin, catalog, "", nil, section)
    elseif NetworkMgr:isConnected() then
        Catalog.refresh(plugin, nil, nil, section)
    else
        list(plugin, {}, "", nil, section)
    end
end

function Catalog.showCollections(plugin, previous, tab)
    if plugin.closed then return end
    local tbr_shelf = Library.tbrShelf(plugin.settings)
    local config, cache_key = configuration(plugin)
    local catalog = config and storage:readSetting(cache_key) or {}
    local names, seen = {}, {}
    local function addShelf(shelf)
        if text(shelf) ~= "" and shelf ~= tbr_shelf and not seen[shelf] then
            names[#names + 1], seen[shelf] = shelf, true
        end
    end
    for _, shelf in ipairs(catalog.shelves or {}) do addShelf(shelf) end
    for _, book in ipairs(catalog.books or {}) do
        for _, shelf in ipairs(type(book.shelves) == "table" and book.shelves or {}) do addShelf(shelf) end
    end
    table.sort(names, function(a, b) return fold(a) < fold(b) end)
    local rows, view = {}
    local function showSection(section)
        return { text = section.title, callback = function()
            if tab then
                list(plugin, catalog, "", view, section, nil, tab)
            else
                Catalog.show(plugin, section)
            end
        end }
    end
    if tab then
        rows[1] = { text = _("All CWA books"), bold = true, callback = function()
            list(plugin, catalog, "", view, nil, nil, tab)
        end }
    else
        rows[1], rows[2] = showSection(toBeRead(plugin)), showSection(sharedWithMe())
    end
    for _, shelf in ipairs(names) do
        rows[#rows + 1] = showSection(shelfSection(shelf, Collections.shelfName(shelf), shelf))
    end
    if tab and #names == 0 and catalog.books then
        rows[#rows + 1] = { text = _("No other CWA shelves.") }
    end
    local function refresh(old_view)
        Catalog.refresh(plugin, old_view, nil, nil, function() Catalog.showCollections(plugin, old_view, tab) end)
    end
    if not tab then
        rows[#rows + 1] = { text = _("All CWA books"), callback = function() Catalog.show(plugin) end }
        rows[#rows + 1] = { text = _("Refresh CWA catalog"), callback = function() refresh(view) end }
    elseif not catalog.books then
        rows[#rows + 1] = { text = _("Load CWA library"), callback = function() refresh(view) end }
    end
    if previous then UIManager:close(previous) end
    view = tab and libraryTabMenu(plugin, _("My shelves"), rows, tab, refresh) or menu(_("CWA collections"), rows)
end

function Catalog.cachedBooks(plugin)
    local _, key = configuration(plugin)
    local catalog = key and storage:readSetting(key)
    return catalog and catalog.books or {}
end

function Catalog.homeSection(plugin, name)
    local test
    if name == "reading" then
        test = { title = _("In progress"), includes = function(book) return book.read_status == "in_progress" end }
    elseif name == "tbr" then
        test = toBeRead(plugin)
    elseif name == "shared" then
        test = sharedWithMe()
    end
    if name == "shelves" then return Catalog.showCollections(plugin) end
    Catalog.show(plugin, test)
end

function Catalog.openFromHome(plugin, book)
    local path = Library.localPath(plugin, book)
    if path then return openBook(plugin, path) end
    local _, key = configuration(plugin)
    local catalog = key and storage:readSetting(key)
    if catalog then detailsFor(plugin, catalog, book) end
end

function Catalog.homeCovers(plugin, books, callback)
    local config, key = configuration(plugin)
    if not config or not NetworkMgr:isConnected() then return end
    Trapper:wrap(function()
        local ok, completed, covers = pcall(Trapper.dismissableRunInSubprocess, Trapper, function()
            local images = {}
            for _, book in ipairs(books) do images[tostring(book.id)] = Client.libraryCover(config, book.id) or false end
            return images
        end, {})
        local _config, current_key = configuration(plugin)
        if not plugin.closed and key == current_key then
            callback(ok and completed and type(covers) == "table" and covers or {})
        end
    end)
end

function Catalog.installLibraryTab(plugin)
    if plugin.closed or plugin.ui.document or plugin.restore_library_tab then return end
    local core = package.loaded["infra/sui_core"]
    local quick = package.loaded["features/sui_quickactions"]
    if not core or not core.BarInjection or not core.fitToContentArea or not quick or not quick.execute then return end
    local original = quick.execute
    local function execute(id, ctx)
        local reader = package.loaded["apps/reader/readerui"]
        if id == "home" and not plugin.closed and not (reader and reader.instance) then
            local config, key = configuration(plugin)
            if config then
                local catalog = storage:readSetting(key) or {}
                local tab = {
                    fit = core.fitToContentArea,
                    show_files = function() original(id, ctx) end,
                }
                local view = list(plugin, catalog, "", nil, nil, nil, tab)
                if NetworkMgr:isConnected() and not fetching then
                    UIManager:nextTick(function()
                        if not plugin.closed and not fetching and UIManager:isWidgetShown(view) then
                            Catalog.refresh(plugin, view, nil, nil, function(fresh)
                                if view.page == 1 and UIManager:getTopmostVisibleWidget() == view then
                                    list(plugin, fresh, "", view, nil, nil, tab)
                                end
                            end)
                        end
                    end)
                end
                return
            end
        end
        return original(id, ctx)
    end
    core.BarInjection.register{ id = LIBRARY_TAB, widget_name = LIBRARY_TAB, active_action_id = "home" }
    quick.execute = execute
    plugin.restore_library_tab = function()
        if quick.execute == execute then quick.execute = original end
        core.BarInjection.unregister(LIBRARY_TAB)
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
        if plugin.closed or search_string ~= nil then return searchFiles() end
        local dialog
        local function choose(action)
            UIManager:close(dialog)
            action()
        end
        local buttons = {
            {{ text = _("Search my library"), callback = function()
                choose(function() Catalog.searchLibrary(plugin) end)
            end }},
            {{ text = _("Search Z-Library"), callback = function()
                choose(function() Catalog.searchZLibrary(plugin) end)
            end }},
        }
        if not plugin.settings.cwa_home_active then
            buttons[#buttons + 1] = {{ text = _("Search files"), callback = function() choose(searchFiles) end }}
            buttons[#buttons + 1] = {{ text = _("CWA collections"), callback = function()
                choose(function() Catalog.showCollections(plugin) end)
            end }}
        end
        dialog = ButtonDialog:new{
            title = _("Search"),
            buttons = buttons,
        }
        UIManager:show(dialog)
        return true
    end
    searcher.onShowFileSearch = showSearch
    plugin.restore_file_search = function()
        if searcher.onShowFileSearch == showSearch then
            searcher.onShowFileSearch = instance_method
        end
    end
end

return Catalog

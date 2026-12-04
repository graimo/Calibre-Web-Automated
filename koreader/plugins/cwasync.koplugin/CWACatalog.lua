local Client = require("CWALibraryClient")
local Library = require("CWALibrary")
local Collections = require("CWALibraryCollections")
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
local T = require("ffi/util").template
local util = require("util")
local _ = require("gettext")

local Catalog = {}
local storage = LuaSettings:open(DataStorage:getSettingsDir() .. "/cwa-catalog.lua")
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
    options.height = Device.screen:getHeight()
    options.covers_fullscreen = true
    options.is_borderless = true
    options.is_popout = false
    options.onMenuSelect = function(_, item)
        if item.callback then item.callback() end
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

local function showBook(plugin, book, details, downloaded)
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
                    if not plugin.closed and downloaded then downloaded() end
                end)
            end,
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

local function detailsFor(plugin, catalog, book, downloaded)
    catalog.details = catalog.details or {}
    local previous = catalog.details[book.uuid]
    local config = configuration(plugin)
    if previous or not config or not NetworkMgr:isConnected() then
        showBook(plugin, book, previous, downloaded)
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
        showBook(plugin, book, details, downloaded)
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

local function showExternalBook(book)
    local fields = {}
    if text(book.author) ~= "" then fields[#fields + 1] = book.author end
    local facts = editionFacts(book)
    if facts ~= "" then fields[#fields + 1] = facts end
    if text(book.series) ~= "" then fields[#fields + 1] = T(_("Series: %1"), book.series) end
    if text(book.publisher) ~= "" then fields[#fields + 1] = T(_("Publisher: %1"), book.publisher) end
    if text(book.isbn) ~= "" then fields[#fields + 1] = T(_("ISBN: %1"), book.isbn) end
    if text(book.description) ~= "" then fields[#fields + 1] = "\n" .. book.description end
    UIManager:show(TextViewer:new{
        title = text(book.title),
        title_multilines = true,
        text = table.concat(fields, "\n"),
        show_menu = false,
    })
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
                callback = function() showExternalBook(book) end,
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

local function list(plugin, catalog, query, previous, section)
    if plugin.closed then return end
    local view
    local rows = {
        {
            text = _("Search my library"),
            callback = function()
                searchPrompt(_("Search my library"), query, function(value) list(plugin, catalog, value, view, section) end)
            end,
        },
        {
            text = section and _("Downloaded collection") or _("CWA collections"),
            callback = function()
                if section then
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
            callback = function() Catalog.refresh(plugin, view, query, section) end,
        },
    }
    if not section then
        rows[#rows + 1] = { text = _("Search Z-Library"), callback = function() Catalog.searchZLibrary(plugin) end }
    end
    local first_book = #rows + 1
    local needle = fold(query)
    local books = catalog.books or {}
    for index = 1, #books do
        local book = books[index]
        local title, author = text(book.title), authors(book)
        local shelves = type(book.shelves) == "table" and table.concat(book.shelves, " ") or ""
        if (not section or section.includes(book)) and (needle == ""
                or fold(table.concat({ title, author, text(book.series), shelves }, "\n")):find(needle, 1, true)) then
            local downloaded = Library.localPath(plugin, book) ~= nil
            local label = title .. (author ~= "" and "\n" .. author or "")
            if section and section.name == Collections.shared and text(book.shared_by) ~= "" then
                label = label .. "\n" .. T(_("Shared by: %1"), book.shared_by)
            end
            local row = {
                text = label,
                dim = not downloaded,
                mandatory = downloaded and _("Downloaded") or _("Not downloaded"),
                mandatory_dim = not downloaded,
            }
            row.callback = function()
                detailsFor(plugin, catalog, book, function()
                    row.dim = false
                    row.mandatory = _("Downloaded")
                    row.mandatory_dim = false
                    if UIManager:isWidgetShown(view) then view:updateItems() end
                end)
            end
            rows[#rows + 1] = row
        end
    end
    if #rows < first_book then
        rows[first_book] = { text = query ~= "" and _("No matching books.") or _("No books in this view.") }
    end
    if previous then UIManager:close(previous) end
    local title = section and section.title or _("CWA catalog")
    view = menu(query ~= "" and (title .. " · " .. query) or title, rows)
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
        if plugin.closed then return end
        local books = body and Client.decodeFeed(body)
        if not books then
            if status == 401 then
                notify(_("CWA rejected the login."))
            else
                notify(_("Could not refresh the CWA catalog."))
            end
            return
        end
        local old = storage:readSetting(cache_key) or {}
        local catalog = { books = books, details = {} }
        for _, book in ipairs(books) do
            local detail = old.details and old.details[book.uuid]
            if detail and detail.modified == text(book.last_modified) then catalog.details[book.uuid] = detail end
        end
        storage:saveSetting(cache_key, catalog)
        storage:flush()
        if not previous or UIManager:isWidgetShown(previous) then
            if on_refreshed then
                on_refreshed()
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

function Catalog.showCollections(plugin, previous)
    if plugin.closed then return end
    local tbr_shelf = Library.tbrShelf(plugin.settings)
    local sections = {
        shelfSection(tbr_shelf, Collections.to_be_read, _("To Be Read")),
        { name = Collections.shared, title = _("Shared with me"),
            includes = function(book) return text(book.shared_by) ~= "" end },
    }
    local config, cache_key = configuration(plugin)
    local catalog = config and storage:readSetting(cache_key)
    local shelves = {}
    for _, book in ipairs(catalog and catalog.books or {}) do
        for _, shelf in ipairs(type(book.shelves) == "table" and book.shelves or {}) do
            if text(shelf) ~= "" and shelf ~= tbr_shelf then shelves[shelf] = true end
        end
    end
    local names = {}
    for shelf in pairs(shelves) do names[#names + 1] = shelf end
    table.sort(names)
    for _, shelf in ipairs(names) do
        sections[#sections + 1] = shelfSection(shelf, Collections.shelfName(shelf), shelf)
    end
    local rows, view = {}
    for _, section in ipairs(sections) do
        rows[#rows + 1] = { text = section.title, callback = function() Catalog.show(plugin, section) end }
    end
    rows[#rows + 1] = { text = _("All CWA books"), callback = function() Catalog.show(plugin) end }
    rows[#rows + 1] = { text = _("Refresh CWA catalog"), callback = function()
        Catalog.refresh(plugin, view, nil, nil, function() Catalog.showCollections(plugin, view) end)
    end }
    if previous then UIManager:close(previous) end
    view = menu(_("CWA collections"), rows)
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
        dialog = ButtonDialog:new{
            title = _("Search"),
            buttons = {
                {{ text = _("Search files"), callback = function()
                    choose(searchFiles)
                end }},
                {{ text = _("Search Z-Library"), callback = function()
                    choose(function() Catalog.searchZLibrary(plugin) end)
                end }},
                {{ text = _("CWA collections"), callback = function()
                    choose(function() Catalog.showCollections(plugin) end)
                end }},
            },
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

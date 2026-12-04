local Client = require("CWALibraryClient")
local Library = require("CWALibrary")
local DataStorage = require("datastorage")
local Device = require("device")
local InputDialog = require("ui/widget/inputdialog")
local LuaSettings = require("luasettings")
local Menu = require("ui/widget/menu")
local NetworkMgr = require("ui/network/manager")
local Notification = require("ui/widget/notification")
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

local function menu(title, rows)
    local view = Menu:new{
        title = title,
        item_table = rows,
        width = Device.screen:getWidth(),
        height = Device.screen:getHeight(),
        covers_fullscreen = true,
        is_borderless = true,
        is_popout = false,
        items_max_lines = 3,
    }
    view.close_callback = function() UIManager:close(view) end
    view.onMenuSelect = function(_, item)
        if item.callback then item.callback() end
        return true
    end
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

local function showExternalBook(book)
    local fields = {}
    for _, value in ipairs({ book.author or "", book.language or "", book.publisher or "",
            book.year or "", book.format or "", book.size or "" }) do
        if text(value) ~= "" then fields[#fields + 1] = value end
    end
    if text(book.description) ~= "" then fields[#fields + 1] = "\n" .. book.description end
    UIManager:show(TextViewer:new{
        title = text(book.title),
        title_multilines = true,
        text = table.concat(fields, "\n"),
        show_menu = false,
    })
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
        local rows, view = {}
        if page > 1 then rows[#rows + 1] = {
            text = _("Previous results"), callback = function() searchZ(plugin, query, page - 1, view) end,
        } end
        for _, book in ipairs(results.books) do
            local title = text(book.title)
            if title ~= "" then
                rows[#rows + 1] = {
                    text = title .. (text(book.author) ~= "" and "\n" .. book.author or ""),
                    mandatory = text(book.language),
                    callback = function() showExternalBook(book) end,
                }
            end
        end
        if #rows == 0 then rows[1] = { text = _("No EPUBs found.") } end
        if results.more == true then rows[#rows + 1] = {
            text = _("More results"), callback = function() searchZ(plugin, query, page + 1, view) end,
        } end
        if previous then UIManager:close(previous) end
        view = menu(T(_("Z-Library · %1"), query), rows)
    end)
end

local function list(plugin, catalog, query, previous)
    if plugin.closed then return end
    local view
    local rows = {
        {
            text = _("Search my library"),
            callback = function()
                searchPrompt(_("Search my library"), query, function(value) list(plugin, catalog, value, view) end)
            end,
        },
        {
            text = _("Search Z-Library"),
            callback = function()
                searchPrompt(_("Search Z-Library"), "", function(value) searchZ(plugin, value, 1) end)
            end,
        },
        {
            text = _("Refresh CWA catalog"),
            callback = function() Catalog.refresh(plugin, view, query) end,
        },
    }
    local needle = fold(query)
    local books = catalog.books or {}
    for index = 1, #books do
        local book = books[index]
        local title, author = text(book.title), authors(book)
        local shelves = type(book.shelves) == "table" and table.concat(book.shelves, " ") or ""
        if needle == "" or fold(table.concat({ title, author, text(book.series), shelves }, "\n")):find(needle, 1, true) then
            local downloaded = Library.localPath(plugin, book) ~= nil
            local row = {
                text = title .. (author ~= "" and "\n" .. author or ""),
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
    if #rows == 3 then
        rows[4] = { text = query ~= "" and _("No matching books.") or _("No books in the catalog.") }
    end
    if previous then UIManager:close(previous) end
    view = menu(query ~= "" and T(_("CWA catalog · %1"), query) or _("CWA catalog"), rows)
end

function Catalog.refresh(plugin, previous, query)
    if plugin.closed then return end
    local config, cache_key = configuration(plugin)
    if not config then notify(_("Log in to CWA to browse your library.")); return end
    if not NetworkMgr:isConnected() then
        NetworkMgr:runWhenOnline(function()
            if NetworkMgr:isConnected() then Catalog.refresh(plugin, previous, query) end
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
        list(plugin, catalog, query or "", previous)
    end)
end

function Catalog.show(plugin)
    local config, key = configuration(plugin)
    if not config then notify(_("Log in to CWA to browse your library.")); return end
    local catalog = storage:readSetting(key)
    if catalog then
        list(plugin, catalog, "")
    elseif NetworkMgr:isConnected() then
        Catalog.refresh(plugin)
    else
        list(plugin, {}, "")
    end
end

return Catalog

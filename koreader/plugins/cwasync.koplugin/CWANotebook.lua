local Client = require("CWALibraryClient")
local Device = require("device")
local DocSettings = require("docsettings")
local Event = require("ui/event")
local Json = require("json")
local Menu = require("ui/widget/menu")
local NetworkMgr = require("ui/network/manager")
local Notification = require("ui/widget/notification")
local Trapper = require("ui/trapper")
local UIManager = require("ui/uimanager")
local logger = require("logger")
local md5 = require("ffi/sha2").md5
local util = require("util")
local T = require("ffi/util").template
local _ = require("gettext")

local Notebook = {}
local running, last_scan, pending_sync, scan_pending
local fields = { "chapter", "datetime", "datetime_updated", "drawer", "color", "note_format" }
local valid_date = "^%d%d%d%d%-%d%d%-%d%d %d%d:%d%d:%d%d$"
local field_limits = { chapter = 1024, drawer = 64, color = 64, note_format = 16 }

local function notify(text)
    Notification:notify(text, Notification.SOURCE_ALWAYS_SHOW)
end

local function save(plugin)
    G_reader_settings:saveSetting("cwasync", plugin.settings)
    G_reader_settings:flush()
end

local function activeDocument(plugin)
    return not plugin.closed and plugin.ui.document and plugin.ui.annotation and plugin.ui.document
end

local function configuration(plugin)
    local settings = plugin.settings
    local server = Client.serverAddress(settings.server)
    if server and settings.username and settings.password then
        return { server = server, username = settings.username, password = settings.password }
    end
end

local function asText(value)
    if type(value) == "string" then return value end
    return ""
end

local function validPosition(value)
    return (type(value) == "number" and value >= 1 and value <= 1000000 and value % 1 == 0)
        or (type(value) == "string" and #value <= 4096 and value:sub(1, 1) == "/" and not value:find("[%c]"))
end

local function entry(item)
    local text, note = asText(item.text), asText(item.note)
    if not (text:find("%S") or note:find("%S")) or not validPosition(item.page) then return end
    if #text > 65536 or #note > 65536 or text:find("\0", 1, true) or note:find("\0", 1, true) then return end
    local row = { page = item.page, text = text, note = note }
    for _, field in ipairs(fields) do
        local value = asText(item[field])
        if field_limits[field] and (#value > field_limits[field] or value:find("\0", 1, true)) then value = "" end
        row[field] = value
    end
    if not row.datetime:match(valid_date) then row.datetime = "" end
    if not row.datetime_updated:match(valid_date) then row.datetime_updated = "" end
    local anchor = { tostring(item.page), row.datetime }
    if type(item.page) == "string" and type(item.pos1) == "string" and validPosition(item.pos1) then
        row.pos1 = item.pos1
        anchor[#anchor + 1] = item.pos1
    elseif type(item.page) == "number" and type(item.pos0) == "table" and type(item.pos1) == "table" then
        for _, pos in ipairs({ item.pos0, item.pos1 }) do
            for _, axis in ipairs({ "page", "x", "y" }) do
                anchor[#anchor + 1] = tostring(pos[axis])
            end
        end
    end
    row.key = md5(table.concat(anchor, "\n"))
    local signature = { row.key, text, note }
    for _, field in ipairs(fields) do signature[#signature + 1] = row[field] end
    return row, md5(Json.encode(signature))
end

local function legacyAnnotations(settings)
    local old_highlights = settings:readSetting("highlight") or {}
    local bookmarks = {}
    for _, bookmark in ipairs(settings:readSetting("bookmarks") or {}) do
        if bookmark.datetime then bookmarks[bookmark.datetime] = bookmark end
    end
    local annotations = {}
    for page, items in pairs(old_highlights) do
        for index = 1, #items do
            local highlight = items[index]
            local item = util.tableDeepCopy(highlight)
            local bookmark = bookmarks[item.datetime] or {}
            item.page = bookmark.page or item.pos0 or page
            if type(item.page) == "table" then item.page = item.page.page or page end
            item.chapter = bookmark.chapter or item.chapter
            local note, text = asText(bookmark.text), asText(item.text)
            if note ~= "" and note ~= text then
                local automatic = false
                if bookmark.datetime and text ~= "" then
                    local prefix, suffix = note:match("^(.-)" .. text:gsub("([^%w])", "%%%1") .. "(.*)$")
                    local page = prefix and prefix:match("(%[?%d+%]?)%s*$")
                    automatic = page and suffix and note == T(_("Page %1 %2 @ %3"), page, text, bookmark.datetime)
                end
                if not automatic then item.note = note end
            end
            annotations[#annotations + 1] = item
        end
    end
    return annotations
end

local function readBook(plugin, path)
    local document = activeDocument(plugin)
    local doc_settings, annotations, props
    if document and document.file == path then
        doc_settings = plugin.ui.doc_settings
        annotations = plugin.ui.annotation.annotations
        props = plugin.ui.doc_props
    elseif DocSettings:hasSidecarFile(path) then
        doc_settings = DocSettings:open(path)
        annotations = doc_settings:readSetting("annotations") or legacyAnnotations(doc_settings)
        props = doc_settings:readSetting("doc_props")
    end
    if not annotations or #annotations == 0 then return end
    props = props or {}
    local entries, signatures, seen = {}, {}, {}
    local skipped = 0
    for _, item in ipairs(annotations) do
        if item.drawer or asText(item.note):find("%S") then
            local row, signature = entry(item)
            if row and not seen[row.key] then
                seen[row.key] = true
                entries[#entries + 1] = row
                signatures[#signatures + 1] = signature
            elseif not row then
                skipped = skipped + 1
            end
        end
    end
    if #entries == 0 then return nil, skipped end
    local checksum = Client.checksum(path) or doc_settings:readSetting("partial_md5_checksum")
    if type(checksum) ~= "string" or #checksum ~= 32 or not checksum:match("^%x+$") then
        return nil, #entries + skipped
    end
    local title = asText(props.title)
    if not title:find("%S") then title = path:match("[^/]+$") or _("Unknown book") end
    local authors = asText(props.authors)
    local book = { document = checksum:lower(), title = title, authors = authors, entries = entries }
    return book, skipped, md5(Json.encode({ book.document, title, authors, signatures }))
end

local function paths(plugin, include_history, account_key)
    local list, seen = {}, {}
    local function add(path)
        if path and not seen[path] then
            seen[path] = true
            list[#list + 1] = path
        end
    end
    local document = activeDocument(plugin)
    if document then add(document.file) end
    if include_history then
        for _, item in ipairs(require("readhistory").hist) do add(item.file) end
        local account = (plugin.settings.library_accounts or {})[account_key]
        if account then
            for _, record in pairs(account.books) do add(record.path) end
        end
    end
    return list
end

local function waitForInput()
    UIManager:scheduleIn(0.01, coroutine.resume, coroutine.running())
    coroutine.yield()
end

local function transfer(config, query, body)
    local completed, response, err, status = Trapper:dismissableRunInSubprocess(function()
        return Client.notebook(config, query, body)
    end, {})
    if not completed then return nil, nil end
    return response, status or (not response and err)
end

local function sendBook(config, book)
    local accepted, failed, cursor = 0, 0, 1
    while cursor <= #book.entries do
        local batch, bytes = {}, 0
        while cursor <= #book.entries and #batch < 20 do
            local row = book.entries[cursor]
            local encoded_size = #Json.encode(row)
            if encoded_size > 1024 * 1024 then
                failed = failed + 1
            elseif #batch > 0 and bytes + encoded_size > 1024 * 1024 then
                break
            else
                bytes = bytes + encoded_size
                batch[#batch + 1] = row
            end
            cursor = cursor + 1
        end
        if #batch > 0 then
            local body = Json.encode{
                version = 1, document = book.document, title = book.title, authors = book.authors, entries = batch,
            }
            local response, status = transfer(config, nil, body)
            if not response or response.accepted ~= #batch then
                if status ~= 400 then return accepted, failed, status or false end
                failed = failed + #batch
            else
                accepted = accepted + #batch
            end
        end
    end
    return accepted, failed
end

local function message(status)
    if status == 401 then return _("CWA rejected the login.") end
    if status == 404 then return _("Update the CWA server to use the Reading Notebook.") end
    return _("Could not reach the Reading Notebook. Try again when CWA is online.")
end

local function run(task, onError)
    if running then return end
    running = true
    Trapper:wrap(function()
        local ok = xpcall(task, debug.traceback)
        running = false
        if not ok then
            logger.warn("CWASync: reading notebook operation failed")
            if onError then onError() end
        end
        if pending_sync then
            UIManager:nextTick(pending_sync)
            pending_sync = nil
        end
    end)
end

function Notebook.sync(plugin, interactive, active_only, reconnected)
    if plugin.closed or (not interactive and not plugin.settings.notebook_auto_sync) then return end
    local config = configuration(plugin)
    if not config then
        if interactive then notify(_("Log in to CWA to back up your annotations.")) end
        return
    end
    if not NetworkMgr:isConnected() then
        if interactive then
            NetworkMgr:runWhenOnline(function()
                if NetworkMgr:isConnected() then Notebook.sync(plugin, true) end
            end)
        end
        return
    end
    if running then
        if interactive then
            notify(_("The Reading Notebook is already syncing."))
        elseif not pending_sync or not active_only then
            pending_sync = function() Notebook.sync(plugin, false, active_only, reconnected) end
        end
        return
    end
    local account_key = md5(config.server .. "\n" .. config.username)
    local now = os.time()
    local include_history = interactive or (not active_only and (reconnected or scan_pending
        or not last_scan or now - last_scan >= 20 * 60))
    local all = paths(plugin, include_history, account_key)
    if #all == 0 and not interactive then return end
    run(function()
        local settings = plugin.settings
        settings.notebook_accounts = settings.notebook_accounts or {}
        local cache = settings.notebook_accounts[account_key] or {}
        settings.notebook_accounts[account_key] = cache
        local added, failed, failure, dirty = 0, 0, nil, false
        for _, path in ipairs(all) do
            waitForInput()
            if not NetworkMgr:isConnected() then failure = false; break end
            local book, skipped, signature = readBook(plugin, path)
            failed = failed + (skipped or 0)
            if book and (interactive or cache[path] ~= signature) then
                local sent, errors, status = sendBook(config, book)
                added, failed = added + sent, failed + errors
                if status ~= nil then failure = status; break end
                if errors == 0 and cache[path] ~= signature then
                    cache[path] = signature
                    dirty = true
                end
            end
        end
        if dirty then save(plugin) end
        if include_history and failure == nil then
            last_scan = now
            scan_pending = nil
        end
        if interactive then
            if failure == nil then
                notify(T(_("Reading Notebook: %1 annotations backed up, %2 skipped."), added, failed))
            else
                notify(message(failure))
            end
        end
    end, interactive and function() notify(message()) end)
end

function Notebook.modified(plugin)
    if not plugin.settings.notebook_auto_sync or not activeDocument(plugin) then return end
    if plugin.notebook_save_task then UIManager:unschedule(plugin.notebook_save_task) end
    plugin.notebook_save_task = function()
        plugin.notebook_save_task = nil
        if activeDocument(plugin) then
            plugin.ui:saveSettings()
            Notebook.sync(plugin, false, true)
        end
    end
    UIManager:scheduleIn(2, plugin.notebook_save_task)
end

function Notebook.close(plugin)
    if plugin.notebook_save_task then
        UIManager:unschedule(plugin.notebook_save_task)
        scan_pending = true
    end
end

function Notebook.showPassages(plugin)
    if not activeDocument(plugin) then return end
    local ui = plugin.ui
    local items = {}
    if plugin.notebook_return then
        items[1] = {
            text = _("Return to my reading position"),
            callback = function() Notebook.returnToReading(plugin) end,
        }
    end
    local annotations = ui.annotation.annotations
    for index = 1, #annotations do
        local item = annotations[index]
        local text, note = asText(item.text), asText(item.note)
        if (item.drawer or note:find("%S")) and (text:find("%S") or note:find("%S")) then
            local title = item.chapter
            if not title or title == "" then title = T(_("Page %1"), ui.bookmark:getBookmarkPageString(item.page)) end
            items[#items + 1] = {
                text = title .. "\n" .. (text ~= "" and text or note),
                callback = function()
                    if not plugin.notebook_return then plugin.notebook_return = ui.link:getCurrentLocation() end
                    ui.link:addCurrentLocationToStack()
                    ui.bookmark:gotoBookmark(item.page, item.pos0)
                end,
            }
        end
    end
    if #items == 0 then
        notify(_("There are no passages in this book yet."))
        return
    end
    local menu = Menu:new{
        title = _("Book passages"),
        item_table = items,
        width = Device.screen:getWidth(),
        height = Device.screen:getHeight(),
        covers_fullscreen = true,
        is_borderless = true,
        is_popout = false,
        items_max_lines = 4,
    }
    menu.close_callback = function() UIManager:close(menu) end
    UIManager:show(menu)
end

function Notebook.returnToReading(plugin)
    if activeDocument(plugin) and plugin.notebook_return then
        local location = plugin.notebook_return
        plugin.notebook_return = nil
        plugin.ui:handleEvent(Event:new("RestoreBookLocation", location))
    end
end

function Notebook.homePassages(plugin, books)
    local files, passages, selected = {}, {}, 0
    for _, book in ipairs(books) do
        local path = require("CWALibrary").localPath(plugin, book)
        if path then files[path] = book.title end
    end
    if not next(files) then return passages end
    for _, history in ipairs(require("readhistory").hist) do
        local path = history.file
        local title = path and files[path]
        if title and DocSettings:hasSidecarFile(path) then
            local doc = DocSettings:open(path)
            local annotations = doc:readSetting("annotations") or legacyAnnotations(doc)
            local seen = 0
            for i = #annotations, 1, -1 do
                local item = annotations[i]
                local text = asText(item.text):gsub("%s+", " "):match("^%s*(.-)%s*$")
                if item.drawer and text ~= "" and (item.pos0 or item.page) then
                    passages[#passages + 1] = { path = path, title = title, text = text, page = item.page, pos0 = item.pos0 }
                    seen = seen + 1
                    if seen == 3 then break end
                end
            end
            selected = selected + 1
            files[path] = nil
            if selected == 8 then break end
        end
    end
    return passages
end

function Notebook.openHomePassage(entry)
    local ReaderUI = require("apps/reader/readerui")
    ReaderUI:showReader(entry.path, nil, nil, nil, function()
        local reader = ReaderUI.instance
        if reader and reader.document and reader.document.file == entry.path then
            reader:handleEvent(Event:new("CWAHomePassage", entry))
        end
    end)
end

function Notebook.gotoHomePassage(plugin, entry)
    local ui = plugin.ui
    if not activeDocument(plugin) or ui.document.file ~= entry.path then return end
    plugin.notebook_return = ui.link:getCurrentLocation()
    ui.link:addCurrentLocationToStack()
    ui.bookmark:gotoBookmark(entry.page, entry.pos0)
    return true
end

local function restoreValid(document, item)
    return type(item) == "table" and type(item.page) == "string" and validPosition(item.page)
        and document:isXPointerInDocument(item.page)
        and (not item.pos1 or (type(item.pos1) == "string" and validPosition(item.pos1)
            and document:isXPointerInDocument(item.pos1)))
end

function Notebook.restore(plugin)
    local document, config = activeDocument(plugin), configuration(plugin)
    if not document or not plugin.ui.rolling then return end
    if not config then
        notify(_("Log in to CWA to restore this book’s annotations."))
        return
    end
    if not NetworkMgr:isConnected() then
        NetworkMgr:runWhenOnline(function()
            if NetworkMgr:isConnected() and activeDocument(plugin) == document then Notebook.restore(plugin) end
        end)
        return
    end
    if running then
        notify(_("The Reading Notebook is already syncing."))
        return
    end
    local hash = Client.checksum(document.file)
    if not hash or #hash ~= 32 or not hash:match("^%x+$") then
        notify(_("Could not identify this edition of the book."))
        return
    end
    run(function()
        local records, cursor, skipped = {}, 0, 0
        repeat
            local response, status = transfer(config, "?document=" .. hash:lower() .. "&after=" .. cursor)
            if not response or type(response.entries) ~= "table" then notify(message(status)); return end
            for _, item in ipairs(response.entries) do records[#records + 1] = item end
            if type(response.next) == "number" and response.next % 1 == 0 and response.next > cursor then
                cursor = response.next
            else
                cursor = nil
            end
            if activeDocument(plugin) ~= document then return end
        until not cursor
        local ui = plugin.ui
        local added = 0
        local present = {}
        for _, item in ipairs(ui.annotation.annotations) do
            if (item.drawer or item.note) and type(item.page) == "string" then
                present[item.page .. "\n" .. asText(item.pos1)] = true
            end
        end
        for _, item in ipairs(records) do
            if restoreValid(document, item) then
                local key = item.page .. "\n" .. asText(item.pos1)
                if not present[key] then
                    local annotation = { page = item.page }
                    for _, field in ipairs(fields) do
                        if type(item[field]) == "string" and item[field] ~= "" then annotation[field] = item[field] end
                    end
                    annotation.text = asText(item.text)
                    local note = asText(item.note)
                    annotation.note = note ~= "" and note or nil
                    if item.pos1 then
                        annotation.pos0 = item.page
                        annotation.pos1 = item.pos1
                        annotation.drawer = annotation.drawer or "lighten"
                    else
                        annotation.drawer = nil
                    end
                    local index = ui.annotation:addItem(annotation)
                    present[key] = true
                    added = added + 1
                    local event = { annotation, index_modified = index }
                    event[annotation.note and "nb_notes_added" or "nb_highlights_added"] = 1
                    ui:handleEvent(Event:new("AnnotationsModified", event))
                end
            else
                skipped = skipped + 1
            end
        end
        if added > 0 then
            ui:saveSettings()
            UIManager:setDirty(ui.dialog, "ui")
        end
        notify(T(_("Reading Notebook: %1 annotations restored, %2 incompatible."), added, skipped))
    end, function() notify(message()) end)
end

function Notebook.menu(plugin)
    return {
        text = _("Reading Notebook"),
        sub_item_table = {
            {
                text = _("Return to my reading position"),
                enabled_func = function() return activeDocument(plugin) ~= nil and plugin.notebook_return ~= nil end,
                callback = function() Notebook.returnToReading(plugin) end,
            },
            {
                text = _("Book passages"),
                enabled_func = function() return activeDocument(plugin) ~= nil end,
                callback = function() Notebook.showPassages(plugin) end,
            },
            {
                text = _("Back up existing highlights now"),
                callback = function() Notebook.sync(plugin, true) end,
            },
            {
                text = _("Back up annotations automatically"),
                checked_func = function() return plugin.settings.notebook_auto_sync end,
                callback = function()
                    plugin.settings.notebook_auto_sync = not plugin.settings.notebook_auto_sync
                    save(plugin)
                    if plugin.settings.notebook_auto_sync then Notebook.sync(plugin, false) end
                end,
                keep_menu_open = true,
            },
            {
                text = _("Restore annotations for this book"),
                enabled_func = function() return activeDocument(plugin) and plugin.ui.rolling end,
                callback = function() Notebook.restore(plugin) end,
            },
        },
    }
end

return Notebook

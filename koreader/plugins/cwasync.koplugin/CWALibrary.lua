local Client = require("CWALibraryClient")
local Collections = require("CWALibraryCollections")
local ConfirmBox = require("ui/widget/confirmbox")
local DocSettings = require("docsettings")
local InfoMessage = require("ui/widget/infomessage")
local InputDialog = require("ui/widget/inputdialog")
local NetworkMgr = require("ui/network/manager")
local Notification = require("ui/widget/notification")
local Trapper = require("ui/trapper")
local UIManager = require("ui/uimanager")
local ffiutil = require("ffi/util")
local lfs = require("libs/libkoreader-lfs")
local logger = require("logger")
local md5 = require("ffi/sha2").md5
local time = require("ui/time")
local util = require("util")
local T = ffiutil.template
local _ = require("gettext")

local Library = {}
local DEFAULT_DIRECTORY = "/mnt/us/documents/CWA"
local DEFAULT_TBR_SHELF = "Da leggere"
local AUTO_INTERVAL = time.s(20 * 60)
local UI_WORK_SLICE = time.ms(25)
local STAGING_NAME = "/.cwasync-downloads"

-- Keep the attempt interval across Reader and File Manager instance changes.
local last_attempt, running, confirming
local hash_overrides = {}

local function fileExists(path)
    return lfs.symlinkattributes(path, "mode") == "file"
end

local function show(text)
    UIManager:show(InfoMessage:new{ text = text })
end

local function notify(text)
    Notification:notify(text, Notification.SOURCE_ALWAYS_SHOW)
end

local function yieldToInput(run)
    if time.now() - run.last_yield < UI_WORK_SLICE then return end
    -- A positive delay lets KOReader poll input before resuming local work.
    UIManager:scheduleIn(0.01, coroutine.resume, coroutine.running())
    coroutine.yield()
    run.last_yield = time.now()
end

local function runTransfer(run, task)
    -- A table gives Trapper a cancellation callback without putting a widget on screen.
    local completed, result, detail, status, code = Trapper:dismissableRunInSubprocess(task, run)
    run.dismiss_callback = nil
    run.last_yield = time.now()
    return completed, result, detail, status, code
end

local function cancelSync()
    local run = running
    if not run or run.cancelled or run.finalizing then return end
    run.cancelled = true
    if run.dismiss_callback then run.dismiss_callback() end
end

local function refreshFileManager()
    local file_manager = require("apps/filemanager/filemanager").instance
    if file_manager then file_manager:onRefresh() end
end

local function save(settings)
    G_reader_settings:saveSetting("cwasync", settings)
    G_reader_settings:flush()
end

local function epubFormat(book)
    if type(book.formats) ~= "table" then return end
    for _, format in ipairs(book.formats) do
        if type(format) == "table" and type(format.format) == "string" and format.format:lower() == "epub" then
            return format
        end
    end
end

local function checksumToReplace(format, path)
    if type(format.checksum) ~= "string" or type(format.previous_checksums) ~= "table"
            or not format.previous_checksums[1] then return end
    local checksum = Client.checksum(path)
    if not checksum or checksum == format.checksum:lower() then return end
    for _, previous in ipairs(format.previous_checksums) do
        if type(previous) == "string" and checksum == previous:lower() then return checksum end
    end
end

local function newPath(directory, book)
    local title = type(book.title) == "string" and book.title or ""
    title = title:gsub("[%c]", " "):gsub("^[.%s]+", "")
    local stem = util.getSafeFilename((title ~= "" and title or "Book") .. ".epub", directory, 170):sub(1, -6)
    stem = stem:gsub("^[.%s]+", "")
    if stem == "" then stem = "Book" end
    local base = directory .. "/" .. stem .. " [CWA " .. book.id .. "]"
    local path, n = base .. ".epub", 1
    while lfs.symlinkattributes(path, "mode") or DocSettings:hasSidecarFile(path)
            or lfs.symlinkattributes(path:sub(1, -6) .. ".sdr", "mode") do
        n = n + 1
        path = base .. " (" .. n .. ").epub"
    end
    return path
end

local function cleanStaging(directory)
    local staging = directory .. STAGING_NAME
    if lfs.symlinkattributes(staging, "mode") ~= "directory" then return end
    for name in lfs.dir(staging) do
        if name:match("^cwa%-%x+%.part$") and fileExists(staging .. "/" .. name) then
            os.remove(staging .. "/" .. name)
        end
    end
end

local function activeReader(path)
    local reader = require("apps/reader/readerui").instance
    local file = reader and reader.document and reader.document.file
    if path and file and (ffiutil.realpath(file) or file) == path then return reader end
end

local function hashDirectory(checksum)
    return DocSettings.getSidecarStorage("hash") .. "/" .. checksum:sub(1, 2) .. "/" .. checksum .. ".sdr"
end

local function copyHashSidecar(old_checksum, new_checksum)
    if not old_checksum or not new_checksum or old_checksum == new_checksum then return true end
    local old_dir = hashDirectory(old_checksum)
    if lfs.symlinkattributes(old_dir, "mode") ~= "directory" then return true end
    local new_dir = hashDirectory(new_checksum)
    if not util.makePath(new_dir) or lfs.symlinkattributes(new_dir, "mode") ~= "directory" then return false end
    for name in lfs.dir(old_dir) do
        local source, destination = old_dir .. "/" .. name, new_dir .. "/" .. name
        if fileExists(source) and not lfs.symlinkattributes(destination, "mode") then
            local temp = destination .. ".cwasync-part"
            if ffiutil.copyFile(source, temp) ~= nil or lfs.attributes(temp, "size") ~= lfs.attributes(source, "size")
                    or not os.rename(temp, destination) then
                return false
            end
        end
    end
    return true
end

local function updateSidecar(path, checksum)
    if not checksum then return true end
    if not next(hash_overrides) then
        -- KOReader caches hash-sidecar paths for the process lifetime.
        local getSidecarDir = DocSettings.getSidecarDir
        function DocSettings:getSidecarDir(file, location)
            if hash_overrides[file] and (location or G_reader_settings:readSetting("document_metadata_folder", "doc")) == "hash" then
                return hashDirectory(hash_overrides[file])
            end
            return getSidecarDir(self, file, location)
        end
    end
    hash_overrides[path] = checksum
    if not DocSettings:hasSidecarFile(path) then return true end
    local reader = activeReader(path)
    local sidecar = reader and reader.doc_settings or DocSettings:open(path)
    sidecar:saveSetting("partial_md5_checksum", checksum)
    return sidecar:flush(nil, true)
end

local function recoverPromotion(settings, account)
    local pending = account.pending
    if not pending then return true end
    local record = pending.record
    -- A successful rename consumes the staged file. Check the destination too,
    -- in case the device was restarted and the file changed over USB.
    if not lfs.symlinkattributes(pending.staged, "mode") and fileExists(record.path)
            and lfs.attributes(record.path, "size") == record.size
            and Client.checksum(record.path) == record.checksum then
        account.books[pending.id] = record
        if pending.replacement and not updateSidecar(record.path, record.checksum) then
            return false
        end
    end
    account.pending = nil
    save(settings)
    return true
end

local function promote(plugin, account, book, path, staged, download, prior_checksum, replacement)
    if not fileExists(staged) or lfs.attributes(staged, "size") ~= download.size then
        return nil, "downloaded file is missing or has the wrong size"
    end
    if prior_checksum then
        if not fileExists(path) or Client.checksum(path) ~= prior_checksum or activeReader(path) then
            return nil, "destination changed during download"
        end
    elseif lfs.symlinkattributes(path, "mode") then
        return nil, "destination already exists"
    end
    local checksum = download.checksum
    if replacement and not checksum then return nil, "unable to read replacement checksum" end
    if replacement and not copyHashSidecar(prior_checksum or (account.books[tostring(book.id)] or {}).checksum, checksum) then
        return nil, "unable to preserve the hash sidecar"
    end
    local record = { path = path, uuid = book.uuid, checksum = checksum, size = download.size, downloaded_at = os.time() }
    account.pending = { id = tostring(book.id), staged = staged, record = record, replacement = replacement }
    save(plugin.settings)
    local ok, err = os.rename(staged, path)
    if not ok then
        account.pending = nil
        save(plugin.settings)
        return nil, err
    end
    account.books[tostring(book.id)] = record
    if not replacement or updateSidecar(path, checksum) then
        account.pending = nil
    end
    save(plugin.settings)
    return true, account.pending and "unable to save the book's sidecar checksum" or nil
end

local function removalCandidates(account, available)
    local candidates = {}
    for id, record in pairs(account.books) do
        if not available[id] and not record.removed and fileExists(record.path) and record.checksum
                and not activeReader(record.path) and not Collections.hasManualEntry(record.path)
                and lfs.attributes(record.path, "size") == record.size
                and Client.checksum(record.path) == record.checksum then
            candidates[id] = record
        end
    end
    return candidates
end

local function removeBooks(settings, account, available, candidates)
    local removed, errors = 0, 0
    local current = removalCandidates(account, available)
    for id, record in pairs(candidates) do
        if current[id] == record then
            if os.remove(record.path) then
                -- Retain the path so a future grant can reuse the book's sidecar.
                record.removed = true
                removed = removed + 1
            else
                errors = errors + 1
                logger.warn("CWASync: could not remove unavailable book", id)
            end
        end
    end
    if removed > 0 then save(settings) end
    return removed, errors
end

function Library.tbrShelf(settings)
    return settings.library_tbr_shelf or DEFAULT_TBR_SHELF
end

local function desiredCollections(settings, books, account, run)
    local wanted = {}
    local tbr_shelf = Library.tbrShelf(settings)
    local all_shelves = settings.library_all_shelves
    local function add(name, path)
        wanted[name] = wanted[name] or {}
        wanted[name][path] = true
    end
    for _, book in ipairs(books) do
        local record = account.books[tostring(book.id)]
        if record and not record.removed and record.uuid == book.uuid and fileExists(record.path) then
            if type(book.shared_by) == "string" then add(Collections.shared, record.path) end
            for _, shelf in ipairs(type(book.shelves) == "table" and book.shelves or {}) do
                if type(shelf) == "string" and shelf ~= "" then
                    if shelf == tbr_shelf then
                        add(Collections.to_be_read, record.path)
                    end
                    if all_shelves then add(Collections.shelfName(shelf), record.path) end
                end
            end
        end
        yieldToInput(run)
    end
    return wanted
end

local function runSync(plugin, config, run, summary, requested)
    local settings = plugin.settings
    local account_key = md5(config.server .. "\n" .. config.username)
    settings.library_accounts = settings.library_accounts or {}
    local account = settings.library_accounts[account_key] or { books = {} }
    settings.library_accounts[account_key] = account
    if not recoverPromotion(settings, account) then
        return _("Could not update the settings of a previously downloaded book.")
    end
    local directories = { [config.directory] = true }
    for _, record in pairs(account.books) do
        directories[record.path:match("^(.+)/[^/]+$")] = true
    end
    for directory in pairs(directories) do cleanStaging(directory) end
    local completed, body, err, status, code = runTransfer(run, function()
        return Client.fetch(config)
    end)
    if not completed then
        run.cancelled = true
        return
    end
    if not body then
        logger.warn("CWASync: library feed failed:", err)
        if status == 401 then return _("CWA rejected the login. Check your username and password.") end
        if status == 503 and code == 1000 then return _("KOReader sync is disabled on the CWA server.") end
        return _("Could not load the CWA library. Check the server and network connection.")
    end
    local books, feed_error = Client.decodeFeed(body)
    if not books then
        logger.warn("CWASync: library feed rejected:", feed_error)
        return _("The CWA server returned an invalid library list.")
    end
    local queue = books
    if requested then
        queue = {}
        for _, book in ipairs(books) do
            if book.id == requested.id and book.uuid == requested.uuid and epubFormat(book) then
                queue[1] = book
                break
            end
        end
        if #queue == 0 then return _("This EPUB is no longer available to download from CWA.") end
    end
    if not util.makePath(config.directory) then
        return _("Could not create the CWA download folder.")
    end
    config.directory = ffiutil.realpath(config.directory) or config.directory
    local temp_name = "/cwa-" .. md5(tostring(UIManager:getTime()) .. account_key) .. ".part"
    local available = {}
    for _, book in ipairs(books) do available[tostring(book.id)] = true end

    run.book_count = #queue
    for index, book in ipairs(queue) do
        yieldToInput(run)
        if run.cancelled then break end
        run.book_index = index
        local format = epubFormat(book)
        local record = account.books[tostring(book.id)]
        if record and (record.uuid ~= book.uuid or (record.removed and lfs.symlinkattributes(record.path, "mode"))) then
            record = nil
        end
        local path = record and record.path
        local mode = path and lfs.symlinkattributes(path, "mode")
        local prior_checksum
        if format and mode == "file" and not activeReader(path) then
            prior_checksum = checksumToReplace(format, path)
        end
        if format and (mode == nil or prior_checksum) then
            path = path or newPath(config.directory, book)
            local staging = path:match("^(.+)/[^/]+$") .. STAGING_NAME
            if not util.makePath(staging) or lfs.symlinkattributes(staging, "mode") ~= "directory" then
                return _("Could not create the CWA download folder.")
            end
            local staged = staging .. temp_name
            local finished, download, err = runTransfer(run, function()
                return Client.download(config, format, staged)
            end)
            if not finished then
                run.cancelled = true
                break
            end
            local saved
            if download then
                if type(format.checksum) == "string" and download.checksum ~= format.checksum:lower() then
                    logger.warn("CWASync: downloaded checksum differs from the CWA feed for book", book.id)
                end
                saved, err = promote(plugin, account, book, path, staged, download, prior_checksum, record ~= nil)
            end
            if saved then
                if prior_checksum then summary.updated = summary.updated + 1 else summary.new = summary.new + 1 end
            end
            if not saved or err then
                summary.errors = summary.errors + 1
                logger.warn("CWASync: book download or update failed", book.id, err)
            end
            os.remove(staged)
            if account.pending then break end
        elseif not format then
            summary.errors = summary.errors + 1
            logger.warn("CWASync: missing EPUB format for book", book.id)
        end
    end
    run.finalizing = true
    Collections.sync(account_key, desiredCollections(settings, books, account, run), function()
        yieldToInput(run)
    end)
    if requested or run.cancelled or account.pending or settings.library_removal == "never" then return end
    local candidates = removalCandidates(account, available)
    if not next(candidates) then return end
    if settings.library_removal == "automatic" then
        local removed, errors = removeBooks(settings, account, available, candidates)
        summary.removed = removed
        summary.errors = summary.errors + errors
    else
        return nil, function(done)
            local count = 0
            for _ in pairs(candidates) do count = count + 1 end
            confirming = true
            UIManager:show(ConfirmBox:new{
                text = T(_("%1 downloaded book(s) are no longer in your CWA library. Remove them from this Kindle?"), count),
                ok_text = _("Remove books"),
                cancel_text = _("Keep books"),
                ok_callback = function()
                    confirming = false
                    local removed, errors = removeBooks(settings, account, available, candidates)
                    summary.removed = removed
                    summary.errors = summary.errors + errors
                    done()
                end,
                cancel_callback = function()
                    confirming = false
                    done()
                end,
            })
        end
    end
end

local function progressText(run)
    if run.finalizing then return _("Updating CWA collections…") end
    if run.book_index then return T(_("CWA library: book %1 of %2"), run.book_index, run.book_count) end
    return _("Checking the CWA library…")
end

function Library.localPath(plugin, book)
    local settings = plugin.settings
    local server = Client.serverAddress(settings.server)
    if not server or not settings.username or not settings.password then return end
    local account_key = md5(server .. "\n" .. settings.username)
    local account = (settings.library_accounts or {})[account_key]
    local record = account and account.books[tostring(book.id)]
    if record and record.uuid == book.uuid and not record.removed and fileExists(record.path) then
        return record.path
    end
end

function Library.sync(plugin, interactive, requested, callback)
    if plugin.closed then return end
    local settings = plugin.settings
    local now = UIManager:getTime()
    if not interactive and (not settings.library_auto_sync or not NetworkMgr:isConnected()
            or (last_attempt and now - last_attempt < AUTO_INTERVAL)) then return end
    if running then
        if interactive then notify(progressText(running)) end
        return
    end
    if confirming then
        if interactive then notify(_("A CWA library sync is waiting for your confirmation.")) end
        return
    end
    local server = Client.serverAddress(settings.server)
    if not server or not settings.username or not settings.password then
        if interactive then show(_("Set the CWA server address and log in before syncing the library.")) end
        return
    end
    if interactive and not NetworkMgr:isConnected() then
        NetworkMgr:runWhenOnline(function()
            if NetworkMgr:isConnected() then Library.sync(plugin, true, requested, callback) end
        end)
        return
    end
    local config = {
        server = server,
        username = settings.username,
        password = settings.password,
        directory = settings.library_directory or DEFAULT_DIRECTORY,
    }
    if not requested then last_attempt = now end
    local run = { last_yield = time.now() }
    running = run
    if requested then
        notify(T(_("Downloading %1 in the background."), requested.title))
    elseif interactive then
        notify(_("Syncing the CWA library in the background."))
    end
    Trapper:wrap(function()
        local summary = { new = 0, updated = 0, removed = 0, errors = 0 }
        local ok, message, ask = xpcall(function()
            return runSync(plugin, config, run, summary, requested)
        end, debug.traceback)
        running = nil
        if not ok then
            logger.warn("CWASync: library synchronization failed:", message)
            message = _("Could not finish syncing the CWA library.")
        end
        local function done()
            if summary.new + summary.updated + summary.removed > 0 then refreshFileManager() end
            if requested then
                if run.cancelled then
                    notify(_("Download cancelled."))
                elseif message or summary.errors > 0 or not Library.localPath(plugin, requested) then
                    notify(message or _("Could not download this EPUB."))
                else
                    notify(T(_("%1 is ready to open."), requested.title))
                    if callback then callback() end
                end
            elseif interactive then
                local totals = T(_("CWA library: %1 new, %2 updated, %3 removed, %4 errors."),
                    summary.new, summary.updated, summary.removed, summary.errors + (message and 1 or 0))
                if run.cancelled then totals = _("Library sync cancelled.") .. "\n\n" .. totals end
                if message then totals = message .. "\n\n" .. totals end
                notify(totals)
            elseif summary.new + summary.updated > 0 then
                notify(T(_("CWA library: %1 new, %2 updated."), summary.new, summary.updated))
            end
        end
        if ask then ask(done) else done() end
    end)
end

local function editSetting(plugin, menu, key, title, default, validate)
    local dialog
    dialog = InputDialog:new{
        title = title,
        input = plugin.settings[key] or default,
        buttons = {{
            { text = _("Cancel"), id = "close", callback = function() UIManager:close(dialog) end },
            { text = _("Save"), is_enter_default = true, callback = function()
                local value = dialog:getInputText():match("^%s*(.-)%s*$")
                if not validate(value) then return end
                plugin.settings[key] = value
                save(plugin.settings)
                UIManager:close(dialog)
                if menu then menu:updateItems() end
            end },
        }},
    }
    UIManager:show(dialog)
    dialog:onShowKeyboard()
end

function Library.menu(plugin)
    local settings = plugin.settings
    local removals = {}
    for _, option in ipairs({ { "ask", _("Ask") }, { "never", _("Never") }, { "automatic", _("Automatically") } }) do
        removals[#removals + 1] = {
            text = option[2],
            checked_func = function() return (settings.library_removal or "ask") == option[1] end,
            callback = function() settings.library_removal = option[1]; save(settings) end,
        }
    end
    return {
        text = _("CWA Library"),
        sub_item_table = {
            {
                text_func = function() return running and progressText(running) or _("Sync library now") end,
                callback = function() Library.sync(plugin, true) end,
            },
            {
                text = _("Cancel library sync"),
                enabled_func = function() return running and not running.cancelled and not running.finalizing end,
                callback = cancelSync,
            },
            {
                text = _("Sync library automatically"),
                checked_func = function() return settings.library_auto_sync end,
                callback = function() settings.library_auto_sync = not settings.library_auto_sync; save(settings) end,
            },
            {
                text_func = function() return T(_("Download folder: %1"), settings.library_directory or DEFAULT_DIRECTORY) end,
                keep_menu_open = true,
                callback = function(menu)
                    editSetting(plugin, menu, "library_directory", _("CWA download folder"), DEFAULT_DIRECTORY, function(value)
                        if not value:match("^/[^/]") or value:find("[%c]") or not value:find("[^/]$") then
                            show(_("Enter an absolute folder path without a trailing slash."))
                            return false
                        end
                        return true
                    end)
                end,
            },
            {
                text_func = function() return T(_("To Be Read shelf: %1"), Library.tbrShelf(settings)) end,
                keep_menu_open = true,
                callback = function(menu)
                    editSetting(plugin, menu, "library_tbr_shelf", _("CWA shelf for To Be Read"), DEFAULT_TBR_SHELF, function(value)
                        return value ~= ""
                    end)
                end,
            },
            {
                text = _("Create a collection for every shelf"),
                checked_func = function() return settings.library_all_shelves end,
                callback = function() settings.library_all_shelves = not settings.library_all_shelves; save(settings) end,
            },
            { text = _("Remove books no longer in the CWA library"), sub_item_table = removals },
        },
        separator = true,
    }
end

return Library

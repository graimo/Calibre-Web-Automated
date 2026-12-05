local Client = require("CWALibraryClient")
local DataStorage = require("datastorage")
local NetworkMgr = require("ui/network/manager")
local Notification = require("ui/widget/notification")
local Trapper = require("ui/trapper")
local UIManager = require("ui/uimanager")
local lfs = require("libs/libkoreader-lfs")
local logger = require("logger")
local md5 = require("ffi/sha2").md5
local time = require("ui/time")
local util = require("util")
local T = require("ffi/util").template
local _ = require("gettext")

local Activity = {}
local BATCH_SIZE = 500
local AUTO_INTERVAL = time.s(10 * 60)
local PROJECTION = [[
    SELECT p.rowid, p.id_book, p.page, p.start_time, p.duration, b.md5, b.title, b.authors
      FROM page_stat_data AS p LEFT JOIN book AS b ON b.id = p.id_book
]]
local running, last_attempt

local function notify(text)
    Notification:notify(text, Notification.SOURCE_ALWAYS_SHOW)
end

local function configFor(settings)
    local server = Client.serverAddress(settings.server)
    if server and settings.username and settings.password then
        return { server = server, username = settings.username, password = settings.password },
            md5(server .. "\n" .. settings.username)
    end
end

local function save(settings)
    G_reader_settings:saveSetting("cwasync", settings)
    G_reader_settings:flush()
end

local function fingerprint(row)
    return md5(table.concat({
        tostring(row[2]), tostring(row[3]), tostring(row[4]), tostring(row[5]), tostring(row[6]),
    }, "\n"))
end

local function metadata(value)
    return type(value) == "string" and util.fixUtf8(value:gsub("%z", ""):sub(1, 384), "") or ""
end

local function readBatch(conn, cursor)
    -- SQLite integers may be LuaJIT cdata, which KOReader cannot write as Lua settings.
    if cursor and (type(cursor.rowid) ~= "number" or cursor.rowid < 1) then cursor = nil end
    if cursor then
        local lookup = conn:prepare(PROJECTION .. " WHERE p.rowid = ?")
        local row = lookup:bind(cursor.rowid):step()
        lookup:close()
        if not row or fingerprint(row) ~= cursor.anchor then cursor = nil end
    end
    local stmt = conn:prepare(PROJECTION .. " WHERE p.rowid > ? ORDER BY p.rowid LIMIT ?")
    stmt:bind(cursor and cursor.rowid or 0, BATCH_SIZE)
    local payload = { version = 1, books = {}, pages = {} }
    local scanned, skipped, last = 0, 0, nil
    local row = stmt:step()
    while row do
        scanned, last = scanned + 1, row
        local page, started, seconds, checksum = tonumber(row[3]), tonumber(row[4]), tonumber(row[5]), row[6]
        if type(checksum) == "string" and #checksum == 32 and checksum:match("^%x+$")
                and page and page % 1 == 0 and page >= 1 and page <= 1000000
                and started and started % 1 == 0 and started > 0 and started < 4102444800
                and seconds and seconds % 1 == 0 and seconds >= 1 and seconds <= 86400 then
            checksum = checksum:lower()
            payload.books[checksum] = payload.books[checksum] or { metadata(row[7]), metadata(row[8]) }
            payload.pages[#payload.pages + 1] = { checksum, page, started, seconds, os.date("%Y-%m-%d", started) }
        else
            skipped = skipped + 1
        end
        row = stmt:step()
    end
    stmt:close()
    return payload, {
        cursor = last and { rowid = assert(tonumber(last[1])), anchor = fingerprint(last) } or cursor,
        done = scanned < BATCH_SIZE,
        accepted = #payload.pages,
        skipped = skipped,
    }
end

local function sendBatch(path, config, cursor)
    local opened, conn = pcall(require("lua-ljsqlite3/init").open, path, "ro")
    if not opened then return nil, "Could not open KOReader statistics" end
    local ok, payload, batch = pcall(function()
        conn:set_busy_timeout(1500)
        conn:exec("BEGIN")
        return readBatch(conn, cursor)
    end)
    conn:close()
    if not ok then return nil, "Could not read KOReader statistics" end
    if batch.accepted > 0 then
        local response, err, status = Client.readingActivity(config, payload)
        if not response or response.accepted ~= batch.accepted then return nil, err, status end
    end
    return batch
end

function Activity.sync(plugin, interactive)
    local settings = plugin.settings
    if plugin.closed or (not interactive and not settings.activity_auto_sync) then return end
    if running then
        if interactive then notify(_("Reading statistics are already syncing.")) end
        return
    end
    if not NetworkMgr:isConnected() then
        if interactive then notify(_("Connect to Wi-Fi to sync reading statistics.")) end
        return
    end
    local config, key = configFor(settings)
    if not config then
        if interactive then notify(_("Log in to CWA to sync reading statistics.")) end
        return
    end
    local path = DataStorage:getSettingsDir() .. "/statistics.sqlite3"
    if lfs.attributes(path, "mode") ~= "file" then
        if interactive then notify(_("KOReader has no reading statistics to sync yet.")) end
        return
    end
    local now = UIManager:getTime()
    if not interactive and last_attempt and last_attempt.key == key
            and now - last_attempt.time < AUTO_INTERVAL then return end
    last_attempt = { key = key, time = now }
    local run = {}
    running = run
    if interactive then notify(_("Syncing reading statistics in the background.")) end
    Trapper:wrap(function()
        local accepted, skipped, status = 0, 0
        local ok, synced = pcall(function()
            local checkpoints = settings.activity_checkpoints or {}
            local cursor = checkpoints[key]
            while not run.cancelled and NetworkMgr:isConnected() and (interactive or settings.activity_auto_sync) do
                local _config, current_key = configFor(settings)
                if current_key ~= key then return false end
                local completed, batch, err, http = Trapper:dismissableRunInSubprocess(function()
                    return sendBatch(path, config, cursor)
                end, run)
                run.dismiss_callback = nil
                if not completed or run.cancelled then return false end
                if not batch then
                    status = http
                    logger.dbg("CWASync: reading activity batch failed:", err)
                    return false
                end
                accepted, skipped = accepted + batch.accepted, skipped + batch.skipped
                if batch.cursor and (not cursor or batch.cursor.rowid ~= cursor.rowid
                        or batch.cursor.anchor ~= cursor.anchor) then
                    cursor = batch.cursor
                    checkpoints[key] = cursor
                    settings.activity_checkpoints = checkpoints
                    save(settings)
                elseif not batch.cursor and cursor then
                    checkpoints[key], cursor = nil, nil
                    save(settings)
                end
                if batch.done then return true end
            end
        end)
        running = nil
        if not ok then logger.warn("CWASync: reading activity sync failed:", synced) end
        if interactive then
            if run.cancelled then
                notify(_("Reading statistics sync cancelled."))
            elseif not ok or not synced then
                notify(status == 404 and _("Update CWA to sync reading statistics.")
                    or _("Could not sync all reading statistics. Try again to resume."))
            else
                notify(T(_("Reading statistics: %1 entries sent, %2 skipped."), accepted, skipped))
            end
        end
    end)
end

function Activity.menu(plugin)
    return {
        text = _("Reading statistics"),
        sub_item_table = {
            {
                text = _("Sync reading statistics now"),
                callback = function() Activity.sync(plugin, true) end,
            },
            {
                text = _("Sync reading statistics automatically"),
                checked_func = function() return plugin.settings.activity_auto_sync == true end,
                callback = function()
                    local settings = plugin.settings
                    settings.activity_auto_sync = not settings.activity_auto_sync
                    save(settings)
                    if settings.activity_auto_sync then
                        Activity.sync(plugin, true)
                    end
                end,
            },
            {
                text = _("Cancel reading statistics sync"),
                enabled_func = function() return running and not running.cancelled end,
                callback = function()
                    local run = running
                    if not run then return end
                    run.cancelled = true
                    if run.dismiss_callback then run.dismiss_callback() end
                end,
            },
        },
    }
end

return Activity

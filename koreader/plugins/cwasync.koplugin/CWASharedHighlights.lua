local Client = require("CWALibraryClient")
local Blitbuffer = require("ffi/blitbuffer")
local ConfirmBox = require("ui/widget/confirmbox")
local Device = require("device")
local Menu = require("ui/widget/menu")
local NetworkMgr = require("ui/network/manager")
local Notification = require("ui/widget/notification")
local Trapper = require("ui/trapper")
local UIManager = require("ui/uimanager")
local Json = require("json")
local md5 = require("ffi/sha2").md5
local T = require("ffi/util").template
local _ = require("gettext")

local Shared = {}
local MODULE = "cwa_shared_highlights"
local MAX_HIGHLIGHTS = 1000

local function notify(message)
    Notification:notify(message, Notification.SOURCE_ALWAYS_SHOW)
end

local function documentFor(plugin)
    local ui = plugin.ui
    local document = not plugin.closed and ui.rolling and ui.document
    if document and ui.annotation and ui.view and ui.view.registerViewModule
            and type(document.file) == "string" and document.file:lower():match("%.epub$") then
        return document
    end
end

local function configuration(plugin)
    local settings = plugin.settings
    local server = Client.serverAddress(settings.server)
    if server and settings.username and settings.password then
        return { server = server, username = settings.username, password = settings.password },
            md5(server .. "\n" .. settings.username)
    end
end

local function updateShareFlag(plugin, key, enabled)
    local shares = plugin.settings.shared_highlight_books or {}
    plugin.settings.shared_highlight_books = shares
    shares[key] = enabled and true or nil
    G_reader_settings:saveSetting("cwasync", plugin.settings)
    G_reader_settings:flush()
end

local function statusMessage(status)
    if status == 401 then return _("CWA rejected the login.") end
    if status == 404 then return _("Shared highlights are unavailable for this EPUB on CWA.") end
    return _("Could not sync shared highlights with CWA.")
end

local function run(plugin, interactive, task)
    local document = documentFor(plugin)
    if not document then return end
    local config, account = configuration(plugin)
    if not config or not NetworkMgr:isConnected() then
        if interactive then notify(_("Log in to CWA and connect to Wi-Fi to sync shared highlights.")) end
        return
    end
    if plugin.cwa_shared_busy then
        if interactive then notify(_("Shared highlights are already syncing.")) end
        return
    end
    plugin.cwa_shared_busy = true
    Trapper:wrap(function()
        local function isCurrent()
            local _config, current = configuration(plugin)
            return documentFor(plugin) == document and current == account
        end
        local ok = pcall(function()
            local hash = plugin.cwa_shared_document == document and plugin.cwa_shared_hash
            if not hash then
                local completed, result = Trapper:dismissableRunInSubprocess(
                    function() return Client.checksum(document.file) end, {}, true)
                if not completed or not isCurrent() then return end
                if type(result) ~= "string" or #result ~= 32 or not result:match("^%x+$") then
                    if interactive then notify(_("Could not identify this edition of the book.")) end
                    return
                end
                hash = result:lower()
                plugin.cwa_shared_hash = hash
                plugin.cwa_shared_document = document
            end
            local key = account .. ":" .. hash
            local function transfer(after, change)
                local completed, response, _error, status = Trapper:dismissableRunInSubprocess(
                    function() return Client.sharedHighlights(config, hash, after, change) end, {})
                if completed and isCurrent() then return response, status end
            end
            task(document, key, transfer, isCurrent)
        end)
        plugin.cwa_shared_busy = nil
        if not ok and interactive and isCurrent() then notify(statusMessage()) end
        if plugin.cwa_shared_update_pending then
            plugin.cwa_shared_update_pending = nil
            Shared.modified(plugin)
        end
    end)
end

local function validPosition(value)
    return type(value) == "string" and #value <= 4096 and value:sub(1, 1) == "/" and not value:find("[%c]")
end

local function localHighlights(plugin)
    local entries, skipped, bytes = {}, 0, 0
    for _, item in ipairs(plugin.ui.annotation.annotations) do
        local start, finish, quote = item.pos0 or item.page, item.pos1, item.text
        if item.drawer and validPosition(start) and validPosition(finish) and type(quote) == "string"
                and quote:find("%S") then
            local entry = { start = start, ["end"] = finish, text = quote }
            local size = #quote <= 4096 and #Json.encode(entry) + 1 or 0
            if #entries >= MAX_HIGHLIGHTS or #quote > 4096 or bytes + size > 4 * 1024 * 1024 - 128 then
                skipped = skipped + 1
            else
                bytes = bytes + size
                entries[#entries + 1] = entry
            end
        end
    end
    return entries, skipped
end

local function publish(plugin, action)
    local interactive = action ~= "update"
    run(plugin, interactive, function(_document, key, transfer, isCurrent)
        local change, skipped = { action = action }, 0
        local flags = plugin.settings.shared_highlight_books
        if action == "update" and not (flags and flags[key]) then return end
        if action ~= "revoke" then change.entries, skipped = localHighlights(plugin) end
        local result, status = transfer(0, change)
        if not isCurrent() then return end
        if not result or type(result.published) ~= "boolean" then
            if interactive then notify(statusMessage(status)) end
            return
        end
        updateShareFlag(plugin, key, result.published)
        if action == "publish" then
            notify(T(_("%1 highlights shared with your co-readers."), #change.entries)
                .. (skipped > 0 and "\n" .. T(_("%1 highlights could not be shared."), skipped) or ""))
        elseif action == "revoke" then
            notify(_("Your highlights for this book are now private."))
        end
    end)
end

function Shared.modified(plugin)
    local flags = plugin.settings.shared_highlight_books
    if not flags or not next(flags) or not documentFor(plugin) then return end
    if plugin.cwa_shared_save_task then UIManager:unschedule(plugin.cwa_shared_save_task) end
    plugin.cwa_shared_save_task = function()
        plugin.cwa_shared_save_task = nil
        plugin.cwa_shared_update_pending = plugin.cwa_shared_busy and true or nil
        if not plugin.cwa_shared_update_pending then publish(plugin, "update") end
    end
    UIManager:scheduleIn(2, plugin.cwa_shared_save_task)
end

local function overlayFor(plugin, document, entries)
    local ui = plugin.ui
    local overlay = { entries = entries }
    function overlay:resetLayout()
        self.positions = nil
    end
    function overlay:paintTo(bb, origin_x, origin_y)
        if self.view.highlight_visible == false then return end
        if not self.positions then
            self.positions = {}
            for _, entry in ipairs(self.entries) do
                local first = document:getPosFromXPointer(entry.start)
                local last = document:getPosFromXPointer(entry["end"])
                if type(first) == "number" and type(last) == "number" and first <= last then
                    self.positions[#self.positions + 1] = { entry = entry, first = first, last = last }
                end
            end
            table.sort(self.positions, function(a, b) return a.first < b.first end)
        end
        local width, height = ui.dimen.w, ui.dimen.h
        local top = document:getCurrentPos()
        local pages = document:getVisiblePageCount()
        local bottom = top + height * pages
        if self.view.footer_visible then height = height - self.view.footer:getHeight() end
        local ink = Blitbuffer.COLOR_DARK_GRAY
        local stroke = math.max(1, Device.screen:scaleBySize(1))
        local sign = math.max(4, Device.screen:scaleBySize(9))
        local margins = document:getPageMargins()
        local painted_signs = {}
        for _, position in ipairs(self.positions) do
            if position.first > bottom then break end
            if position.last >= top then
                local entry = position.entry
                local boxes = document:getScreenBoxesFromPositions(entry.start, entry["end"], true)
                local marked = false
                for _, box in ipairs(boxes or {}) do
                    local left, right = math.max(0, box.x), math.min(width, box.x + box.w)
                    local line_y = box.y + box.h - stroke
                    if box.h > 0 and right > left and line_y >= 0 and line_y + stroke <= height then
                        bb:paintRect(origin_x + left, origin_y + line_y, right - left, stroke, ink)
                        if not marked then
                            marked = true
                            local edge = pages > 1 and right <= width / 2 and math.floor(width / 2) or width
                            local x = edge - math.floor((margins.right + sign) / 2)
                            local y = line_y - sign
                            local slot = math.floor(x / sign) .. ":" .. math.floor(y / sign)
                            if margins.right >= sign + 2 * stroke and right < x and y >= 0 and not painted_signs[slot] then
                                painted_signs[slot] = true
                                x, y = origin_x + x, origin_y + y
                                bb:paintRect(x, y, sign, stroke, ink)
                                bb:paintRect(x, y + sign - 2 * stroke, sign, stroke, ink)
                                bb:paintRect(x, y, stroke, sign - stroke, ink)
                                bb:paintRect(x + sign - stroke, y, stroke, sign - stroke, ink)
                                bb:paintRect(x + 2 * stroke, y + sign - stroke, stroke, 2 * stroke, ink)
                            end
                        end
                    end
                end
            end
        end
    end
    return overlay
end

local function hide(plugin)
    local view = plugin.ui.view
    if view and view.view_modules then view.view_modules[MODULE] = nil end
    plugin.cwa_shared_overlay = nil
    UIManager:setDirty(plugin.ui.dialog, "ui")
end

function Shared.refresh(plugin, interactive)
    run(plugin, interactive, function(document, _key, transfer, isCurrent)
        local entries, cursor = {}, 0
        repeat
            local result, status = transfer(cursor)
            if not isCurrent() or not plugin.cwa_shared_visible then return end
            if not result or type(result.entries) ~= "table" then
                hide(plugin)
                plugin.cwa_shared_visible = nil
                if interactive then notify(statusMessage(status)) end
                return
            end
            for _, entry in ipairs(result.entries) do
                if type(entry) == "table" and validPosition(entry.start) and validPosition(entry["end"])
                        and type(entry.text) == "string" and type(entry.shared_by) == "string"
                        and document:isXPointerInDocument(entry.start)
                        and document:isXPointerInDocument(entry["end"]) then
                    entries[#entries + 1] = entry
                end
            end
            local next_cursor = result.next
            cursor = type(next_cursor) == "number" and next_cursor > cursor and next_cursor < 10000 and next_cursor or nil
        until not cursor
        local overlay = overlayFor(plugin, document, entries)
        plugin.cwa_shared_overlay = overlay
        plugin.ui.view:registerViewModule(MODULE, overlay)
        UIManager:setDirty(plugin.ui.dialog, "ui")
        if interactive and #entries == 0 then notify(_("No co-reader has shared highlights for this EPUB yet.")) end
    end)
end

function Shared.reflow(plugin)
    if plugin.cwa_shared_overlay then plugin.cwa_shared_overlay:resetLayout() end
end

function Shared.close(plugin)
    if plugin.cwa_shared_save_task then UIManager:unschedule(plugin.cwa_shared_save_task) end
    plugin.cwa_shared_save_task = nil
    plugin.cwa_shared_update_pending = nil
    plugin.cwa_shared_visible = nil
    if plugin.cwa_shared_overlay then hide(plugin) end
end

local function showPassages(plugin)
    local overlay = plugin.cwa_shared_overlay
    if not overlay or #overlay.entries == 0 then return end
    local view, rows = nil, {}
    local ui = plugin.ui
    for _, entry in ipairs(overlay.entries) do
        rows[#rows + 1] = {
            text = entry.shared_by .. "\n" .. entry.text,
            callback = function()
                UIManager:close(view)
                if documentFor(plugin) then
                    ui.link:addCurrentLocationToStack()
                    ui.bookmark:gotoBookmark(entry.start, entry.start)
                end
            end,
        }
    end
    view = Menu:new{
        title = _("Shared highlights"), width = Device.screen:getWidth(),
        height = Device.screen:getHeight(), covers_fullscreen = true,
        is_borderless = true, is_popout = false, items_max_lines = 4, item_table = rows,
    }
    function view:onMenuSelect(item)
        item.callback()
        return true
    end
    UIManager:show(view)
end

function Shared.menu(plugin)
    return {
        text = _("Shared highlights"),
        enabled_func = function() return documentFor(plugin) ~= nil end,
        sub_item_table = {
            {
                text = _("Show co-readers’ highlights"),
                checked_func = function() return plugin.cwa_shared_overlay ~= nil end,
                callback = function()
                    if plugin.cwa_shared_visible then
                        plugin.cwa_shared_visible = nil
                        hide(plugin)
                    elseif plugin.cwa_shared_busy then
                        notify(_("Shared highlights are already syncing."))
                    elseif NetworkMgr:isConnected() and configuration(plugin) then
                        plugin.cwa_shared_visible = true
                        Shared.refresh(plugin, true)
                    else
                        notify(_("Log in to CWA and connect to Wi-Fi to sync shared highlights."))
                    end
                end,
            },
            {
                text = _("Browse shared passages"),
                enabled_func = function()
                    return plugin.cwa_shared_overlay and #plugin.cwa_shared_overlay.entries > 0
                end,
                callback = function() showPassages(plugin) end,
            },
            {
                text = _("Share my highlights for this book"),
                callback = function()
                    UIManager:show(ConfirmBox:new{
                        text = _("Co-readers of this book can see your highlighted passages. Your notes stay private."),
                        ok_text = _("Share highlights"),
                        ok_callback = function() publish(plugin, "publish") end,
                    })
                end,
            },
            {
                text = _("Stop sharing my highlights for this book"),
                callback = function() publish(plugin, "revoke") end,
            },
        },
    }
end

return Shared

local Button = require("ui/widget/button")
local Device = require("device")
local Event = require("ui/event")
local Notification = require("ui/widget/notification")
local Trapper = require("ui/trapper")
local UIManager = require("ui/uimanager")
local util = require("util")
local _ = require("gettext")

local Visit = {}
local module_name = "cwa_annotation_return"
local rolling_keys = { "last_xpointer", "last_epubcfi", "percent_finished" }
local paging_keys = { "last_page", "page_positions", "percent_finished" }

local function showButton(plugin, visit)
    local ui, screen = plugin.ui, Device.screen
    local button = Button:new{ text = _("Back to reading"), text_font_size = 18,
        max_width = math.floor(math.min(screen:getWidth(), screen:getHeight()) * 0.8),
        padding_h = screen:scaleBySize(12), padding_v = screen:scaleBySize(6) }
    local overlay = {}
    function overlay:paintTo(bb, x, y)
        local margin = screen:scaleBySize(6)
        button:paintTo(bb, x + math.floor((screen:getWidth() - button:getSize().w) / 2), y + margin)
        self.painted = true
    end
    -- Honor the actual painted rectangle after rotation, including translated label widths.
    local zone = { id = module_name, ges = "tap", overrides = {},
        screen_zone = { ratio_x = 0, ratio_y = 0, ratio_w = 1, ratio_h = 1 },
        handler = function(ges)
            if plugin.notebook_return == visit and overlay.painted and not ges.pos:notIntersectWith(button.dimen) then
                Visit.resume(plugin)
                return true
            end
        end }
    for _, registered in ipairs(ui._ordered_touch_zones) do
        if registered.def.ges == "tap" then table.insert(zone.overrides, registered.def.id) end
    end
    ui.view:registerViewModule(module_name, overlay)
    ui:registerTouchZones({ zone })
    visit.hide = function()
        ui:unRegisterTouchZones({ zone })
        ui.view.view_modules[module_name] = nil
        button:free()
    end
    UIManager:setDirty(ui.dialog, "ui")
end

-- Called after the reader has loaded its saved position and before the first jump.
function Visit.begin(plugin, origin_file)
    if plugin.notebook_return then return true end
    local ui = plugin.ui
    local location = ui.link:getCurrentLocation()
    if not location or not (location.xpointer or (location[1] and location[1].page)) then
        Notification:notify(_("Could not save your reading position."), Notification.SOURCE_ALWAYS_SHOW)
        return false
    end
    ui:saveSettings()
    local keys = ui.paging and paging_keys or rolling_keys
    local saved = {}
    for _, key in ipairs(keys) do
        local value = ui.doc_settings:readSetting(key)
        saved[key] = type(value) == "table" and util.tableDeepCopy(value) or value
    end
    if location.xpointer and ui.document.getEPubCFIFromXPointer then
        saved.last_epubcfi = ui.document:getEPubCFIFromXPointer(location.xpointer)
    end
    local visit = { location = location, keys = keys, saved = saved, origin_file = origin_file }
    plugin.notebook_return = visit
    showButton(plugin, visit)
    return true
end

-- Readers write progress before plugins handle SaveSettings. Keep annotation edits and all other settings.
function Visit.preserve(plugin)
    local visit = plugin.notebook_return
    if visit then
        for _, key in ipairs(visit.keys) do plugin.ui.doc_settings:saveSetting(key, visit.saved[key]) end
    end
end

function Visit.close(plugin)
    local visit = plugin.notebook_return
    if visit then
        visit.hide()
        plugin.notebook_return = nil
    end
end

function Visit.resume(plugin)
    local ui, visit = plugin.ui, plugin.notebook_return
    if not visit or plugin.closed or not ui.document then return end
    if visit.origin_file and visit.origin_file ~= ui.document.file and util.pathExists(visit.origin_file) then
        -- Keep protecting this edition through its final SaveSettings and CloseDocument events.
        ui:switchDocument(visit.origin_file)
        return
    end
    if ui.paging then ui.paging.page_positions = visit.saved.page_positions or {} end
    ui:handleEvent(Event:new("RestoreBookLocation", visit.location))
    Visit.close(plugin)
    UIManager:setDirty(ui.dialog, "ui")
end

function Visit.jump(plugin, item, origin_file)
    if not Visit.begin(plugin, origin_file) then return end
    plugin.ui.link:addCurrentLocationToStack()
    plugin.ui.bookmark:gotoBookmark(item.page, item.pos0)
end

-- Run after the target reader has restored its own saved position. A chain of
-- visits keeps the book where the reader first left their place.
function Visit.openFile(plugin, path, opened)
    local document = plugin.ui.document
    local origin = plugin.notebook_return and plugin.notebook_return.origin_file or (document and document.file)
    if origin == path then origin = nil end
    local function ready(reader)
        if reader.cwasync then opened(reader.cwasync, origin) end
    end
    if document and document.file == path then return ready(plugin.ui) end
    if document then return plugin.ui:switchDocument(path, nil, ready) end
    require("apps/reader/readerui"):showReader(path, nil, nil, nil, ready)
end

local function uniqueAnchor(doc, text)
    local hits = doc:findAllText(text, false, 0, 2, false, 0)
    if hits and #hits == 1 then return hits[1].start end
end

local function passageAnchor(doc, text, citation)
    if not citation then return uniqueAnchor(doc, text) end
    -- CWA flattens EPUB markup and can return several paragraphs in one source.
    -- CREngine searches within a text block. Try short verbatim phrases near the start.
    local words = {}
    for word in text:gmatch("%S+") do
        words[#words+1] = word
        if #words == 60 then break end
    end
    for first = 1, #words, 12 do
        local phrase = table.concat(words, " ", first, math.min(first + 11, #words))
        if #phrase >= 12 or (#words <= 12 and #phrase > 0) then
            local anchor = uniqueAnchor(doc, phrase)
            if anchor then return anchor end
        end
    end
end

function Visit.openExcerpt(plugin, path, text, citation)
    Visit.openFile(plugin, path, function(target, origin)
        local ui, doc = target.ui, target.ui.document
        UIManager:nextTick(function()
            if target.closed or ui.document ~= doc then return end
            Trapper:wrap(function()
                local completed, anchor = Trapper:dismissableRunInSubprocess(function()
                    return passageAnchor(doc, text, citation)
                end, citation and _("Finding the cited passage…") or _("Finding this highlight…"), true)
                if target.closed or ui.document ~= doc then return end
                if completed and type(anchor) == "string" and #anchor <= 4096 and anchor:sub(1, 1) == "/"
                        and not anchor:find("[%c]") and doc.isXPointerInDocument and doc:isXPointerInDocument(anchor) then
                    return Visit.jump(target, {page=anchor, pos0=anchor}, origin)
                end
                if completed then Notification:notify(citation and _("Could not locate the cited passage unambiguously in this EPUB.")
                    or _("Could not locate this highlight unambiguously in this edition."), Notification.SOURCE_ALWAYS_SHOW) end
                if origin and origin ~= path and util.pathExists(origin) then ui:switchDocument(origin) end
            end)
        end)
    end)
end

-- Both native annotation browsers pass a selection marker for highlights. Ordinary page
-- bookmarks and next/previous-bookmark gestures use the same method without a marker.
function Visit.attachBookmarkList(plugin)
    local bookmark = plugin.ui.bookmark
    if not bookmark or plugin.original_goto_bookmark then return end
    local original = bookmark.gotoBookmark
    local function gotoBookmark(self, page, marker)
        if page and marker and not Visit.begin(plugin) then return end
        return original(self, page, marker)
    end
    bookmark.gotoBookmark = gotoBookmark
    plugin.original_goto_bookmark = function()
        if bookmark.gotoBookmark == gotoBookmark then bookmark.gotoBookmark = original end
    end
end

return Visit

local Blitbuffer = require("ffi/blitbuffer")
local Font = require("ui/font")
local RenderImage = require("ui/renderimage")
local Screen = require("device").screen
local TextWidget = require("ui/widget/textwidget")
local UIManager = require("ui/uimanager")
local ffiutil = require("ffi/util")
local lfs = require("libs/libkoreader-lfs")
local _ = require("gettext")

local Views = {}

local function wrap(object, method, call, restorers)
    local own = rawget(object, method)
    local class = getmetatable(object)
    local original = object[method]
    local function wrapped(self, ...)
        return call(own or (class and class[method]) or original, self, ...)
    end
    object[method] = wrapped
    restorers[#restorers + 1] = function()
        if object[method] == wrapped then object[method] = own end
    end
end

local function restore(restorers)
    for i = #restorers, 1, -1 do restorers[i]() end
end

local function decorate(item)
    local row = item.entry
    if not row or not row.cwa_remote or item.cwa_badge then return end
    item.cwa_badge = TextWidget:new{
        text = row.mandatory, face = Font:getFace("smallinfofont", 11),
        max_width = math.max(1, math.floor(item.width * 0.7)), bold = true,
        fgcolor = Blitbuffer.COLOR_BLACK,
    }
    local paint, free = item.paintTo, item.free
    item.paintTo = function(self, bb, x, y)
        paint(self, bb, x, y)
        local frame = self._cover_frame or (self[1] and self[1][1] and self[1][1][1])
        local cover = frame and frame.dimen
        local label = self.cwa_badge
        if not (cover and cover.x and cover.y and cover.w and cover.h and label) then return end
        -- The remote badge sits inside the cover, above the native bottom markers.
        if not row.finished then bb:lightenRect(cover.x, cover.y, cover.w, cover.h, 0.16) end
        local size = label:getSize()
        local pad = Screen:scaleBySize(3)
        if size.w + 2 * pad > cover.w or size.h * 3 > cover.h then return end
        local left = cover.x + math.floor((cover.w - size.w) / 2)
        local top = cover.y + math.floor(cover.h * 0.68)
        bb:paintRect(left - pad, top - pad, size.w + 2 * pad, size.h + 2 * pad, Blitbuffer.COLOR_WHITE)
        label:paintTo(bb, left, top)
    end
    item.free = function(self, ...)
        if self.cwa_badge then self.cwa_badge:free(); self.cwa_badge = nil end
        return free(self, ...)
    end
end

local function remoteInfo(row, with_cover, covers)
    local props = row.doc_props
    local info = { title = props.title, authors = props.authors, series = props.series,
        series_index = props.series_index, cover_fetched = true }
    local bytes = with_cover and covers[row.cover_key]
    if bytes then
        local ok, image = pcall(RenderImage.renderImageData, RenderImage, bytes, #bytes, false)
        if ok and image then
            info.has_cover, info.cover_bb, info.cwa_thumbnail = true, image, true
            info.cover_w, info.cover_h = image:getWidth(), image:getHeight()
        else
            covers[row.cover_key] = false
        end
    end
    return info
end

local function nativeRemote(row, collate, fm)
    row.is_file = true
    local authors = type(row.book.authors) == "table" and table.concat(row.book.authors, "\n") or row.author
    row.doc_props = { title = row.title, display_title = row.title, authors = authors,
        series = row.series ~= "" and row.series or nil, series_index = row.book.series_index }
    row.opened, row.percent_finished = row.finished or false, row.finished and 1 or 0
    local year, month, day, hour, min, sec = row.modified:match("^(%d%d%d%d)%-(%d%d)%-(%d%d)T(%d%d):(%d%d):(%d%d)")
    local modified = year and os.time{ year = year, month = month, day = day, hour = hour, min = min, sec = sec }
    row.attr = { mode = "file", size = row.size or 0, access = 0, modification = modified or 0 }
    row.text = row.title .. "." .. row.suffix
    if collate.item_func then collate.item_func(row, fm) end
    return row
end

function Views.install(plugin, callbacks, covers)
    local fm = plugin.ui
    local quick = package.loaded["features/sui_quickactions"]
    if not (fm.file_chooser and quick) then return end
    local ok_browse, browse = pcall(require, "features/library/sui_library_browse")
    local ok_scan, scan = pcall(require, "engines/sui_library_scan")
    if not (ok_browse and ok_scan) then return end
    local refs, chooser_refs = {}, {}
    local bridge = { fm = fm }
    local remote, local_books = {}, {}
    local function kind(path)
        if not callbacks.enabled() then return end
        local home = scan.resolveHomeDir()
        if home and (path == home or path == (ffiutil.realpath(home) or home)) then return "home" end
        if home and browse.flatHomePath and path == browse.flatHomePath() then return "flat" end
    end
    function bridge:active()
        local fc = fm.file_chooser
        return fc and kind(fc.path) and not fm.selected_files
    end
    function bridge:goHome()
        if not self:active() or (fm.file_chooser.item_table or {})._sg_is_series_view then
            quick.execute("home", { fm = fm, plugin = fm._simpleui_plugin })
        end
    end
    function bridge:refresh(first_page)
        if self:active() then
            local fc = fm.file_chooser
            if first_page and fc.path_items then fc.path_items[fc.path] = 1 end
            fc:refreshPath()
        end
    end

    local manager = package.loaded.bookinfomanager
    local BookList = require("ui/widget/booklist")
    if manager then
        wrap(manager, "getBookInfo", function(original, self, path, with_cover, ...)
            local row = remote[path]
            if row then return remoteInfo(row, with_cover, covers) end
            return original(self, path, with_cover, ...)
        end, refs)
        wrap(manager, "isCachedCoverInvalid", function(original, info, specs)
            return not info.cwa_thumbnail and original(info, specs)
        end, refs)
    end
    wrap(BookList, "getBookInfo", function(original, path)
        local row = remote[path]
        if row then
            return { been_opened = row.finished or false, status = row.finished and "complete" or nil,
                percent_finished = row.finished and 1 or nil }
        end
        return original(path)
    end, refs)
    if fm.bookinfo and fm.bookinfo.getDocProps then
        wrap(fm.bookinfo, "getDocProps", function(original, self, path, ...)
            local row = remote[path]
            if row then return row.doc_props end
            return original(self, path, ...)
        end, refs)
    end

    local function attach()
        restore(chooser_refs)
        chooser_refs = {}
        local fc = fm.file_chooser
        if not fc then return end
        wrap(fc, "genItemTableFromPath", function(original, self, path)
            local mode = kind(path)
            if not mode or self.path ~= path or fm.selected_files then return original(self, path) end
            local base, readable = original(self, path)
            local rows, filtered = callbacks.rows(self)
            local files, dirs, local_items = {}, {}, {}
            for _, item in ipairs(base) do
                if item.is_file then
                    local_items[item.path] = item
                elseif not item.is_go_up and not filtered then
                    dirs[#dirs + 1] = item
                end
            end
            local collate = self:getCollate()
            local finished = package.loaded["features/library/sui_finished_books"]
            remote, local_books = {}, {}
            for _, row in ipairs(rows) do
                if row.remote then
                    if not (row.finished and finished and finished.isHidden()) then
                        row.cwa_remote = true
                        remote[row.path] = row
                        files[#files + 1] = nativeRemote(row, collate, fm)
                    end
                elseif local_items[row.path] then
                    local item = local_items[row.path]
                    if row.book then local_books[row.path] = row end
                    files[#files + 1] = item
                    local_items[row.path] = nil
                elseif row.book or mode == "flat" or filtered then
                    local attrs = lfs.attributes(row.path)
                    local filename = row.path:match("[^/]+$")
                    if attrs and filename and self:show_file(filename, row.path) then
                        local item = self:getListItem(nil, filename, row.path, attrs, collate)
                        if row.book then local_books[row.path] = row end
                        if row.book and row.series ~= "" and not item.doc_props then
                            item.doc_props = { series = row.series, series_index = row.book.series_index }
                        end
                        files[#files + 1] = item
                    end
                end
            end
            -- Immediately preserve the normal local listing while the catalog is loading.
            if not filtered then
                for _, item in pairs(local_items) do
                    if not callbacks.knownLocal(item.path) then files[#files + 1] = item end
                end
            end
            if #files == 0 and #dirs == 0 then
                return { { text = callbacks.empty(), path = path, mandatory = "",
                    is_go_up = true, cwa_empty = true } }, true
            end
            return self:genItemTable(dirs, files, path), readable or #rows > 0
        end, chooser_refs)
        wrap(fc, "onMenuSelect", function(original, self, item, ...)
            if item.cwa_empty then return true end
            if item.cwa_remote then if not fm.selected_files then item.callback() end; return true end
            return original(self, item, ...)
        end, chooser_refs)
        wrap(fc, "onMenuHold", function(original, self, item, ...)
            if item.cwa_empty then callbacks.filters(); return true end
            if item.cwa_remote then if not fm.selected_files then item.hold() end; return true end
            if item.is_series_group then
                for _, member in ipairs(item.series_items or {}) do
                    if member.cwa_remote then return self:onMenuSelect(item) end
                end
            end
            return original(self, item, ...)
        end, chooser_refs)
        wrap(fc, "updateItems", function(original, self, ...)
            local result = original(self, ...)
            if bridge:active() then
                if self.display_mode_type == "mosaic" then
                    for _, line in ipairs(self.layout or {}) do
                        for _, item in ipairs(line) do decorate(item) end
                    end
                end
                if self._do_cover_images then UIManager:nextTick(function() callbacks.covers(self) end) end
            end
            return result
        end, chooser_refs)
    end
    wrap(fm, "setupLayout", function(original, self, ...)
        local result = original(self, ...)
        attach()
        UIManager:nextTick(function() if not plugin.closed then bridge:refresh() end end)
        return result
    end, refs)
    wrap(fm, "getPlusDialogButtons", function(original, self, ...)
        local title, rows = original(self, ...)
        if bridge:active() then
            table.insert(rows, 1, {{ text = _("CWA filters"), callback = function()
                UIManager:close(self.plus_dialog)
                callbacks.filters()
            end }})
        end
        return title, rows
    end, refs)
    if fm.onToggleSelectMode then
        wrap(fm, "onToggleSelectMode", function(original, self, do_refresh, ...)
            local was_selected = self.selected_files
            local result = original(self, do_refresh, ...)
            if kind(self.file_chooser.path) and (not was_selected or not do_refresh) then
                self.file_chooser:refreshPath()
            end
            return result
        end, refs)
    end
    if fm.addFileDialogButtons then
        fm:addFileDialogButtons("cwasync_catalog_book", function(path, is_file, _book_props, close)
            local row = is_file and bridge:active() and local_books[path]
            if row then
                return {{ text = _("CWA book details"), callback = function()
                    if close then close() else UIManager:close(fm.file_chooser.file_dialog) end
                    row.hold()
                end }}
            end
        end)
        refs[#refs + 1] = function() fm:removeFileDialogButtons("cwasync_catalog_book") end
    end
    attach()
    function bridge:close()
        restore(chooser_refs)
        restore(refs)
    end
    UIManager:nextTick(function() if not plugin.closed then bridge:refresh() end end)
    return bridge
end

return Views

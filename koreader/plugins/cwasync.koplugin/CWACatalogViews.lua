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

local function visibleBook(fm, chooser, path, finished)
    local setting = package.loaded["features/library/sui_finished_books"]
    if finished and setting and setting.isHidden() then return false end
    if not path then return not fm.selected_files end
    local attrs = lfs.attributes(path)
    local filename = path:match("[^/]+$")
    if attrs and filename and chooser:show_file(filename, path) then return true, attrs, filename end
    return false
end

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
    row.opened, row.percent_finished = row.reading.been_opened, row.reading.percent_finished
    local year, month, day, hour, min, sec = row.modified:match("^(%d%d%d%d)%-(%d%d)%-(%d%d)T(%d%d):(%d%d):(%d%d)")
    local modified = year and os.time{ year = year, month = month, day = day, hour = hour, min = min, sec = sec }
    row.attr = { mode = "file", size = row.size or 0, access = 0, modification = modified or 0 }
    row.text = row.title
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
    local filter_icon, filter_button
    local function isHome(path, home)
        return home and (path == home or path == (ffiutil.realpath(home) or home))
    end
    local function isCatalog(path)
        if not callbacks.enabled() then return false end
        local home = scan.resolveHomeDir()
        return home and (isHome(path, home) or (browse.flatHomePath and path == browse.flatHomePath()))
    end
    local function flatHomeFor(path)
        if callbacks.enabled() and browse.isEnabled and browse.isEnabled() and browse.flatHomePath
                and isHome(path, scan.resolveHomeDir()) then return browse.flatHomePath() end
    end
    local function inSeries(fc)
        return fc.item_table and fc.item_table._sg_is_series_view
    end
    local function updateFilterIcon(button)
        local image = button and button.image
        if filter_icon and (filter_icon.image ~= image or filter_icon.image.paintTo ~= filter_icon.paint) then
            if filter_icon.image.paintTo == filter_icon.paint then filter_icon.image.paintTo = filter_icon.original end
            filter_icon.glyph:free()
            filter_icon = nil
        end
        if filter_icon or not image then return end
        local style = package.loaded["features/sui_style"]
        if not (style and style.icon and style.glyphFace and button.width and button.height) then return end
        local symbol = style.icon("filter")
        if symbol == "" then return end
        local width, height = button.width, button.height
        local glyph = TextWidget:new{
            text = symbol, face = style.glyphFace(math.floor(math.min(width, height) * (button.sui_icon_scale or 1))),
            fgcolor = button.icon_color or Blitbuffer.COLOR_BLACK, padding = 0,
        }
        local size = glyph:getSize()
        local paint = function(self, bb, x, y)
            if not self.hide then
                glyph:paintTo(bb, x + math.floor((width - size.w) / 2), y + math.floor((height - size.h) / 2))
            end
        end
        filter_icon = { image = image, original = image.paintTo, paint = paint, glyph = glyph }
        image.paintTo = paint
    end
    local function filterSlot(tb, button)
        local strip = fm._titlebar_tab_strip
        if strip and strip.overlap_offset and strip.width then
            -- The tabs end just before the slot SimpleUI reserves for the menu.
            return strip.overlap_offset[1] + strip.width
        end
        local screen_w = Screen:getWidth()
        local offset = button.overlap_offset
        if not offset or offset[1] < screen_w then return end
        -- The classic layout can hide the menu in Settings. Place the funnel
        -- beside any visible controls on the right in that layout.
        local width, gap = button:getSize().w, Screen:scaleBySize(18)
        local x = screen_w - width - (tb.button_padding or gap)
        for _, child in ipairs(tb) do
            local pos = child.overlap_offset and child.overlap_offset[1]
            if child.callback and pos and pos >= screen_w / 2 and pos < screen_w then
                x = math.min(x, pos - width - gap)
            end
        end
        return x
    end
    local function updateFilterControl(active)
        local tb = fm.title_bar
        local button = active and tb and tb.right_button
        updateFilterIcon(button)
        if filter_button and filter_button.button ~= button then
            local old = filter_button
            if old.button.callback == callbacks.filters then old.button.callback = old.callback end
            if old.offset and old.button.overlap_offset == old.offset then
                old.button.overlap_offset = old.previous_offset
            end
            if tb and tb.right_button == old.button then UIManager:setDirty(tb.show_parent or fm, "ui", tb.dimen) end
            filter_button = nil
        end
        if not button then return end
        if not filter_button then filter_button = { button = button } end
        local x = filterSlot(tb, button)
        local changed = button.callback ~= callbacks.filters
        if changed then
            filter_button.callback = button.callback
            button.callback = callbacks.filters
        end
        if x and (not button.overlap_offset or button.overlap_offset[1] ~= x) then
            filter_button.previous_offset = button.overlap_offset
            filter_button.offset = { x, 0 }
            button.overlap_offset = filter_button.offset
            changed = true
        end
        if changed then
            local fc = fm.file_chooser
            if fc._sui_tb_focus then fc:mergeTitleBarIntoLayout() end
            UIManager:setDirty(tb.show_parent or fm, "ui", tb.dimen)
        end
    end
    local function updateScope(fc)
        local in_catalog = fc and isCatalog(fc.path) and not inSeries(fc)
        updateFilterControl(in_catalog and not fm.selected_files)
        if not in_catalog then return end
        if callbacks.on_title_update and not fm.selected_files then callbacks.on_title_update() end
        local patches = package.loaded["infra/sui_patches"]
        if patches and patches.setFMPathBase then patches.setFMPathBase(callbacks.scope(), fm) end
    end
    function bridge:active()
        local fc = fm.file_chooser
        return fc and isCatalog(fc.path) and not fm.selected_files
    end
    function bridge:showsBook(path, finished)
        return visibleBook(fm, fm.file_chooser, path, finished)
    end
    function bridge:goHome()
        if not self:active() or inSeries(fm.file_chooser) then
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
    local function refreshLayout()
        if not bridge:active() then return end
        local fc = fm.file_chooser
        if flatHomeFor(fc.path) then fc:changeToPath(fc.path) else bridge:refresh() end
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
        if row then return row.reading end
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
        if fc.getBookInfo then
            wrap(fc, "getBookInfo", function(original, path)
                local row = isCatalog(fc.path) and (local_books[path] or remote[path])
                return row and row.reading or original(path)
            end, chooser_refs)
        end
        wrap(fc, "changeToPath", function(original, self, path, focused)
            -- SimpleUI keeps its native layout for the flat home, including its tabs and Back behavior.
            path = flatHomeFor(path) or path
            if isCatalog(path) and browse.flatHomePath and path == browse.flatHomePath() then
                self._browse_by_meta_entry_path = path
            end
            return original(self, path, focused)
        end, chooser_refs)
        wrap(fc, "onFolderUp", function(original, self, ...)
            if isCatalog(self.path) and not inSeries(self) then return true end
            return original(self, ...)
        end, chooser_refs)
        if fc.onBack then
            wrap(fc, "onBack", function(original, self, ...)
                if isCatalog(self.path) and not inSeries(self)
                        and G_reader_settings:readSetting("back_in_filemanager") == "parent_folder" then return true end
                return original(self, ...)
            end, chooser_refs)
        end
        wrap(fc, "genItemTableFromPath", function(original, self, path)
            if self.path ~= path or not isCatalog(path) then return original(self, path) end
            local rows = callbacks.rows(self)
            local files, titles = {}, {}
            local collate = self:getCollate()
            remote, local_books = {}, {}
            for _, row in ipairs(rows) do
                local local_path = not row.remote and row.path or nil
                local visible, attrs, filename = visibleBook(fm, self, local_path, row.finished)
                if visible then
                    if row.remote then
                        row.cwa_remote = true
                        remote[row.path] = row
                        files[#files + 1] = nativeRemote(row, collate, fm)
                    else
                        local item = self:getListItem(nil, filename, row.path, attrs, collate)
                        if row.book then
                            local_books[row.path] = row
                            item.opened, item.percent_finished = row.reading.been_opened, row.reading.percent_finished
                            if row.series ~= "" and not item.doc_props then
                                item.doc_props = { series = row.series, series_index = row.book.series_index }
                            end
                        end
                        files[#files + 1] = item
                        if not self.display_mode_type then titles[row.path] = row.title end
                    end
                end
            end
            local items = self:genItemTable({}, files, path)
            for i = #items, 1, -1 do
                local item = items[i]
                if item.is_go_up then
                    table.remove(items, i)
                elseif titles[item.path] and titles[item.path] ~= "" then
                    item.text = titles[item.path]
                end
            end
            if #items == 0 and not fm.selected_files then
                items[1] = { text = callbacks.empty(), path = path, mandatory = "", cwa_empty = true }
            end
            return items, true
        end, chooser_refs)
        wrap(fc, "onMenuSelect", function(original, self, item, ...)
            if item.cwa_empty then return true end
            if item.cwa_remote then if not fm.selected_files then item.callback() end; return true end
            return original(self, item, ...)
        end, chooser_refs)
        wrap(fc, "onMenuHold", function(original, self, item, ...)
            if item.cwa_empty then return true end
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
            updateScope(self)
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
        UIManager:nextTick(refreshLayout)
        return result
    end, refs)
    if fm.updateTitleBarPath then
        wrap(fm, "updateTitleBarPath", function(original, self, ...)
            local result = original(self, ...)
            updateScope(self.file_chooser)
            return result
        end, refs)
    end
    local titlebar = package.loaded["screens/sui_titlebar"]
    if titlebar and titlebar.apply and titlebar.restore then
        wrap(titlebar, "restore", function(original, host, ...)
            if host == fm then updateFilterControl(false) end
            return original(host, ...)
        end, refs)
        wrap(titlebar, "apply", function(original, host, ...)
            local result = original(host, ...)
            if host == fm then
                updateFilterControl(bridge:active() and not inSeries(fm.file_chooser))
            end
            return result
        end, refs)
    end
    if fm.onToggleSelectMode then
        wrap(fm, "onToggleSelectMode", function(original, self, do_refresh, ...)
            local was_selected = self.selected_files
            local result = original(self, do_refresh, ...)
            if isCatalog(self.file_chooser.path) and (not was_selected or not do_refresh) then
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
        updateFilterControl(false)
        restore(chooser_refs)
        restore(refs)
    end
    UIManager:nextTick(refreshLayout)
    return bridge
end

return Views

local Blitbuffer = require("ffi/blitbuffer")
local Font = require("ui/font")
local Geom = require("ui/geometry")
local GestureRange = require("ui/gesturerange")
local RenderImage = require("ui/renderimage")
local Device = require("device")
local Screen = Device.screen
local InputContainer = require("ui/widget/container/inputcontainer")
local TextWidget = require("ui/widget/textwidget")
local UIManager = require("ui/uimanager")
local ffiutil = require("ffi/util")
local lfs = require("libs/libkoreader-lfs")
local _ = require("gettext")
local T = ffiutil.template

local Views = {}

local FilterButton = InputContainer:extend{}

function FilterButton:init()
    self.ges_events = {
        TapFilter = { GestureRange:new{ ges = "tap", range = function() return self.dimen end } },
    }
end

function FilterButton:paintTo(bb, x, y)
    self.dimen.x, self.dimen.y = x, y
    local size, ink = self.icon_size, self.ink
    local stroke = math.max(1, math.floor(size / 10))
    local bowl = math.floor(size * 0.6)
    local inset = math.floor(size * 0.34)
    local left = x + math.floor((self.dimen.w - size) / 2)
    local top = y + math.floor((self.dimen.h - size) / 2)
    bb:paintRect(left, top, size, stroke, ink)
    for row = stroke, bowl - 1 do
        local edge = math.floor(row * inset / bowl)
        bb:paintRect(left + edge, top + row, stroke, 1, ink)
        bb:paintRect(left + size - edge - stroke, top + row, stroke, 1, ink)
    end
    bb:paintRect(left + inset, top + bowl, stroke, size - bowl, ink)
    bb:paintRect(left + size - inset - stroke, top + bowl, stroke, size - bowl, ink)
    bb:paintRect(left + inset, top + size - stroke, size - 2 * inset, stroke, ink)
    self.overlap_offset[1] = self.slot_x
end

function FilterButton:onTapFilter()
    self.callback()
    return true
end
FilterButton.onTapSelect = FilterButton.onTapFilter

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
    if not row or not (row.cwa_remote or row.cwa_shared_by) or item.cwa_badge or item.cwa_sender then return end
    local function label(text, ink)
        return TextWidget:new{ text = text, face = Font:getFace("smallinfofont", 11),
            truncate_with_ellipsis = true, bold = true, fgcolor = ink }
    end
    if row.cwa_remote then item.cwa_badge = label(row.mandatory, Blitbuffer.COLOR_BLACK) end
    if row.cwa_shared_by then item.cwa_sender = label(row.cwa_shared_by, Blitbuffer.COLOR_WHITE) end
    local paint, free = item.paintTo, item.free
    item.paintTo = function(self, bb, x, y)
        paint(self, bb, x, y)
        local frame = self._cover_frame or (self[1] and self[1][1] and self[1][1][1])
        local cover = frame and frame.dimen
        if not (cover and cover.x and cover.y and cover.w and cover.h) then return end
        local pad = Screen:scaleBySize(3)
        local max_width = cover.w - 4 * pad
        if max_width < 1 then return end
        local function badge(widget, corner, background)
            if widget.max_width ~= max_width then widget:setMaxWidth(max_width) end
            local size = widget:getSize()
            if size.h * 3 > cover.h then return end
            local left = corner and (cover.x + cover.w - size.w - 2 * pad)
                or (cover.x + math.floor((cover.w - size.w) / 2))
            local top = cover.y + (corner and 2 * pad or math.floor(cover.h * 0.68))
            bb:paintRect(left - pad, top - pad, size.w + 2 * pad, size.h + 2 * pad, background)
            widget:paintTo(bb, left, top)
        end
        if self.cwa_badge then
            if not row.finished then bb:lightenRect(cover.x, cover.y, cover.w, cover.h, 0.16) end
            badge(self.cwa_badge, false, Blitbuffer.COLOR_WHITE)
        end
        if self.cwa_sender then badge(self.cwa_sender, true, Blitbuffer.COLOR_BLACK) end
    end
    item.free = function(self, ...)
        if self.cwa_badge then self.cwa_badge:free(); self.cwa_badge = nil end
        if self.cwa_sender then self.cwa_sender:free(); self.cwa_sender = nil end
        return free(self, ...)
    end
end

local function listShareLabel(item, chooser)
    if not item.cwa_shared_by or chooser.display_mode_type == "mosaic" then return end
    local label = TextWidget:new{
        text = T(_("Shared by %1"), item.cwa_shared_by), face = Font:getFace("smallinfofont", 14),
        max_width = math.floor(Screen:getWidth() / 3), truncate_with_ellipsis = true,
    }
    local fitted, ellipsis = label:getFittedText()
    label:free()
    local byline = ellipsis and (fitted .. "…") or fitted
    item.cwa_share_byline = byline
    item.mandatory = item.mandatory and item.mandatory ~= ""
        and T(_("%1 · %2"), byline, item.mandatory) or byline
    item.file_mandatory = item.mandatory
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
    if not quick and package.loaded["infra/sui_core"] then
        local ok, module = pcall(require, "features/sui_quickactions")
        if ok then quick = module end
    end
    if not (fm.file_chooser and quick) then return end
    local ok_browse, browse = pcall(require, "features/library/sui_library_browse")
    local ok_scan, scan = pcall(require, "engines/sui_library_scan")
    if not (ok_browse and ok_scan) then return end
    local refs, chooser_refs = {}, {}
    local bridge = { fm = fm }
    local remote, local_books = {}, {}
    local filter_button
    local function libraryHome()
        local home = scan.resolveHomeDir()
        if home and not lfs.attributes(home, "mode") then return Device.home_dir or home end
        return home
    end
    local function isHome(path, home)
        if not (path and home) then return false end
        path, home = path:gsub("/+$", ""), home:gsub("/+$", "")
        local real_home = ffiutil.realpath(home)
        return path == home or (real_home and path == real_home:gsub("/+$", ""))
    end
    local function isLibraryRoot(path)
        return isHome(path, libraryHome()) or (path and browse.flatHomePath and path == browse.flatHomePath())
    end
    local function isCatalog(path)
        return callbacks.enabled() and isLibraryRoot(path)
    end
    local function flatHomeFor(path)
        if callbacks.enabled() and browse.isEnabled and browse.isEnabled() and browse.flatHomePath
                and isHome(path, libraryHome()) then return browse.flatHomePath() end
    end
    local function inSeries(fc)
        return fc.item_table and fc.item_table._sg_is_series_view
    end
    local function filterSlot(tb, native, width)
        local strip = fm._titlebar_tab_strip
        if strip and strip.overlap_offset and strip.width then
            -- The tabs end just before the slot SimpleUI reserves for the menu.
            return strip.overlap_offset[1] + strip.width
        end
        local screen_w = Screen:getWidth()
        local offset = native.overlap_offset
        if offset and offset[1] < screen_w then return offset[1], offset[2] end
        if not offset and native.overlap_align == "right" then return screen_w - width end
        -- The classic layout can hide the menu in Settings. Place the funnel
        -- beside any visible controls on the right in that layout.
        local gap = Screen:scaleBySize(18)
        local x = screen_w - width - (tb.button_padding or gap)
        for _, child in ipairs(tb) do
            local pos = child.overlap_offset and child.overlap_offset[1]
            if child ~= filter_button and child.callback and pos and pos >= screen_w / 2 and pos < screen_w then
                x = math.min(x, pos - width - gap)
            end
        end
        return x
    end
    local function updateFilterControl(active)
        local tb = fm.title_bar
        local native = active and tb and tb.right_button
        if filter_button and (not native or filter_button.bar ~= tb or filter_button.native ~= native) then
            local old = filter_button
            for i, child in ipairs(old.bar) do
                if child == old then
                    old.bar[i] = old.native
                    old:free()
                    break
                end
            end
            if tb == old.bar then UIManager:setDirty(tb.show_parent or fm, "ui", tb.dimen) end
            filter_button = nil
        end
        if not native then return end
        if filter_button then
            local x, y = filterSlot(tb, native, filter_button.dimen.w)
            if x ~= filter_button.slot_x or (y or 0) ~= filter_button.overlap_offset[2] then
                filter_button.slot_x, filter_button.overlap_offset = x, { x, y or 0 }
                UIManager:setDirty(tb.show_parent or fm, "ui", tb.dimen)
            end
            return
        end
        local width = native.width + (native.padding_left or 0) + (native.padding_right or 0)
        local height = tb:getHeight()
        local x, y = filterSlot(tb, native, width)
        local backdrop = package.loaded["infra/sui_backdrop"]
        local wallpaper = package.loaded["features/sui_wallpaper"]
        local ink = backdrop and wallpaper and backdrop.contentColors(wallpaper.resolveBar("titlebar"))
        for i, child in ipairs(tb) do
            if child == native then
                filter_button = FilterButton:new{
                    bar = tb, native = native, slot_x = x, overlap_offset = { x, y or 0 },
                    dimen = Geom:new{ w = width, h = height },
                    callback = callbacks.filters,
                    icon_size = math.max(8, math.floor(math.min(native.width, height) * 0.68)),
                    ink = ink or native.icon_color or Blitbuffer.COLOR_BLACK,
                }
                tb[i] = filter_button
                local fc = fm.file_chooser
                if fc._sui_tb_focus then fc:mergeTitleBarIntoLayout() end
                UIManager:setDirty(tb.show_parent or fm, "ui", tb.dimen)
                break
            end
        end
    end
    local function showsFilters(fc)
        return fc and isLibraryRoot(fc.path) and not inSeries(fc) and not fm.selected_files
    end
    local function updateScope(fc)
        local in_catalog = fc and isCatalog(fc.path) and not inSeries(fc)
        updateFilterControl(showsFilters(fc))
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
    local book_rows = package.loaded["features/library/sui_book_rows"]
    if book_rows then
        wrap(book_rows, "build", function(original, item, dimen, options)
            local byline = item.menu == fm.file_chooser and item.entry and item.entry.cwa_share_byline
            if byline and options.settings.hide_file_info then
                -- Keep the sender visible when file size and format are hidden.
                options.settings.hide_file_info, options.fileinfo = false, byline
            end
            return original(item, dimen, options)
        end, refs)
    end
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
                        local item = nativeRemote(row, collate, fm)
                        listShareLabel(item, self)
                        files[#files + 1] = item
                    else
                        local item = self:getListItem(nil, filename, row.path, attrs, collate)
                        if row.book then
                            local_books[row.path] = row
                            item.cwa_shared_by = row.cwa_shared_by
                            listShareLabel(item, self)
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
                updateFilterControl(showsFilters(fm.file_chooser))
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

local Blitbuffer = require("ffi/blitbuffer")
local Font = require("ui/font")
local RenderImage = require("ui/renderimage")
local Screen = require("device").screen
local TextWidget = require("ui/widget/textwidget")
local UIManager = require("ui/uimanager")
local _ = require("gettext")

local Views = {}
local MODES = {
    { "mosaic_image", _("Mosaic with covers") },
    { "mosaic_text", _("Mosaic with text covers") },
    { "list_image_meta", _("List with covers") },
    { "list_only_meta", _("List with metadata") },
    { "list_image_filename", _("List with covers and filenames") },
    { "classic", _("Classic list") },
}

local function components()
    return package.loaded.bookinfomanager, package.loaded.covermenu
end

function Views.modes()
    if components() then return MODES end
    return { MODES[#MODES] }
end

function Views.selected(settings)
    local manager = components()
    local preferred = settings.catalog_view or (manager and manager:getSetting("filemanager_display_mode"))
    for _, mode in ipairs(Views.modes()) do
        if mode[1] == preferred then return preferred end
    end
    return manager and "mosaic_image" or "classic"
end

local function decorate(item, mosaic)
    local row = item.entry
    if not row or not row.remote then return end
    local paint = item.paintTo
    local label = mosaic and TextWidget:new{
        text = row.badge, face = Font:getFace("smallinfofont", 12),
        max_width = item.width - Screen:scaleBySize(14), bold = true,
        fgcolor = Blitbuffer.COLOR_BLACK,
    }
    item.paintTo = function(self, bb, x, y)
        paint(self, bb, x, y)
        if mosaic then
            local cover_frame = self._cover_frame or (self[1] and self[1][1] and self[1][1][1])
            local cover = cover_frame and cover_frame.dimen
            if cover then
                bb:lightenRect(cover.x, cover.y, cover.w, cover.h, 0.28)
                local size = label:getSize()
                local pad = Screen:scaleBySize(4)
                local left = cover.x + math.max(0, math.floor((cover.w - size.w) / 2))
                local top = cover.y + math.max(0, cover.h - size.h - 3 * pad)
                bb:paintRect(left - pad, top - pad, size.w + 2 * pad, size.h + 2 * pad,
                    Blitbuffer.COLOR_WHITE)
                label:paintTo(bb, left, top)
            end
        else
            bb:lightenRect(x, y + 1, self.width, self.height - 2, 0.16)
        end
    end
    if label then
        local free = item.free
        item.free = function(self, ...)
            if label then label:free(); label = nil end
            return free(self, ...)
        end
    end
end

function Views.apply(options, mode, covers)
    if mode == "classic" then return end
    local manager = components()
    local mosaic = mode:match("^mosaic_") ~= nil
    local CoverMenu = require("covermenu")
    local layout = require(mosaic and "mosaicmenu" or "listmenu")
    local BookList = require("ui/widget/booklist")
    local rows_by_path = {}
    for _, row in ipairs(options.item_table) do
        if row.remote then rows_by_path[row.path] = row end
    end
    options.display_mode_type = mosaic and "mosaic" or "list"
    options._do_cover_images = mode ~= "mosaic_text" and mode ~= "list_only_meta"
    options._do_filename_only = mode == "list_image_filename"
    options._do_hint_opened = true
    options._do_center_partial_rows = false
    options.nb_cols_portrait = math.max(2, tonumber((manager:getSetting("nb_cols_portrait"))) or 3)
    options.nb_rows_portrait = tonumber((manager:getSetting("nb_rows_portrait"))) or 3
    options.nb_cols_landscape = math.max(2, tonumber((manager:getSetting("nb_cols_landscape"))) or 4)
    options.nb_rows_landscape = tonumber((manager:getSetting("nb_rows_landscape"))) or 2
    options.files_per_page = manager:getSetting("files_per_page")
    options._recalculateDimen = layout._recalculateDimen
    options.updateItems = CoverMenu.updateItems
    options.onCloseWidget = CoverMenu.onCloseWidget
    options.getBookInfo = function(path)
        local row = rows_by_path[path]
        if row then
            return { status = row.finished and "complete" or nil, been_opened = row.finished }
        end
        return BookList.getBookInfo(path)
    end
    options._updateItemsBuildUI = function(view)
        -- CoverBrowser reads metadata during this synchronous layout pass.
        -- Supply remote metadata only for this menu and never index remote paths on disk.
        local original = manager.getBookInfo
        local own = rawget(manager, "getBookInfo")
        manager.getBookInfo = function(self, path, with_cover)
            local row = rows_by_path[path]
            if not row then return original(self, path, with_cover) end
            local info = { title = row.title, authors = row.author, cover_fetched = true }
            local bytes = with_cover and covers[row.cover_key]
            if bytes then
                local ok, image = pcall(RenderImage.renderImageData, RenderImage, bytes, #bytes, false)
                if ok and image then
                    info.has_cover, info.cover_bb = true, image
                    info.cwa_thumbnail = true
                    info.cover_w, info.cover_h = image:getWidth(), image:getHeight()
                else
                    covers[row.cover_key] = false
                end
            end
            return info
        end
        -- Small server thumbnails are final, while native jobs still extract missing local covers.
        local original_check = manager.isCachedCoverInvalid
        manager.isCachedCoverInvalid = function(info, specs)
            if info.cwa_thumbnail then return false end
            return original_check(info, specs)
        end
        local ok, selected = pcall(layout._updateItemsBuildUI, view)
        manager.getBookInfo = own
        manager.isCachedCoverInvalid = original_check
        if not ok then error(selected, 0) end
        for _, line in ipairs(view.layout) do
            for _, item in ipairs(line) do decorate(item, mosaic) end
        end
        if options._do_cover_images then UIManager:nextTick(function() view:loadCatalogCovers() end) end
        return selected
    end
end

return Views

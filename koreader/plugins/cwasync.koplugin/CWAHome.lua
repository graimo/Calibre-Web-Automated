local Catalog = require("CWACatalog")
local Library = require("CWALibrary")
local Notebook = require("CWANotebook")
local Blitbuffer = require("ffi/blitbuffer")
local Center = require("ui/widget/container/centercontainer")
local ConfirmBox = require("ui/widget/confirmbox")
local Device = require("device")
local Font = require("ui/font")
local Frame = require("ui/widget/container/framecontainer")
local Geom = require("ui/geometry")
local GestureRange = require("ui/gesturerange")
local Horizontal = require("ui/widget/horizontalgroup")
local Image = require("ui/widget/imagewidget")
local Input = require("ui/widget/container/inputcontainer")
local Left = require("ui/widget/container/leftcontainer")
local NetworkMgr = require("ui/network/manager")
local Notification = require("ui/widget/notification")
local RenderImage = require("ui/renderimage")
local Text = require("ui/widget/textwidget")
local TextBox = require("ui/widget/textboxwidget")
local UIManager = require("ui/uimanager")
local Vertical = require("ui/widget/verticalgroup")
local VerticalSpan = require("ui/widget/verticalspan")
local Widget = require("ui/widget/widget")
local _ = require("gettext")

local Home = {}
local ID = "cwa_library_home"
local ENABLED = "simpleui_hs_" .. ID .. "_enabled"
local screen = Device.screen
local s = function(px) return screen:scaleBySize(px) end
local Cover = Input:extend{}

function Cover:onTapCWA() self.action(); return true end

local function target(widget, size, action)
    local hit = Cover:new{ dimen = size, action = action, widget }
    hit.ges_events = {
        TapCWA = { GestureRange:new{ ges = "tap", range = function() return hit.dimen end } },
    }
    return hit
end

local function label(value, size, width, bold, face)
    return Text:new{
        text = value,
        face = Font:getFace(face or "smallinfofont", s(size)),
        bold = bold,
        max_width = width,
    }
end

local function button(value, width, action, bold)
    local size = Geom:new{ w = width, h = s(38) }
    return target(Center:new{ dimen = size, label(value, 15, width - s(12), bold) }, size, action)
end

local function gap(n)
    return VerticalSpan:new{ width = s(n) }
end

local function line(width)
    return Frame:new{ margin = 0, padding = 0, bordersize = 0, background = Blitbuffer.COLOR_DARK_GRAY,
        Widget:new{ dimen = Geom:new{ w = width, h = s(1) } } }
end

local function dimensions()
    local height = screen:getHeight()
    return math.min(s(117), math.floor(height * 0.16)), math.min(s(85), math.floor(height * 0.13))
end

local function simpleUI()
    local registry = package.loaded["modules/moduleregistry"]
    if registry and registry.register then return registry end
end

local function visible()
    local home = package.loaded["screens/sui_homescreen"]
    return home and home._instance and UIManager:getTopmostVisibleWidget() == home._instance
end

local function refreshOpen()
    local home = package.loaded["screens/sui_homescreen"]
    if home then home.refreshNow() end
end

local function repeatWhileVisible(widget, plugin, interval, action)
    local tick
    tick = function()
        if plugin.closed or widget.disposed then return end
        if visible() and widget.dimen.x and widget.dimen.y then action(widget.dimen) end
        UIManager:scheduleIn(interval, tick)
    end
    local free = widget.free
    function widget:free(...)
        self.disposed = true
        UIManager:unschedule(tick)
        free(self, ...)
    end
    UIManager:scheduleIn(interval, tick)
end

local function showStats()
    require("screens/sui_stats_windows").showReadingInsightsWindow()
end

function Home.openFiles()
    local home = package.loaded["screens/sui_homescreen"]
    if home and home._instance then home.close() end
end

function Home.register(plugin)
    if plugin.closed or plugin.ui.document then return end
    Catalog.installLibraryTab(plugin)
    local registry = simpleUI()
    if not registry or plugin.cwa_home_registry == registry then return end
    plugin.cwa_home_registry = registry
    local cache, fetching, refresh_attempted = {}, false, false
    local passages, passages_books
    local module = {
        id = ID, name = _("CWA library"), category = "books",
        enabled_key = ID .. "_enabled", default_on = false, owns_chrome = true,
    }

    function module.getHeight()
        local cover_h, quote_h = dimensions()
        return s(310) + cover_h + quote_h
    end

    function module.build(width, ctx)
        local cover_h, quote_h = dimensions()
        local gutter = s(16)
        local w = width - 2 * gutter
        local column = Vertical:new{ align = "left" }
        local books = Catalog.cachedBooks(plugin)
        local title_w = w - s(101)
        local heading = Horizontal:new{ align = "center",
            Left:new{ dimen = Geom:new{ w = title_w, h = s(50) },
                label(_("My library"), 33, title_w, false, "cfont") },
            button(_("Statistics"), s(101), showStats),
        }
        column[#column + 1] = heading
        column[#column + 1] = gap(8)
        local half = math.floor(w / 2)
        column[#column + 1] = Horizontal:new{
            button(_("Search library"), half, function() Catalog.searchLibrary(plugin) end, true),
            button(_("Z-Library"), w - half, function() Catalog.searchZLibrary(plugin) end),
        }
        column[#column + 1] = line(w)
        local function shortcut(name, title, size)
            return button(title, size, function() Catalog.homeSection(plugin, name) end)
        end
        column[#column + 1] = Horizontal:new{
            shortcut("reading", _("In progress"), half),
            shortcut("tbr", _("To Be Read"), w - half),
        }
        column[#column + 1] = Horizontal:new{
            shortcut("shared", _("Shared with me"), half),
            shortcut("shelves", _("My shelves"), w - half),
        }
        column[#column + 1] = gap(10)

        if #books > 0 then
            local section_w = w - s(92)
            column[#column + 1] = Horizontal:new{
                Left:new{ dimen = Geom:new{ w = section_w, h = s(38) },
                    label(_("Recently added"), 18, section_w, true) },
                button(_("View all"), s(92), function() Catalog.homeSection(plugin, "all") end),
            }
            local shelf = Horizontal:new{ align = "top" }
            local cover_width = math.floor(cover_h * 0.70)
            local cell_w = math.floor(w / 3)
            local missing, current_cache = {}, {}
            for i = 1, math.min(3, #books) do
                local book = books[i]
                local key = book.uuid .. "\n" .. (type(book.last_modified) == "string" and book.last_modified or "")
                local bytes = cache[key]
                current_cache[key] = bytes
                local content
                if bytes then
                    local ok, bb = pcall(RenderImage.renderImageData, RenderImage, bytes, #bytes, false)
                    if ok and bb then
                        content = Image:new{ image = bb, width = cover_width, height = cover_h, scale_factor = 0 }
                    end
                elseif bytes == nil then
                    missing[#missing + 1] = book
                end
                content = content or Frame:new{ padding = s(5), margin = 0, bordersize = s(1),
                    Center:new{ dimen = Geom:new{ w = cover_width - s(12), h = cover_h - s(12) },
                        label(book.title or "", 13, cover_width - s(14), false, "cfont") } }
                local cell = Vertical:new{ align = "center",
                    Center:new{ dimen = Geom:new{ w = cell_w, h = cover_h }, content },
                    gap(4),
                    label(Library.localPath(plugin, book) and _("On Kindle") or _("Not downloaded"), 11, cell_w),
                }
                shelf[#shelf + 1] = target(cell, Geom:new{ w = cell_w, h = cover_h + s(24) },
                    function() Catalog.openFromHome(plugin, book) end)
            end
            cache = current_cache
            column[#column + 1] = shelf
            if #missing > 0 and not fetching and NetworkMgr:isConnected() then
                fetching = true
                UIManager:nextTick(function()
                    fetching = false
                    if plugin.closed or not visible() or not NetworkMgr:isConnected() then return end
                    fetching = true
                    Catalog.homeCovers(plugin, missing, function(covers)
                        fetching = false
                        for _, book in ipairs(missing) do
                            local key = book.uuid .. "\n" .. (type(book.last_modified) == "string" and book.last_modified or "")
                            cache[key] = covers[tostring(book.id)] or false
                        end
                        if visible() then refreshOpen() end
                    end)
                end)
            end
        else
            column[#column + 1] = button(_("Load CWA library"), w, function()
                Catalog.refresh(plugin, nil, nil, nil, refreshOpen)
            end, true)
        end
        if not refresh_attempted and NetworkMgr:isConnected() and plugin.settings.username and plugin.settings.password then
            refresh_attempted = true
            UIManager:scheduleIn(1, function()
                if visible() and not plugin.closed then
                    Catalog.refresh(plugin, nil, nil, nil, refreshOpen)
                else
                    refresh_attempted = false
                end
            end)
        end

        if passages_books ~= books then
            passages, passages_books = Notebook.homePassages(plugin, books), books
        end
        if #passages > 0 then
            column[#column + 1] = gap(16)
            column[#column + 1] = line(w)
            column[#column + 1] = gap(10)
            column[#column + 1] = label(_("From your highlights"), 15, w, true)
            column[#column + 1] = gap(6)
            local index = 1
            local quote = TextBox:new{
                width = w,
                height = quote_h - s(20),
                face = Font:getFace("cfont", s(17)),
                text = passages[index].text,
                scroll = false,
            }
            local source = label(passages[index].title, 12, w, true)
            local quote_area = target(Vertical:new{ align = "left", quote, gap(3), source },
                Geom:new{ w = w, h = quote_h },
                function() Notebook.openHomePassage(passages[index]) end)
            column[#column + 1] = quote_area
            if #passages > 1 then
                repeatWhileVisible(quote_area, plugin, 30, function(region)
                    index = index % #passages + 1
                    quote:setText(passages[index].text)
                    source:setText(passages[index].title)
                    ctx.dirty_region_fn(region)
                end)
            end
        end
        return Center:new{ dimen = Geom:new{ w = width, h = column:getSize().h }, column }
    end

    registry.register(module)
    if plugin.settings.cwa_home_active then
        local config = require("infra/sui_config")
        local tabs = config.loadTabConfig()
        if not plugin.settings.cwa_home_library_tab and #tabs == 2
                and tabs[1] == "homescreen" and tabs[2] == "sui_settings" then
            config.saveTabConfig({ "homescreen", "home", "sui_settings" })
            plugin.settings.cwa_home_library_tab = true
            G_reader_settings:saveSetting("cwasync", plugin.settings)
            G_reader_settings:flush()
            local bar = package.loaded["screens/sui_bottombar"]
            if bar and plugin.ui._simpleui_plugin then bar.rebuildAllNavbars(plugin.ui._simpleui_plugin) end
        end
        refreshOpen()
    end
end

function Home.toggle(plugin)
    Home.register(plugin)
    if not plugin.cwa_home_registry then
        return Notification:notify(_("Open SimpleUI before setting the CWA Home."))
    end
    local store = require("infra/sui_store")
    local config = require("infra/sui_config")
    local settings = plugin.settings
    local function persist()
        G_reader_settings:saveSetting("cwasync", settings)
        G_reader_settings:flush()
        local home = package.loaded["screens/sui_homescreen"]
        if home then home.rebuildLayout() end
    end
    if settings.cwa_home_active then
        local previous = settings.cwa_home_previous_layout or {}
        store:saveSetting("simpleui_layout", previous.layout)
        store:saveSetting(ENABLED, previous.enabled)
        store:saveSetting("simpleui_topbar_enabled", previous.topbar_enabled)
        config.saveTopbarConfig(previous.topbar)
        config.saveTabConfig(previous.tabs)
        G_reader_settings:saveSetting("start_with", previous.start_with)
        config.setBookCloseTarget(previous.close_target)
        settings.cwa_home_active, settings.cwa_home_previous_layout = nil, nil
        persist()
        return
    end
    UIManager:show(ConfirmBox:new{
        text = _("Use the CWA library as the SimpleUI Home? You can restore your previous layout here."),
        ok_text = _("Use CWA Home"),
        ok_callback = function()
            local layout = require("infra/sui_layout")
            settings.cwa_home_previous_layout = {
                layout = layout.load(), enabled = store:readSetting(ENABLED),
                start_with = G_reader_settings:readSetting("start_with"),
                close_target = config.getBookCloseTarget(),
                tabs = store:readSetting("simpleui_bar_tabs"),
                topbar = store:readSetting("simpleui_topbar_config"),
                topbar_enabled = store:readSetting("simpleui_topbar_enabled"),
            }
            local topbar = config.getTopbarConfig()
            topbar.side.clock = "left"
            for _, position in ipairs({ topbar.order_left, topbar.order_center, topbar.order_right }) do
                for i = #position, 1, -1 do
                    if position[i] == "clock" then table.remove(position, i) end
                end
            end
            table.insert(topbar.order_left, 1, "clock")
            store:saveSetting("simpleui_topbar_enabled", true)
            config.saveTopbarConfig(topbar)
            config.saveTabConfig({ "homescreen", "home", "sui_settings" })
            store:saveSetting(ENABLED, true)
            store:saveSetting("simpleui_layout", { pages = {{ id = 1, modules = { ID } }} })
            config.setStartWithHomescreen(true)
            config.setBookCloseTarget(config.BOOK_CLOSE_TARGET.HOMESCREEN)
            settings.cwa_home_active = true
            settings.cwa_home_library_tab = true
            persist()
        end,
    })
end

return Home

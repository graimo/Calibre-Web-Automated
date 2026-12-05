local Catalog = require("CWACatalog")
local BD = require("ui/bidi")
local CenterContainer = require("ui/widget/container/centercontainer")
local Font = require("ui/font")
local Geom = require("ui/geometry")
local OverlapGroup = require("ui/widget/overlapgroup")
local Screen = require("device").screen
local TextWidget = require("ui/widget/textwidget")
local UIManager = require("ui/uimanager")
local util = require("util")

local Home = {}
local ID = "cwa_library_home"
local ENABLED = "simpleui_hs_" .. ID .. "_enabled"
local LAYOUT = "simpleui_layout"
local MENU_TAPS = { "simpleui_hs_menu_tap", "simpleui_menu_tap" }

local function restorePreviousHome(settings, store)
    local previous = settings.cwa_home_previous_layout
    if not previous then return false end
    for key, saved in pairs(previous.book_modules or {}) do store:setNoFlush(key, saved.enabled) end
    store:setNoFlush(ENABLED, previous.enabled)
    store:saveSetting(LAYOUT, previous.layout)
    if previous.changed_navigation ~= false then
        G_reader_settings:saveSetting("start_with", previous.start_with)
        require("infra/sui_config").setBookCloseTarget(previous.close_target)
    end
    settings.cwa_home_active, settings.cwa_home_previous_layout = nil, nil
    return true
end

local function removeShortcuts(store)
    if not store:readSetting(LAYOUT) then return false end
    local layout = require("infra/sui_layout")
    local updated = util.tableDeepCopy(layout.load())
    local changed = false
    for i = #updated.pages, 1, -1 do
        local modules = updated.pages[i].modules
        local count = #modules
        for j = count, 1, -1 do
            if layout.entryId(modules[j]) == ID then
                table.remove(modules, j)
                changed = true
            end
        end
        if count > 0 and #modules == 0 and #updated.pages > 1 then
            table.remove(updated.pages, i)
        end
    end
    if changed then
        store:setNoFlush(ENABLED, false)
        layout.save(updated, nil, nil, nil, { silent = true })
    end
    return changed
end

local function removeSearch(home)
    local entry = home and home.cwa_search_button
    if not entry then return end
    home:unRegisterTouchZones({ entry.zone })
    for i = #entry.container, 1, -1 do
        if entry.container[i] == entry.button then
            table.remove(entry.container, i)
            entry.button:free()
            break
        end
    end
    home.cwa_search_button = nil
end

local function mountSearch(plugin, core, topbar, home)
    removeSearch(home)
    local bar = home._navbar_topbar
    local row = bar and bar[1]
    local filesearcher = plugin.ui.filesearcher
    if plugin.closed or not row or not filesearcher or not Catalog.isConfigured(plugin) then return end
    local style = require("features/sui_style")
    local backdrop = require("infra/sui_backdrop")
    local wallpaper = require("features/sui_wallpaper")
    local icon = TextWidget:new{
        text = style.icon("search"), face = Font:getFace(style.FACE_ICONS, topbar.TOPBAR_FS()),
        fgcolor = backdrop.contentColors(wallpaper.resolveBar("statusbar")),
    }
    local icon_width = icon:getSize().w
    local gutter = Screen:scaleBySize(6)
    local width = math.max(icon_width + 2 * gutter, Screen:scaleBySize(38))
    local left = row[1][1]:getSize().w
    local right = row.dimen.w - row[2][1]:getSize().w
    local center = row[3] and row[3][1]:getSize().w or 0
    local x = right - width - gutter
    if center > 0 and x < (row.dimen.w + center) / 2 then
        x = left + gutter
        if x + width > math.min(right, (row.dimen.w - center) / 2) then x = nil end
    elseif x < left + gutter then
        x = nil
    end
    if not x then icon:free(); return end

    local sw, sh = Screen:getWidth(), Screen:getHeight()
    x = core.SIDE_M() + x
    if BD.mirroredUILayout() then x = sw - width - x end
    local height, container = row.dimen.h, home._navbar_container
    local button = OverlapGroup:new{
        dimen = Geom:new{ w = sw, h = height }, overlap_offset = { 0, 0 }, allow_mirroring = false,
        CenterContainer:new{ dimen = Geom:new{ w = width, h = height }, overlap_offset = { x, 0 }, icon },
    }
    local overrides = {}
    for _, id in ipairs(MENU_TAPS) do
        if home:checkRegisterTouchZone(id) then overrides[#overrides + 1] = id end
    end
    local zone = {
        id = "cwasync_home_search", overrides = overrides, ges = "tap",
        screen_zone = { ratio_x = x / sw, ratio_y = 0, ratio_w = width / sw, ratio_h = height / sh },
        handler = function() return filesearcher:onShowFileSearch() end,
    }
    container[#container + 1] = button
    home.cwa_search_button = { container = container, button = button, zone = zone }
    home:registerTouchZones{ zone }
end

local function installSearch(plugin, home)
    local core = package.loaded["infra/sui_core"]
    local topbar = package.loaded["screens/sui_topbar"]
    if not (core and topbar and core.applyNavbarState and core.replaceTopbar) then return end
    if not plugin.restore_home_search then
        local apply, replace = core.applyNavbarState, core.replaceTopbar
        local function applyNavbarState(widget, container, ...)
            apply(widget, container, ...)
            if widget._id == "hs" then
                UIManager:nextTick(function()
                    if home._instance == widget and widget._navbar_container == container and not plugin.closed then
                        mountSearch(plugin, core, topbar, widget)
                        UIManager:setDirty(widget, "ui")
                    end
                end)
            end
        end
        local function replaceTopbar(widget, ...)
            replace(widget, ...)
            if widget._id == "hs" then mountSearch(plugin, core, topbar, widget) end
        end
        core.applyNavbarState, core.replaceTopbar = applyNavbarState, replaceTopbar
        plugin.restore_home_search = function()
            if core.applyNavbarState == applyNavbarState then core.applyNavbarState = apply end
            if core.replaceTopbar == replaceTopbar then core.replaceTopbar = replace end
            removeSearch(home._instance)
        end
    end
    if home._instance then
        mountSearch(plugin, core, topbar, home._instance)
        UIManager:setDirty(home._instance, "ui")
    end
end

function Home.register(plugin)
    if plugin.closed or plugin.ui.document then return end
    Catalog.installLibraryTab(plugin)
    local home = package.loaded["screens/sui_homescreen"]
    if not home and package.loaded["infra/sui_core"] then
        local ok, module = pcall(require, "screens/sui_homescreen")
        if ok then home = module end
    end
    if not home then return end
    if not plugin.cwa_home_layout_ready then
        local store = require("infra/sui_store")
        local settings = plugin.settings
        local restored = restorePreviousHome(settings, store)
        local removed = removeShortcuts(store)
        if restored or removed or settings.cwa_home_shortcuts_added or settings.cwa_home_shortcuts_paged then
            settings.cwa_home_shortcuts_added, settings.cwa_home_shortcuts_paged = nil, nil
            G_reader_settings:saveSetting("cwasync", settings)
            G_reader_settings:flush()
        end
        plugin.cwa_home_layout_ready = true
        if restored or removed then home.rebuildLayout() end
    end
    installSearch(plugin, home)
end

return Home

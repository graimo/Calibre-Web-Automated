local Catalog = require("CWACatalog")
local Button = require("ui/widget/button")
local HorizontalGroup = require("ui/widget/horizontalgroup")
local HorizontalSpan = require("ui/widget/horizontalspan")
local Size = require("ui/size")
local util = require("util")
local _ = require("gettext")

local Home = {}
local ID = "cwa_library_home"
local ENABLED = "simpleui_hs_" .. ID .. "_enabled"
local LAYOUT = "simpleui_layout"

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

local function addShortcuts(store)
    local layout = require("infra/sui_layout")
    local updated = util.tableDeepCopy(layout.load())
    if #updated.pages == 0 then updated.pages[1] = { id = 1, modules = {} } end
    local target = updated.pages[1].modules
    local position = #target + 1
    for _, page in ipairs(updated.pages) do
        for index, entry in ipairs(page.modules) do
            local id = layout.entryId(entry)
            if id == ID then return false end
            if id == "coverdeck" then target, position = page.modules, index + 1 end
        end
    end
    table.insert(target, position, ID)
    store:setNoFlush(ENABLED, true)
    store:saveSetting(LAYOUT, updated)
    return true
end

function Home.register(plugin)
    if plugin.closed or plugin.ui.document then return end
    Catalog.installLibraryTab(plugin)
    local registry = package.loaded["modules/moduleregistry"]
    if not (registry and registry.register) then return end
    if plugin.cwa_home_registry ~= registry then
        plugin.cwa_home_registry = registry
        local function build(width)
            local gap = Size.padding.default
            local left = math.floor((width - gap) / 2)
            return HorizontalGroup:new{
                Button:new{ text = _("CWA library"), width = left, callback = function() Catalog.show(plugin) end },
                HorizontalSpan:new{ width = gap },
                Button:new{ text = _("Z-Library"), width = width - left - gap,
                    callback = function() Catalog.searchZLibrary(plugin) end },
            }
        end
        registry.register{
            id = ID, name = _("CWA shortcuts"), category = "shortcuts", enabled_key = ID .. "_enabled",
            default_on = false, build = build,
        }
    end

    local settings = plugin.settings
    if settings.cwa_home_shortcuts_added and not settings.cwa_home_previous_layout then return end
    local store = require("infra/sui_store")
    local changed = restorePreviousHome(settings, store)
    if not settings.cwa_home_shortcuts_added and Catalog.isConfigured(plugin) then
        changed = addShortcuts(store) or changed
        settings.cwa_home_shortcuts_added = true
    end
    if changed or settings.cwa_home_shortcuts_added then
        G_reader_settings:saveSetting("cwasync", settings)
        G_reader_settings:flush()
    end
    local home = package.loaded["screens/sui_homescreen"]
    if changed and home then home.rebuildLayout() end
end

return Home

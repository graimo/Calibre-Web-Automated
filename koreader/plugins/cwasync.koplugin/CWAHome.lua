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

local function placeShortcuts(migrate)
    local layout = require("infra/sui_layout")
    local updated = util.tableDeepCopy(layout.load())
    local source, position, cover_page, cover_position
    local next_id = 1
    for _, page in ipairs(updated.pages) do
        next_id = math.max(next_id, (tonumber(page.id) or 0) + 1)
        for index, entry in ipairs(page.modules) do
            local id = layout.entryId(entry)
            if id == ID then source, position = page, index end
            if id == "coverdeck" then cover_page, cover_position = page, index end
        end
    end

    if migrate then
        -- Only relocate the row at the old automatic insertion point.
        if not source or source.hidden or #source.modules == 1 or source ~= (cover_page or updated.pages[1])
                or position ~= (cover_position and cover_position + 1 or #source.modules) then
            return false
        end
        table.remove(source.modules, position)
    elseif source then
        return false
    end

    local first = updated.pages[1]
    if #updated.pages == 1 and not first.hidden and #first.modules == 0 then
        first.modules[1] = ID
    else
        updated.pages[#updated.pages + 1] = { id = next_id, modules = { ID } }
    end
    layout.save(updated, nil, nil, nil, { silent = true })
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
    if settings.cwa_home_shortcuts_paged and not settings.cwa_home_previous_layout then return end
    local store = require("infra/sui_store")
    local changed = restorePreviousHome(settings, store)
    if settings.cwa_home_shortcuts_added or Catalog.isConfigured(plugin) then
        changed = placeShortcuts(settings.cwa_home_shortcuts_added) or changed
        settings.cwa_home_shortcuts_added, settings.cwa_home_shortcuts_paged = true, true
    end
    if changed or settings.cwa_home_shortcuts_paged then
        G_reader_settings:saveSetting("cwasync", settings)
        G_reader_settings:flush()
    end
    local home = package.loaded["screens/sui_homescreen"]
    if changed and home then home.rebuildLayout() end
end

return Home

local _ = require("gettext")
local Context = {}

-- Older CREngine versions expose the EPUB spine item through the structured
-- ancestor list for a range. Only request the selectors for one word.
local function documentFragment(doc, xp)
    if not doc.getHTMLFromXPointers or not doc.getNextVisibleWordEnd then return end
    local _, _, selectors = doc:getHTMLFromXPointers(xp, doc:getNextVisibleWordEnd(xp) or xp, 0x8000, true)
    if type(selectors) ~= "string" then return end
    local found
    for line in selectors:gmatch("[^\n]+") do
        local attrs = line:match("^%d+\t%d+\t%d+\tDocFragment\t(.*)$")
        local id = attrs and attrs:match("%[id=_doc_fragment_(%d+)%]")
        if id then
            if found and found ~= tonumber(id) then return end
            found = tonumber(id)
        end
    end
    return found
end

-- KOReader and CWA must be looking at the same edition. Printed page numbers and
-- percentages are layout dependent and cannot identify an EPUB section.
function Context.current(ui, result, checksum)
    if not checksum or result.checksum ~= checksum then return end
    local doc, toc = ui.document, ui.toc
    local xp = doc:getXPointer()
    if not xp then return end
    local spine, idref, fragment
    if doc.getEPubCFIFromXPointer then
        local cfi = doc:getEPubCFIFromXPointer(xp)
        if type(cfi) == "string" then
            local step, assertion = cfi:match("^epubcfi%(/6/(%d+)([^!]*)!")
            spine = tonumber(step) and tonumber(step) / 2
            idref = assertion and assertion:match("^%[([%w_%.%-]+)%]$")
        end
    end
    if not spine then fragment = documentFragment(doc, xp) end
    local sections = {}
    for _, section in ipairs(result.sections) do
        if (not spine or section.spine == spine) and (not idref or section.idref == idref)
                and (not fragment or section.fragment == fragment) then
            sections[#sections+1] = section
        end
    end
    if #sections == 1 and (spine or fragment or #result.sections == 1) then return sections[1] end
    if ui.doc_settings and ui.doc_settings:isTrue("alternative_toc") then return end
    if not toc or not toc.getTocIndexByPage then return end
    local n = toc:getTocIndexByPage(xp)
    local entry = n and toc.toc and toc.toc[n]
    if not entry or not entry.xpointer or not entry.title then return end
    local cmp = doc:compareXPointers(entry.xpointer, xp)
    if not cmp or cmp < 0 then return end
    local function normalize(s) return s:lower():gsub("%s+", " "):match("^%s*(.-)%s*$") end
    local title = normalize(entry.title)
    if title == "" then return end
    local found
    for _, section in ipairs(sections) do
        if normalize(section.title) == title then
            if found then return end
            found = section
        end
    end
    if not spine and not fragment then
        for i, other in ipairs(toc.toc) do
            if i ~= n and other.title and normalize(other.title) == title then return end
        end
    end
    return found
end

function Context.install(plugin, open)
    local menu = plugin.ui.menu
    if not menu or not plugin.ui.document then return end
    local hooks = package.loaded["infra/sui_menu_hooks"]
    if not hooks and plugin.ui.simpleui then
        local ok, mod = pcall(require, "infra/sui_menu_hooks")
        if ok then hooks = mod end
    end
    if not hooks then return end
    local icon = "notice-question"
    local ok, registry = pcall(require, "infra/sui_icon_registry")
    if ok and plugin.path then
        registry.register("cwa_reader_chat", plugin.path .. "/reader-chat.svg")
        icon = "cwa_reader_chat"
    end
    -- The hook is shared by reader instances. Look up the active instance on tap.
    menu._cwa_open_chat = function() open(plugin) end
    hooks.register({id="cwa_reader_chat", order=hooks.ORDER.TAB_LAYOUT + 1, prepare=function(active, target)
        if target ~= hooks.TARGET.READER or not active.tab_item_table or not active._cwa_open_chat then return end
        for _, item in ipairs(active.tab_item_table) do if item.id == "cwa_reader_chat" then return end end
        table.insert(active.tab_item_table, {id="cwa_reader_chat", icon=icon, text=_("Discuss this book"), remember=false,
            callback=function()
                require("ui/uimanager"):nextTick(function()
                    if not active._cwa_open_chat then return end
                    active:onCloseReaderMenu()
                    active._cwa_open_chat()
                end)
            end})
    end})
    if menu.tab_item_table then hooks.refresh(menu, hooks.TARGET.READER) end
end

return Context

-- Run from the repository root with LuaJIT.
package.path = "koreader/plugins/cwasync.koplugin/?.lua;" .. package.path

local function noop() end
local function identity(value) return value end
local dialog, routed, connected, requests, scheduled
local stack = {}
local function buttons(rows)
    local by_id = {}
    for _, row in ipairs(rows) do
        for _, button in ipairs(row) do
            if button.id then by_id[button.id] = button end
            button.enabled = button.enabled ~= false
            button.enableDisable = function(self, enabled) self.enabled = enabled end
            button.setText = function(self, text) self.text = text end
        end
    end
    return {buttons_layout = rows, getButtonById = function(_, id) return by_id[id] end}
end

local InputDialog = {}
function InputDialog:extend(class) return setmetatable(class, {__index = self}) end
function InputDialog:new(spec)
    setmetatable(spec, {__index = self})
    spec:init()
    return spec
end
function InputDialog:init()
    self.button_table = buttons(self.buttons)
    self.vgroup, self.layout = {self.title, resetLayout = noop}, {{}}
end
function InputDialog:getInputText() return self.input or "" end
InputDialog.onShowKeyboard = noop
package.loaded["ui/widget/inputdialog"] = InputDialog
package.loaded["ui/widget/buttontable"] = {new = function(_, spec) return buttons(spec.buttons) end}
package.loaded["ui/widget/menu"] = {new = function(_, spec) return spec end}
package.loaded["ui/widget/textviewer"] = {new = function(_, spec)
    spec.reinit = function(self) self.box_widget = {} end
    spec:reinit()
    return spec
end}
package.loaded["ui/widget/notification"] = {notify = noop}
package.loaded["ui/network/manager"] = {isConnected = function() return connected end}
package.loaded["ui/uimanager"] = {
    show = function(_, widget) stack[#stack+1] = widget; dialog = widget end,
    close = function(_, widget)
        assert(widget == table.remove(stack))
        dialog = stack[#stack]
    end,
    scheduleIn = function(_, _, task) assert(not scheduled); scheduled = task end,
    unschedule = function(_, task) assert(task == scheduled); scheduled = nil end,
    nextTick = function(_, task) task() end,
    setDirty = noop,
}
package.loaded["ui/trapper"] = {
    wrap = function(_, task) task() end,
    dismissableRunInSubprocess = function(_, task) return true, task() end,
}
package.loaded["ffi/sha2"] = {md5 = identity}
package.loaded.gettext = identity
package.loaded.CWALibraryClient = {
    serverAddress = identity,
    assistantTurn = function(_, _, payload)
        assert(connected and payload.sources == nil)
        requests = requests + 1
        return {state = "ready", answer = "**Ocean** [1]", blocks = {{tag = "p", children = {
            {tag = "strong", children = {"Ocean"}}, " ", {ref = 1}}}},
            sources = {{number = 1, kind = "book", title = "Ocean & Tide"}}}
    end,
}
package.loaded.CWACatalog = {
    assistantSource = function(_, card) routed = card.title end,
    isConfigured = function(plugin) return plugin.settings.password ~= nil end,
    searchLocal = function(_, query) routed = "local " .. query end,
    searchZLibrary = function(_, query) assert(connected); routed = "external " .. query end,
}
package.loaded.CWANotebook = {showLibrary = function(_, search, query)
    assert(search)
    routed = "notes " .. query
end}
G_reader_settings = {saveSetting = noop, flush = noop}

local assistant = require("CWAReadingAssistant")
local plugin = {settings = {server = "https://cwa.example", username = "reader", password = "fixture"}}
local function mode(id) return dialog.source_bar:getButtonById(id) end
local function submit() dialog.button_table:getButtonById("submit").callback() end
requests = 0
connected = false
assistant.show(plugin)
assert(dialog.mode == "library" and mode("library").enabled and mode("notes").enabled)
assert(not mode("auto").enabled and not mode("external").enabled)
dialog.input = "typed offline"
mode("external").callback()
assert(dialog.mode == "library")
submit()
assert(routed == "local typed offline" and requests == 0)

assistant.show(plugin)
mode("notes").callback()
dialog.input = "My passage"
connected = true
dialog:onNetworkConnected()
assert(dialog.mode == "notes" and mode("auto").enabled and mode("external").enabled)
dialog:init(true) -- InputDialog reconstructs its buttons when the keyboard changes.
assert(dialog.mode == "notes" and mode("notes").text == "✓ Highlights")
submit()
assert(routed == "notes My passage" and requests == 0)

assistant.show(plugin)
assert(dialog.mode == "auto")
dialog.input = "city"
mode("library").callback()
submit()
assert(routed == "local city" and requests == 0)
assistant.show(plugin)
dialog.input = "city"
mode("external").callback()
submit()
assert(routed == "external city" and requests == 0)
assistant.show(plugin)
dialog.input = "What should I read?"
submit()
assert(requests == 1 and dialog.text_format == "html")
assert(dialog.text:find(">You</b>", 1, true) and dialog.text:find(">Reading assistant</b>", 1, true))
assert(dialog.text:find("<strong>Ocean</strong>", 1, true) and dialog.text:find("Ocean &amp; Tide", 1, true))
assert(dialog.text:find('href="cwa-source:1"', 1, true))
dialog.box_widget.html_link_tapped_callback({uri = "cwa-source:1"})
assert(routed == "Ocean & Tide")
dialog.buttons_table[1][1].callback()

assistant.show(plugin)
dialog.input = "keep my draft"
local last = dialog.button_table:getButtonById("last")
assert(last.enabled)
dialog:onNetworkDisconnecting() -- The radio may still report connected during teardown.
assert(not last.enabled and not mode("auto").enabled and dialog.mode == "library")
connected = false
dialog:onNetworkDisconnected()
last.callback()
assert(dialog.input == "keep my draft" and requests == 1)
connected = true
dialog:onResume()
assert(last.enabled and dialog.mode == "library")
mode("external").callback()
connected = false -- Enter arrives before the network event.
routed = nil
submit()
assert(routed == nil and dialog.mode == "library" and dialog.input == "keep my draft")
submit()
assert(routed == "local keep my draft" and requests == 1)

connected = true
package.loaded.CWALibraryClient.assistantTurn = function() return nil, "timeout" end
assistant.show(plugin)
dialog.input = "search again locally"
submit()
assert(dialog.text:find("Could not contact", 1, true))
assert(routed == "local keep my draft")
local rid, conversation, polls
package.loaded.CWALibraryClient.assistantTurn = function(_, id, payload)
    if not rid then
        rid, conversation, polls = id, payload.conversation, 0
        return {state = "busy"}
    end
    assert(id == rid)
    polls = polls + 1
    if polls == 1 then assert(payload.conversation == conversation); return {state = "working"} end
    assert(not payload)
    return {state = "ready", answer = "Try Tides.", sources = {}}
end
local function tick() local task = scheduled; scheduled = nil; task() end
dialog.buttons_table[1][2].callback() -- retry the same turn
local waiting = dialog
assert(dialog.text:find("Waiting for a reply", 1, true))
tick()
assert(waiting == dialog and scheduled)
tick() -- the completed answer replaces the waiting state without a tap
assert(dialog ~= waiting and not scheduled and dialog.text:find("Try Tides.", 1, true))
dialog.buttons_table[1][1].callback()
assert(not scheduled)
assistant.show(plugin)
dialog.button_table:getButtonById("last").callback()
assert(dialog.text:find("Try Tides.", 1, true))
dialog.buttons_table[1][2].callback()
dialog.buttons[1][1].callback() -- cancel a follow-up and return to the conversation
assert(dialog.text:find("Try Tides.", 1, true))
dialog.buttons_table[1][2].callback()
dialog.input = "Why?"
package.loaded.CWALibraryClient.assistantTurn = function(_, id, payload)
    assert(id ~= rid and payload.conversation == conversation and payload.question == "Why?")
    return {state = "ready", answer = "Because of the **setting**. [1]", sources = {{number = 1, kind = "analysis", title = "This source",
        detail_blocks = {{tag = "blockquote", children = {"One excerpt"}}, {tag = "p", children = {"Chapter two"}}}}},
        previous_turns = {{question = "search again locally", answer = "Try Tides. [1]", sources = {{number = 1, kind = "note", title = "Earlier source"}}}}}
end
submit()
assert(dialog.text:find("<strong>setting</strong>", 1, true) and not dialog.text:find("**", 1, true))
local current_turn = dialog
dialog.buttons_table[2][1].callback()
dialog:onMenuSelect(dialog.item_table[1])
assert(dialog.text:find("Try Tides.", 1, true))
local earlier_turn = dialog
dialog.box_widget.html_link_tapped_callback({uri = "cwa-source:1"})
assert(dialog.title == "Earlier source" and dialog.text == "Highlights")
package.loaded["ui/uimanager"]:close(dialog)
assert(dialog == earlier_turn)
dialog.buttons_table[1][1].callback()
assert(dialog == current_turn)
dialog.box_widget.html_link_tapped_callback({uri = "cwa-source:1"})
assert(dialog.title == "This source" and dialog.text_format == "html")
assert(dialog.text:find("<blockquote>One excerpt</blockquote>", 1, true) and dialog.text:find("Chapter two", 1, true))
package.loaded["ui/uimanager"]:close(dialog)
dialog.buttons_table[1][1].callback()

package.loaded.CWALibraryClient.assistantTurn = function()
    return {state = "failed", message = "Bedrock reached the output limit.", reference = "abc123def456"}
end
assistant.show(plugin)
dialog.input = "Another question"
submit()
assert(dialog.text:find("Bedrock reached the output limit.", 1, true) and dialog.text:find("abc123def456", 1, true))
dialog.buttons_table[1][1].callback()

local makeAction
plugin.ui = {highlight = {addToHighlightDialog = function(_, _, builder) makeAction = builder end}}
assistant.install(plugin)
package.loaded.CWACatalog.activeBook = function() return {id = 7, uuid = "seven", title = "A story"} end
local reader = {ui = {rolling = true}, selected_text = {text = "Il mare", pos0 = "chapter-one"}, onClose = noop,
    getHighlightChapter = function(_, pos) assert(pos == "chapter-one"); return "Capitolo I" end}
makeAction(reader).callback()
assert(dialog.description:find("Il mare", 1, true) and dialog.description:find("Capitolo I", 1, true))
package.loaded.CWALibraryClient.assistantTurn = function(_, _, payload)
    assert(payload.book_id == 7 and payload.uuid == "seven" and payload.selection == "Il mare" and payload.selection_chapter == "Capitolo I")
    return {state = "ready", answer = "Due edizioni", sources = {}, catalog_groups={{title="Un romanzo", numbers={2, 1}}}, catalog_results = {
        {kind = "external", number = 1, title = "Prima", format = "EPUB", language = "IT", import_token = "first"},
        {kind = "external", number = 2, title = "Seconda", format = "EPUB", language = "EN", import_token = "second"}}}
end
dialog.input = "Quale edizione?"; submit()
assert(dialog.text:find("Il mare", 1, true) and dialog.text:find("Download into CWA", 1, true))
dialog.box_widget.html_link_tapped_callback({uri = "cwa-source:2"}); assert(routed == "Seconda")
dialog.buttons_table[#dialog.buttons_table][1].callback()
assert(dialog.item_table[1].text:find("✓ Seconda", 1, true))
dialog:onMenuSelect(dialog.item_table[2]); assert(routed == "Prima")
assert(dialog.text:find('href="cwa-source:1"', 1, true) and not dialog.text:find('href="cwa-source:2"', 1, true))
dialog.box_widget.html_link_tapped_callback({uri = "cwa-quote:selection"}); assert(dialog.text == "Il mare")
package.loaded["ui/uimanager"]:close(dialog); dialog.buttons_table[1][1].callback()

local hook, closed, through, conversation_id
package.loaded["infra/sui_menu_hooks"] = {TARGET={READER="reader"}, ORDER={TAB_LAYOUT=10},
    register=function(value) hook=value end, refresh=function(menu, target) hook.prepare(menu, target) end}
plugin.ui.menu = {tab_item_table={}, onCloseReaderMenu=function() closed=true end}
plugin.ui.document = {file="fixture.epub", getXPointer=function() return "current" end,
    getNextVisibleWordEnd=function() return "next" end, getHTMLFromXPointers=function(_, xp, _, flags, root)
        assert(xp == "current" and flags == 0x8000 and root)
        return "", {}, "0\t2\t33\tbody\n9\t3\t449\tDocFragment\t[id=_doc_fragment_1]\n"
    end}
local sections = {{index=1, fragment=0, title="Chapter"}, {index=2, fragment=1, title="Chapter"},
    {index=3, fragment=2, title="Ending"}}
package.loaded.util = {partialMD5=function() return "matching" end}
package.loaded.CWALibraryClient.assistantSections = function(_, book, locations)
    assert(book.id == 7 and locations)
    return {uuid="seven", edition="same-edition", checksum="matching", sections=sections}
end
package.loaded.CWALibraryClient.assistantTurn = function(_, _, payload)
    assert(payload.book_only and payload.sources[1] == "library" and #payload.sources == 1)
    assert(payload.through == through and payload.edition == "same-edition" and payload.book_id == 7)
    if conversation_id then assert(conversation_id ~= payload.conversation) end
    conversation_id = payload.conversation
    return {state="ready", answer="A reply.", sources={}}
end
assistant.install(plugin); assistant.install(plugin)
assert(#plugin.ui.menu.tab_item_table == 1)
plugin.ui.menu.tab_item_table[1].callback()
assert(closed and not dialog.source_bar and dialog.button_table:getButtonById("current").text == "✓ Through current section")
through = 2; dialog.input = "Who is speaking?"; submit()
dialog.buttons_table[1][2].callback(); dialog.input = "Who was it?"
dialog.button_table:getButtonById("whole").callback()
assert(dialog.input == "Who was it?" and dialog.button_table:getButtonById("whole").text == "✓ Whole book")
through = 3; submit(); dialog.buttons_table[1][1].callback()
package.loaded.util.partialMD5 = function() return "another edition" end
assistant.fromReader(plugin)
assert(not dialog.button_table:getButtonById("current").enabled and not dialog.button_table:getButtonById("submit").enabled)
dialog.button_table:getButtonById("whole").callback()
assert(dialog.button_table:getButtonById("submit").enabled)
dialog.buttons[1][1].callback()

-- Calibre may embed metadata before sending an EPUB. A known export is usable
-- only when the live reading position aligns unambiguously with the server TOC.
local ctx = require("CWAReaderContext")
local remote = {checksum="original", sections={{index=1,title="Cover"}, {index=2,title="Part"},
    {index=3,title="Interlude"}, {index=4,title="Part"}, {index=5,title="Afterword"}}}
local export = {formats={{format="EPUB",checksum="exported",previous_checksums={"old"}}}}
local native = {{title="Part",xpointer="/a"}, {title="Interlude",xpointer="/b"}, {title="Part",xpointer="/c"}}
local reader = {rolling={getBookLocation=function() return "/reading" end},
    document={compareXPointers=function(_,entry,xp) assert(entry=="/c" and xp=="/reading"); return 1 end},
    toc={toc=native,getTocIndexByPage=function(_,xp) assert(xp=="/reading"); return 3 end}}
assert(ctx.current(reader,remote,"exported",export).index == 4)
assert(not ctx.current(reader,remote,"old",export))
table.insert(remote.sections, 5, {index=5,title="Part"})
assert(not ctx.current(reader,remote,"exported",export))
table.remove(remote.sections,5); remote.sections[3].title="Different chapter"
assert(not ctx.current(reader,remote,"exported",export))

plugin.settings.password = nil
assistant.show(plugin)
assert(dialog.mode == "library" and not mode("auto").enabled and not mode("external").enabled)
print("PASS: search modes, local routing, AI and catalog routing, connection changes and draft retention")

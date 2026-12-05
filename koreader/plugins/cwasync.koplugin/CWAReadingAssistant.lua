local ChatPage = require("CWAChatPage")
local Client = require("CWALibraryClient")
local InputDialog = require("ui/widget/inputdialog")
local Menu = require("ui/widget/menu")
local NetworkMgr = require("ui/network/manager")
local Notification = require("ui/widget/notification")
local TextViewer = require("ui/widget/textviewer")
local Trapper = require("ui/trapper")
local UIManager = require("ui/uimanager")
local md5 = require("ffi/sha2").md5
local _ = require("gettext")

local Assistant = {}
local search_modes = {
    {id = "auto", text = _("Ask AI")}, {id = "library", text = _("Local books")},
    {id = "notes", text = _("Highlights")}, {id = "external", text = "Z-Library"},
}

local SearchDialog = InputDialog:extend{}
function SearchDialog:updateModes(requested)
    local connected = not self.disconnecting and not not NetworkMgr:isConnected()
    local available = {library = true, notes = true, auto = connected and self.has_ai,
        external = connected and self.has_catalog}
    local mode = available[requested] and requested or self.mode
    if not available[mode] then mode = "library" end
    local changed = self.mode ~= mode
    self.mode = mode
    local function updateButton(button, enabled)
        if button and button.enabled ~= enabled then
            button:enableDisable(enabled)
            changed = true
        end
    end
    if self.source_bar then
        for _, choice in ipairs(search_modes) do
            local button = self.source_bar:getButtonById(choice.id)
            button:setText(mode == choice.id and ("✓ " .. choice.text) or choice.text, button.width)
            updateButton(button, available[choice.id])
        end
    else
        updateButton(self.button_table:getButtonById("submit"), available.auto and not self.no_boundary)
    end
    updateButton(self.button_table:getButtonById("last"), available.auto)
    if changed and self.dimen then UIManager:setDirty(self, "ui", self.dimen) end
end

function SearchDialog:init(reinit)
    InputDialog.init(self, reinit)
    if self.general_search then
        local row = {}
        for _, choice in ipairs(search_modes) do
            row[#row + 1] = {id = choice.id, text = choice.text,
                callback = function() self:updateModes(choice.id) end}
        end
        self.source_bar = require("ui/widget/buttontable"):new{
            width = self.width, buttons = {row}, show_parent = self,
        }
        table.insert(self.vgroup, 2, self.source_bar)
        self.vgroup:resetLayout()
        table.insert(self.layout, 2, self.source_bar.buttons_layout[1])
    end
    self:updateModes()
end

function SearchDialog:onNetworkDisconnecting()
    self.disconnecting = true
    self:updateModes()
end
SearchDialog.onNetworkDisconnected = SearchDialog.onNetworkDisconnecting

function SearchDialog:onNetworkConnected()
    self.disconnecting = nil
    self:updateModes()
end
SearchDialog.onResume = SearchDialog.onNetworkConnected

local function notify(text) Notification:notify(text, Notification.SOURCE_ALWAYS_SHOW) end
local function save(plugin)
    G_reader_settings:saveSetting("cwasync", plugin.settings)
    G_reader_settings:flush()
end
local function account(plugin)
    local s = plugin.settings
    local server = Client.serverAddress(s.server)
    if server and server:sub(1, 8) == "https://" and s.username and s.password then
        return md5(server .. "\n" .. s.username), {server = server, username = s.username, password = s.password}
    end
end
local function freshId() return md5(tostring(os.time()) .. tostring({}) .. tostring(os.clock())) end
local function list(title, items)
    local view
    view = Menu:new{ title = title, item_table = items, items_max_lines = 2,
        onMenuSelect = function(_, item) UIManager:close(view); item.callback(); return true end }
    UIManager:show(view)
end
local function request(plugin, key, task, done, failed)
    local function fail(message)
        if failed then failed(message) else notify(message) end
    end
    if not NetworkMgr:isConnected() then return fail(_("Reconnect to Wi-Fi to continue.")) end
    Trapper:wrap(function()
        local ok, completed, result, err, status = pcall(Trapper.dismissableRunInSubprocess, Trapper, task, {})
        if plugin.closed or account(plugin) ~= key then return end
        if ok and completed and result then done(result)
        else fail(status == 401 and _("CWA rejected the login.") or _("Could not contact the reading assistant.")) end
    end)
end

local prompt, openChat
local function stopPolling(plugin)
    if plugin.reader_poll then UIManager:unschedule(plugin.reader_poll); plugin.reader_poll = nil end
end

openChat = function(plugin, key, config, chat, previous)
    stopPolling(plugin)
    local view, rid = nil, chat.rid
    local history = previous or {}
    local function current()
        return view ~= nil and plugin.reader_view == view and not plugin.closed and account(plugin) == key
            and plugin.settings.reader_chats[key] == chat and chat.rid == rid
    end
    local function leave()
        if plugin.reader_view == view then
            plugin.reader_view = nil
            stopPolling(plugin)
        end
    end
    local function close()
        leave()
        if view then UIManager:close(view); view = nil end
    end
    local poll
    local function draw(message, result, retry)
        local turn = result or {answer = message}
        local function openSource(card, historical, leave_page)
            if card.detail_blocks then
                return UIManager:show(TextViewer:new{title = card.title, text_format = "html", show_menu = false,
                    text = ChatPage.body({blocks = card.detail_blocks}, {})})
            end
            if not historical or card.uuid or card.document or card.text or card.period or (card.kind == "external" and card.format) then
                return require("CWACatalog").assistantSource(plugin, card, key, leave_page)
            end
            UIManager:show(TextViewer:new{title = card.title, text = ChatPage.describe(card), show_menu = false})
        end
        local function showTurn(question, content, buttons, historical, on_close)
            local choices = {}
            local html, cards, editions = ChatPage.render(question, content, chat.context, choices)
            local page, tapped
            local function source(card)
                if plugin.closed or account(plugin) ~= key then return end
                openSource(card, historical, function()
                    if historical then UIManager:close(page) end
                    close()
                end)
            end
            if #(content.sources or {}) > 0 then
                local row = buttons[#buttons]
                row[#row+1] = {text = _("Sources") .. " (" .. #content.sources .. ")", callback = function()
                    local items = {}
                    for _, card in ipairs(content.sources) do
                        items[#items+1] = {text = "[" .. card.number .. "] " .. card.title, callback = function() source(card) end}
                    end
                    list(_("Sources"), items)
                end}
            end
            local groups = content.catalog_groups or {}
            if #groups == 0 then
                groups = {}
                for _, card in ipairs(editions) do groups[#groups+1] = {title=card.title, numbers={card.number}} end
            end
            local function pick(index)
                local group, items = groups[index], {}
                if not group then return end
                for _, number in ipairs(group.numbers) do
                    local card = cards[number]
                    if card then
                        local label = {card.title}
                        for _, field in ipairs({"author", "language", "format", "year", "publisher", "size", "isbn"}) do
                            if card[field] and card[field] ~= "" then label[#label+1] = tostring(card[field]) end
                        end
                        local selected = (choices[index] or group.numbers[1]) == number
                        items[#items+1] = {text = (selected and "✓ " or "") .. table.concat(label, " · "), callback = function()
                            choices[index] = number
                            page.text = ChatPage.render(question, content, chat.context, choices)
                            page:reinit()
                            page.box_widget.html_link_tapped_callback = tapped
                            source(card)
                        end}
                    end
                end
                items[#items+1] = {text = _("Search all results for this title"), callback = function()
                    require("CWACatalog").searchZLibrary(plugin, group.title)
                end}
                list(group.title, items)
            end
            if #groups > 0 then
                buttons[#buttons+1] = {{text = _("Editions on Z-Library"), callback = function()
                    if #groups == 1 then return pick(1) end
                    local items = {}
                    for i, group in ipairs(groups) do
                        items[i] = {text=group.title, callback=function() pick(i) end}
                    end
                    list(_("Editions on Z-Library"), items)
                end}}
            end
            page = TextViewer:new{title = chat.title or _("Reading assistant"), text = html, text_format = "html",
                buttons_table = buttons, show_menu = false, close_callback = on_close}
            tapped = function(link)
                local group = tonumber((link.uri or ""):match("^cwa%-editions:(%d+)$"))
                if group then return pick(group) end
                if link.uri == "cwa-quote:selection" and chat.context.selection then
                    return UIManager:show(TextViewer:new{title = chat.context.selection_chapter or _("Selected passage"),
                        text = chat.context.selection, show_menu = false})
                end
                local number = tonumber((link.uri or ""):match("^cwa%-source:(%d+)$"))
                if cards[number] then source(cards[number]) end
            end
            page.box_widget.html_link_tapped_callback = tapped
            return page
        end
        local buttons = {{{text = _("Close"), callback = close}}}
        if result then
            buttons[1][2] = {text = _("Reply"), callback = function()
                prompt(plugin, key, config, chat, nil, nil, close, history, result)
            end}
            if #history > 0 then
                buttons[2] = {{text = _("Earlier messages"), callback = function()
                    local items = {}
                    for index, earlier in ipairs(history) do
                        items[index] = {text = earlier.question, callback = function()
                            local page
                            local back = {{ {text = _("Back to conversation"), callback = function() UIManager:close(page) end} }}
                            page = showTurn(earlier.question, earlier, back, true)
                            UIManager:show(page)
                        end}
                    end
                    list(_("Earlier messages"), items)
                end}}
            end
        elseif retry then
            buttons[1][2] = {text = _("Retry"), callback = function() openChat(plugin, key, config, chat, history) end}
        elseif retry == false then
            buttons[1][2] = {text = _("New question"), callback = function()
                close(); prompt(plugin, key, config, {conversation = freshId(), context = chat.context, title = chat.title, book_scope = chat.book_scope})
            end}
        end
        if plugin.reader_view then UIManager:close(plugin.reader_view) end
        view = showTurn(chat.question, turn, buttons, false, leave)
        plugin.reader_view = view
        UIManager:show(view)
    end
    poll = function(attempt)
        if not current() then return end
        local payload = chat.pending
        request(plugin, key, function() return Client.assistantTurn(config, rid, payload) end, function(result)
            if not current() then return end
            if result.state == "ready" then
                if chat.pending then chat.pending = nil; save(plugin) end
                history = result.previous_turns or history
                draw(result.answer, result)
            elseif result.state == "working" or result.state == "busy" then
                if result.state == "working" and chat.pending then chat.pending = nil; save(plugin) end
                if attempt >= 180 then return draw(_("Still waiting for CWA. Retry to check this answer."), nil, true) end
                plugin.reader_poll = function()
                    plugin.reader_poll = nil
                    poll(attempt + 1)
                end
                UIManager:scheduleIn(2, plugin.reader_poll)
            elseif result.state == "failed" then
                draw((result.message or _("CWA could not answer this question.")) .. "\n" ..
                    _("Reference") .. " " .. (result.reference or rid:sub(1, 12)), nil, false)
            else
                local messages = {not_configured = _("Choose a Bedrock model in CWA’s reading assistant settings."),
                    missing = _("This answer has expired."), unavailable_book = _("This book is no longer available."),
                    limited = _("You have reached the hourly question limit. Try again later.")}
                draw(messages[result.state] or _("CWA could not answer this question."), nil, false)
            end
        end, function(message) if current() then draw(message, nil, true) end end)
    end
    draw(_("Waiting for a reply…"))
    poll(0)
end

prompt = function(plugin, key, config, chat, mode, draft, on_submit, previous, answer)
    local dialog
    local general = not on_submit and not chat.context.book_id and not chat.context.selection and chat.context.scope ~= "notes"
    local book_scope = chat.book_scope
    local whole = book_scope and book_scope.whole or false
    local function submit()
        local question = dialog:getInputText():match("^%s*(.-)%s*$")
        if question == "" then return end
        local selected = dialog.mode
        dialog:updateModes()
        -- A disconnect between the last repaint and Enter must not submit to another source.
        if general and selected ~= dialog.mode then return end
        if general and selected ~= "auto" then
            UIManager:close(dialog)
            if selected == "notes" then return require("CWANotebook").showLibrary(plugin, true, question) end
            local catalog = require("CWACatalog")
            if selected == "external" then return catalog.searchZLibrary(plugin, question) end
            return catalog.searchLocal(plugin, question)
        end
        if not key or key ~= account(plugin) or dialog.disconnecting or not NetworkMgr:isConnected() then return end
        if #question:gsub("[\128-\191]", "") > 500 then return notify(_("Use up to 500 characters.")) end
        if book_scope then
            local boundary = whole and book_scope.last or book_scope.current
            if not boundary then return notify(_("The current section could not be verified.")) end
            if chat.rid and chat.context.through ~= boundary.index then
                chat.conversation, previous, answer = freshId(), {}, nil
            end
            book_scope.whole = whole
            chat.context.through = boundary.index
        end
        local payload = {conversation = chat.conversation, question = question}
        for k, v in pairs(chat.context) do if k ~= "scope" then payload[k] = v end end
        if chat.context.scope == "notes" then payload.sources = {"notes"} end
        UIManager:close(dialog)
        if on_submit then on_submit() end
        local history = {}
        for _, turn in ipairs(previous or {}) do history[#history+1] = turn end
        if answer then history[#history+1] = {question = chat.question, answer = answer.answer, blocks = answer.blocks, sources = answer.sources, catalog_results = answer.catalog_results, catalog_groups = answer.catalog_groups} end
        chat.question, chat.rid, chat.pending = question, freshId(), payload
        plugin.settings.reader_chats[key] = chat
        save(plugin)
        openChat(plugin, key, config, chat, history)
    end
    local buttons = {{
        {text = _("Cancel"), callback = function() UIManager:close(dialog) end},
        {id = "submit", text = general and _("Search") or _("Send"), is_enter_default = true, callback = submit},
    }}
    local last = plugin.settings.reader_chats[key]
    if general and last then
        buttons[2] = {{id = "last", text = _("Resume conversation"), callback = function()
            dialog:updateModes()
            if dialog.disconnecting or not NetworkMgr:isConnected() then return end
            UIManager:close(dialog); openChat(plugin, key, config, last)
        end}}
    end
    local description = chat.title
    if book_scope then
        local function choose(all)
            whole = all
            dialog.no_boundary = not all and not book_scope.current
            dialog:updateModes()
            for index, id in ipairs({"current", "whole"}) do
                local button = dialog.button_table:getButtonById(id)
                local active = (index == 2) == all
                local label = index == 2 and _("Whole book") or _("Through current section")
                button:setText((active and "✓ " or "") .. label, button.width)
            end
            UIManager:setDirty(dialog, "ui", dialog.dimen)
        end
        buttons[#buttons+1] = {
            {id="current", text=(not whole and book_scope.current and "✓ " or "") .. _("Through current section"), enabled=book_scope.current ~= nil,
                callback=function() choose(false) end},
            {id="whole", text=(whole and "✓ " or "") .. _("Whole book"), callback=function() choose(true) end},
        }
        description = chat.title .. " · " .. (book_scope.current and book_scope.current.title or book_scope.reason or _("The current section could not be verified."))
    end
    if chat.context.selection then
        local excerpt, more = ChatPage.excerpt(chat.context.selection, 100)
        description = table.concat({chat.context.selection_chapter or description or _("Selected passage"),
            "“" .. excerpt .. (more and "…" or "") .. "”"}, "\n")
    end
    dialog = SearchDialog:new{title = general and _("Search") or _("Reading assistant"), description = description,
        no_boundary = book_scope and not whole and not book_scope.current,
        input = draft, input_hint = general and _("Title or question") or _("Your message"), mode = mode or "auto", general_search = general,
        has_ai = key ~= nil, has_catalog = require("CWACatalog").isConfigured(plugin), buttons = buttons}
    UIManager:show(dialog); dialog:onShowKeyboard()
end

function Assistant.show(plugin, book, selection, scope, chapter)
    local key, config = account(plugin)
    if book or selection or scope == "notes" then
        if not key then return notify(_("Set your HTTPS CWA server and login first.")) end
        if not NetworkMgr:isConnected() then return notify(_("Connect to Wi-Fi to ask your library.")) end
    end
    plugin.settings.reader_chats = plugin.settings.reader_chats or {}
    local last = plugin.settings.reader_chats[key]
    local context = {scope = scope or "library", selection = selection, selection_chapter = chapter}
    if book then context.book_id, context.uuid = book.id, book.uuid end
    local chat = {conversation = freshId(), context = context, title = book and book.title}
    if selection or not book then return prompt(plugin, key, config, chat) end
    local items = {{text = _("Ask about this book"),
        callback = function() prompt(plugin, key, config, chat) end}}
    if book and not selection then
        items[#items+1] = {text = _("Discuss up to a section I finished"), callback = function()
            request(plugin, key, function() return Client.assistantSections(config, book) end, function(result)
                local sections = {}
                for _, section in ipairs(result.sections or {}) do
                    sections[#sections + 1] = {text = section.index .. " · " .. section.title, callback = function()
                        context.through, context.edition = section.index, result.edition
                        chat.title = book.title .. " · " .. section.title
                        prompt(plugin, key, config, chat)
                    end}
                end
                if #sections == 0 then return notify(_("No EPUB sections available.")) end
                list(_("Read through"), sections)
            end)
        end}
    end
    if last then
        items[#items+1] = {text = _("Resume conversation") .. " · " .. last.question,
            callback = function() openChat(plugin, key, config, last) end}
    end
    list(_("Reading assistant"), items)
end

function Assistant.fromReader(plugin)
    local book = require("CWACatalog").activeBook(plugin)
    if not book then return notify(_("This book is not linked to your CWA library.")) end
    local key, config = account(plugin)
    if not key then return notify(_("Set your HTTPS CWA server and login first.")) end
    local ui, path = plugin.ui, plugin.ui.document.file
    request(plugin, key, function() return Client.assistantSections(config, book, true) end, function(result)
        if not ui.document or ui.document.file ~= path or result.uuid ~= book.uuid then return end
        local sections = result.sections or {}
        if #sections == 0 then return notify(_("No EPUB sections available.")) end
        local hashed, checksum = pcall(require("util").partialMD5, path)
        local visit = plugin.notebook_return
        local ok, current, reason = pcall(require("CWAReaderContext").current, ui, result, hashed and checksum, book,
            visit and visit.location and visit.location.xpointer)
        current = ok and current or nil
        plugin.settings.reader_chats = plugin.settings.reader_chats or {}
        local last = plugin.settings.reader_chats[key]
        if current and last and last.book_scope and not last.book_scope.whole and last.context.uuid == book.uuid
            and last.context.edition == result.edition and last.context.through == current.index then
            return openChat(plugin, key, config, last)
        end
        prompt(plugin, key, config, {conversation=freshId(), title=book.title,
            context={book_only=true, sources={"library"}, book_id=book.id, uuid=book.uuid, edition=result.edition},
            book_scope={current=current, reason=reason, last=sections[#sections]}})
    end)
end

function Assistant.install(plugin)
    require("CWAReaderContext").install(plugin, Assistant.fromReader)
    local highlight = plugin.ui.highlight
    if not highlight or not highlight.addToHighlightDialog then return end
    highlight:addToHighlightDialog("03_cwa_reading_assistant", function(reader)
        return {text = _("Ask AI about this passage"), callback = function()
            if not reader.selected_text and reader.hold_pos then reader:highlightFromHoldPos() end
            local selection = reader.selected_text
            if not selection or type(selection.text) ~= "string" or not selection.text:find("%S") then return end
            local chapter = selection.chapter
            if not chapter and selection.pos0 and reader.getHighlightChapter then
                local anchor = reader.ui.rolling and selection.pos0 or selection.pos0.page
                if anchor then
                    local ok, title = pcall(reader.getHighlightChapter, reader, anchor)
                    if ok then chapter = title end
                end
            end
            chapter = type(chapter) == "string" and chapter:find("%S") and ChatPage.excerpt(chapter, 160) or nil
            local text = ChatPage.excerpt(selection.text, 2000)
            local book = require("CWACatalog").activeBook(plugin)
            reader:onClose()
            Assistant.show(plugin, book, text, nil, chapter)
        end}
    end)
end

function Assistant.close(plugin)
    if plugin.ui.menu then plugin.ui.menu._cwa_open_chat = nil end
    stopPolling(plugin)
    if plugin.reader_view then UIManager:close(plugin.reader_view); plugin.reader_view = nil end
    local highlight = plugin.ui.highlight
    if highlight and highlight.removeFromHighlightDialog then highlight:removeFromHighlightDialog("03_cwa_reading_assistant") end
end

return Assistant

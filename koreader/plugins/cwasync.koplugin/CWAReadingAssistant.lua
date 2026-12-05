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
        updateButton(self.button_table:getButtonById("submit"), available.auto)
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
    if not NetworkMgr:isConnected() then return end
    Trapper:wrap(function()
        local ok, completed, result, err, status = pcall(Trapper.dismissableRunInSubprocess, Trapper, task, {})
        if plugin.closed or account(plugin) ~= key then return end
        if ok and completed and result then done(result)
        elseif not ok or completed then
            notify(status == 401 and _("CWA rejected the login.") or _("Could not contact the reading assistant."))
            if failed then failed() end
        end
    end)
end

local prompt
local function showReply(plugin, key, config, chat, result)
    local viewer
    local function close() UIManager:close(viewer) end
    local buttons = {{ { text = _("Close"), callback = close },
        { text = _("Follow up"), callback = function() close(); prompt(plugin, key, config, chat) end } }}
    if #(result.sources or {}) > 0 then
        buttons[2] = {{ text = _("Sources"), callback = function()
            close()
            local items = {}
            for _, card in ipairs(result.sources) do
                local origin = ({external = "Z-Library", book = _("My library"), note = _("Highlights")})[card.kind]
                items[#items + 1] = { text = "[" .. card.number .. "] " .. card.title, mandatory = origin,
                    callback = function() require("CWACatalog").assistantSource(plugin, card, key) end }
            end
            list(_("Sources"), items)
        end }}
    end
    viewer = TextViewer:new{title = chat.question or _("Reading assistant"), text = result.answer,
        buttons_table = buttons, show_menu = false, title_multilines = true}
    UIManager:show(viewer)
end

local function fetchTurn(plugin, key, config, chat, interactive, attempt)
    if not NetworkMgr:isConnected() then
        if interactive then notify(_("Connect to Wi-Fi to ask your library.")) end
        return
    end
    local rid = chat.rid
    local function localFallback()
        if interactive and plugin.settings.reader_chats[key] == chat and chat.rid == rid
                and not chat.context.book_id and not chat.context.selection and chat.context.scope ~= "notes" then
            prompt(plugin, key, config, chat, "library", chat.question)
        end
    end
    request(plugin, key, function() return Client.assistantTurn(config, rid, chat.pending) end, function(result)
        if plugin.settings.reader_chats[key] ~= chat or rid ~= chat.rid then return end
        if result.state == "ready" then
            chat.pending = nil; save(plugin)
            if interactive then showReply(plugin, key, config, chat, result)
            else notify(_("Your reading assistant has replied. Open Last answer to read it.")) end
        elseif result.state == "working" or result.state == "busy" then
            if result.state == "working" and chat.pending then chat.pending = nil; save(plugin) end
            if interactive then notify(_("CWA is preparing an answer. You can keep reading.")) end
            if attempt < 60 and not plugin.reader_poll then
                plugin.reader_poll = function()
                    plugin.reader_poll = nil
                    if not plugin.closed and account(plugin) == key and plugin.settings.reader_chats[key] == chat and rid == chat.rid then
                        fetchTurn(plugin, key, config, chat, false, attempt + 1)
                    end
                end
                UIManager:scheduleIn(4, plugin.reader_poll)
            end
        else
            local messages = { not_configured = _("Connect the inference service in CWA to use the reading assistant."),
                missing = _("This answer has expired. Start a new question."), unavailable_book = _("This book is no longer available."),
                limited = _("You have reached the hourly question limit. Try again later.") }
            notify(messages[result.state] or _("CWA could not complete this question. Try again."))
            if result.state == "not_configured" then localFallback() end
        end
    end, localFallback)
end

prompt = function(plugin, key, config, chat, mode, draft)
    local dialog
    local general = not chat.context.book_id and not chat.context.selection and chat.context.scope ~= "notes"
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
        local payload = {conversation = chat.conversation, question = question}
        for k, v in pairs(chat.context) do if k ~= "scope" then payload[k] = v end end
        if chat.context.scope == "notes" then payload.sources = {"notes"} end
        UIManager:close(dialog)
        if plugin.reader_poll then UIManager:unschedule(plugin.reader_poll); plugin.reader_poll = nil end
        chat.question, chat.rid, chat.pending = question, freshId(), payload
        plugin.settings.reader_chats[key] = chat
        save(plugin)
        fetchTurn(plugin, key, config, chat, true, 0)
    end
    local buttons = {{
        {text = _("Cancel"), callback = function() UIManager:close(dialog) end},
        {id = "submit", text = _("Search"), is_enter_default = true, callback = submit},
    }}
    local last = plugin.settings.reader_chats[key]
    if general and last then
        buttons[2] = {{id = "last", text = _("Last answer"), callback = function()
            dialog:updateModes()
            if dialog.disconnecting or not NetworkMgr:isConnected() then return end
            UIManager:close(dialog); fetchTurn(plugin, key, config, last, true, 0)
        end}}
    end
    dialog = SearchDialog:new{title = general and _("Search") or _("Ask AI"), description = chat.title,
        input = draft, input_hint = _("Title or question"), mode = mode or "auto", general_search = general,
        has_ai = key ~= nil, has_catalog = require("CWACatalog").isConfigured(plugin), buttons = buttons}
    UIManager:show(dialog); dialog:onShowKeyboard()
end

function Assistant.show(plugin, book, selection, scope)
    local key, config = account(plugin)
    if book or selection or scope == "notes" then
        if not key then return notify(_("Set your HTTPS CWA server and login first.")) end
        if not NetworkMgr:isConnected() then return notify(_("Connect to Wi-Fi to ask your library.")) end
    end
    plugin.settings.reader_chats = plugin.settings.reader_chats or {}
    local last = plugin.settings.reader_chats[key]
    local context = {scope = scope or "library", selection = selection}
    if book then context.book_id, context.uuid = book.id, book.uuid end
    local chat = {conversation = freshId(), context = context, title = book and book.title}
    if not book and not selection then return prompt(plugin, key, config, chat) end
    local items = {{text = selection and _("Ask about this passage") or (book and _("Ask about this book") or _("New question")),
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
        items[#items+1] = {text = _("Last answer") .. " · " .. last.question,
            callback = function() fetchTurn(plugin, key, config, last, true, 0) end}
    end
    list(_("Reading assistant"), items)
end

function Assistant.install(plugin)
    local highlight = plugin.ui.highlight
    if not highlight or not highlight.addToHighlightDialog then return end
    highlight:addToHighlightDialog("90_cwa_reading_assistant", function(reader)
        return {text = _("Ask about this passage"), callback = function()
            local text = reader.selected_text and reader.selected_text.text
            if not text or text == "" then return end
            reader:onClose()
            -- Match complete UTF-8 characters without cutting a multibyte sequence.
            local chars = {}
            for ch in text:gmatch("[%z\1-\127\194-\244][\128-\191]*") do
                chars[#chars+1] = ch
                if #chars == 2000 then break end
            end
            Assistant.show(plugin, require("CWACatalog").activeBook(plugin), table.concat(chars))
        end}
    end)
end

function Assistant.close(plugin)
    if plugin.reader_poll then UIManager:unschedule(plugin.reader_poll); plugin.reader_poll = nil end
    local highlight = plugin.ui.highlight
    if highlight and highlight.removeFromHighlightDialog then highlight:removeFromHighlightDialog("90_cwa_reading_assistant") end
end

return Assistant

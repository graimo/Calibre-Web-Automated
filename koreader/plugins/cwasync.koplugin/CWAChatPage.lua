local _ = require("gettext")
local ChatPage = {}

local allowed = {}
for tag in ("p br hr strong em s del code pre ul ol li blockquote h1 h2 h3 h4 h5 h6 table thead tbody tr th td"):gmatch("%S+") do
    allowed[tag] = true
end
local kinds = {book = _("My library"), note = _("Highlights"), external = "Z-Library", passage = _("Book passage"),
    selection = _("Selected passage"), activity = _("Reading activity"), analysis = _("Library analysis")}

local function escape(text)
    return tostring(text or ""):gsub("&", "&amp;"):gsub("<", "&lt;"):gsub(">", "&gt;")
end
local function lines(text) return (escape(text):gsub("\n", "<br>")) end
local function anchor(number, label)
    return '<a style="color:#222;text-decoration:underline" href="cwa-source:' .. number .. '">' .. label .. '</a>'
end
local function markup(out, blocks, cards)
    for _, node in ipairs(blocks) do
        if type(node) == "string" then
            out[#out+1] = escape(node)
        elseif type(node) == "table" then
            if cards[node.ref] then
                out[#out+1] = anchor(node.ref, "[" .. node.ref .. "]")
            elseif allowed[node.tag] then
                out[#out+1] = "<" .. node.tag .. ">"
                if node.tag ~= "br" and node.tag ~= "hr" then
                    markup(out, node.children or {}, cards)
                    out[#out+1] = "</" .. node.tag .. ">"
                end
            end
        end
    end
end

-- Replies from earlier CWA versions and older saved searches may contain just Markdown.
local function fromMarkdown(text, cards)
    local lang, body = text:match("^%s*```(%a+)[ \t]*\r?\n(.-)\r?\n```%s*$")
    if lang and (lang:lower() == "markdown" or lang:lower() == "md") and not ("\n" .. body):find("\n```", 1, true) then
        text = body
    end
    local safe = escape(text):gsub('"', "&quot;")
    safe = ("\n" .. safe):gsub("\n&gt; ", "\n> "):sub(2)
    safe = safe:gsub("%[(%d+)%]", "&#91;%1&#93;") -- keep citations out of KOReader's link parser
    local ok, html = pcall(function() return require("apps/filemanager/lib/md")(safe) end)
    if not ok or type(html) ~= "string" then
        html = safe:gsub("%*%*(.-)%*%*", "<strong>%1</strong>"):gsub("\n", "<br>")
    end
    local out, literal, pos = {}, 0, 1
    local function appendText(part)
        out[#out+1] = part:gsub("&#91;(%d+)&#93;", function(n)
            return literal == 0 and cards[tonumber(n)] and anchor(n, "[" .. n .. "]") or "[" .. n .. "]"
        end)
    end
    while true do
        local first, last, closing, tag = html:find("<(/?)([%w]+)[^>]*>", pos)
        if not first then appendText(html:sub(pos)); break end
        appendText(html:sub(pos, first - 1))
        if allowed[tag] then
            out[#out+1] = "<" .. closing .. tag .. ">"
            if tag == "code" or tag == "pre" then literal = literal + (closing == "/" and -1 or 1) end
        end
        pos = last + 1
    end
    return table.concat(out)
end

function ChatPage.body(turn, cards)
    if type(turn.blocks) == "table" and #turn.blocks > 0 then
        local out = {}
        markup(out, turn.blocks, cards)
        return table.concat(out)
    end
    return fromMarkdown(turn.answer or "", cards)
end

function ChatPage.describe(card)
    local parts = {kinds[card.kind] or _("Source")}
    if card.chapter and card.chapter ~= "" then parts[#parts+1] = card.chapter end
    local by = card.authors or card.author
    if type(by) == "table" then by = table.concat(by, ", ") end
    if by and by ~= "" then parts[#parts+1] = by end
    return table.concat(parts, " · ")
end

function ChatPage.excerpt(text, limit)
    local chars = {}
    for ch in text:gmatch("[%z\1-\127\194-\244][\128-\191]*") do
        if #chars == limit then return table.concat(chars), true end
        chars[#chars+1] = ch
    end
    return table.concat(chars), false
end

function ChatPage.render(question, turn, context, choices)
    local cards, sources = {}, turn.sources or {}
    for _, card in ipairs(sources) do
        if type(card.number) == "number" then cards[card.number] = card end
    end
    local editions = turn.catalog_results
    if not editions then
        editions = {}
        for _, card in ipairs(sources) do
            if card.kind == "external" then editions[#editions+1] = card end
        end
    end
    for _, card in ipairs(editions) do
        if type(card.number) == "number" then cards[card.number] = card end
    end
    local out = {
        '<div style="margin:0 0 1em 12%;padding:.55em .75em;background-color:#eee;border:1px solid #888">',
        '<small><b>' .. escape(_("You")) .. '</b></small><br>' .. ChatPage.body({answer = question}, {}) .. '</div>',
        '<p style="margin:.6em 0 .4em;border-bottom:1px solid #777"><small><b>' .. escape(_("Reading assistant")) .. '</b></small></p>',
    }
    if context and context.selection then
        local preview, longer = ChatPage.excerpt(context.selection, 140)
        table.insert(out, 1, '<p style="border-left:2px solid #777;padding-left:.55em"><small><a href="cwa-quote:selection">'
            .. escape(context.selection_chapter or _("Selected passage")) .. '</a><br>' .. lines(preview)
            .. (longer and "…" or "") .. '</small></p>')
    end
    out[#out+1] = ChatPage.body(turn, cards)
    if #editions > 0 then
        out[#out+1] = '<p><small><b>' .. escape(_("Editions on Z-Library")) .. '</b></small></p>'
        local groups = turn.catalog_groups or {}
        if #groups == 0 then
            groups = {}
            for _, card in ipairs(editions) do groups[#groups+1] = {title=card.title, numbers={card.number}} end
        end
        for index, group in ipairs(groups) do
            local card = cards[(choices or {})[index]] or cards[group.numbers[1]]
            if card then
                local facts = {}
                for _, field in ipairs({"author", "format", "language", "year", "publisher", "size"}) do
                    if type(card[field]) == "string" and card[field] ~= "" then facts[#facts+1] = escape(card[field]) end
                end
                out[#out+1] = '<div style="margin:.4em 0;padding:.5em;border:1px solid #888"><b>' .. escape(card.title)
                    .. '</b><br><a href="cwa-editions:' .. index .. '"><small>Z-Library (' .. #group.numbers
                    .. ')</small></a><br><small>' .. table.concat(facts, " · ") .. '</small><br>'
                    .. anchor(card.number, escape(card.import_token and _("Download into CWA") or _("View edition"))) .. '</div>'
            end
        end
    end
    if #sources > 0 then
        out[#out+1] = '<p style="margin:1em 0 .25em;border-top:1px solid #888"><small><b>' .. escape(_("Sources")) .. ' (' .. #sources .. ')</b></small></p>'
        for _, card in ipairs(sources) do
            if cards[card.number] then
                out[#out+1] = '<p style="margin:.35em 0"><small>' .. anchor(card.number, '[' .. card.number .. '] ' .. escape(card.title))
                    .. '<br>' .. escape(ChatPage.describe(card)) .. '</small></p>'
            end
        end
    end
    return table.concat(out), cards, editions
end

return ChatPage

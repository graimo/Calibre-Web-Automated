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

function ChatPage.describe(card)
    local parts = {kinds[card.kind] or _("Source")}
    if card.chapter and card.chapter ~= "" then parts[#parts+1] = card.chapter end
    local by = card.authors or card.author
    if type(by) == "table" then by = table.concat(by, ", ") end
    if by and by ~= "" then parts[#parts+1] = by end
    return table.concat(parts, " · ")
end

function ChatPage.render(question, turn)
    local cards, sources = {}, turn.sources or {}
    for _, card in ipairs(sources) do
        if type(card.number) == "number" then cards[card.number] = card end
    end
    local out = {
        '<div style="margin:0 0 1em 12%;padding:.55em .75em;background-color:#eee;border:1px solid #888">',
        '<small><b>' .. escape(_("You")) .. '</b></small><br>' .. lines(question) .. '</div>',
        '<p style="margin:.6em 0 .4em;border-bottom:1px solid #777"><small><b>' .. escape(_("Reading assistant")) .. '</b></small></p>',
    }
    if turn.blocks then
        markup(out, turn.blocks, cards)
    else
        -- Also used for pending/error messages and servers predating formatted replies.
        out[#out+1] = lines(turn.answer):gsub("%[(%d+)%]", function(n)
            return cards[tonumber(n)] and anchor(n, "[" .. n .. "]") or "[" .. n .. "]"
        end)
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
    return table.concat(out), cards
end

return ChatPage

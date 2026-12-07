/* global crypto */
(function () {
    'use strict';
    const root = document.getElementById('reading-assistant');
    if (!root) return;
    const d = root.dataset, form = document.getElementById('reader-question');
    const input = document.getElementById('reader-input'), section = document.getElementById('reader-section');
    const buttons = Array.from(form.querySelectorAll('.reader-source')), status = document.getElementById('reader-status');
    const turns = document.getElementById('reader-turns'), send = document.getElementById('reader-send');
    const quote = document.getElementById('reader-quote');
    const key = ['cwa.reader', d.turn, d.account, d.book, d.sources].join('/') + (quote ? '/' + d.selectionKey : '');
    const token = form.elements.csrf_token.value;
    const id = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
    let chat;
    try { chat = JSON.parse(sessionStorage.getItem(key)); } catch (_) { /* Private storage may be disabled. */ }
    const newChat = () => ({conversation:id(), sources:d.sources.split(',').filter(Boolean)});
    const navigation = performance.getEntriesByType('navigation')[0];
    const submitted = Boolean(input.value.trim()) && (!chat || !navigation || navigation.type === 'navigate');
    if (submitted || !chat || !chat.conversation) chat = newChat();
    if (!Array.isArray(chat.sources)) chat.sources = newChat().sources;
    function save() { try { sessionStorage.setItem(key, JSON.stringify(chat)); } catch (_) { /* Continue in memory. */ } }
    function element(parent, tag, text) {
        const node = document.createElement(tag);
        if (text) node.textContent = text;
        parent.appendChild(node);
        return node;
    }
    function link(parent, label, url) { element(parent, 'a', label).href = url; }
    function diagnostic(message, rid) {
        return message + ' · ' + d.reference + ' ' + rid.slice(0, 12);
    }
    function updateSources() {
        for (const button of buttons) {
            const source = button.dataset.source;
            button.setAttribute('aria-pressed', String(source ? chat.sources.includes(source) : !chat.sources.length));
        }
    }
    for (const button of buttons) button.addEventListener('click', () => {
        const source = button.dataset.source;
        if (!source) chat.sources = [];
        else if (chat.sources.includes(source)) chat.sources = chat.sources.filter(s => s !== source);
        else chat.sources.push(source);
        updateSources(); save();
    });
    updateSources();
    const start = document.getElementById('reader-start');
    const semantic = new Set('p br hr strong em s del code pre ul ol li blockquote h1 h2 h3 h4 h5 h6 table thead tbody tr th td'.split(' '));
    function richText(parent, blocks, references) {
        for (const node of blocks) {
            if (typeof node === 'string') { parent.append(document.createTextNode(node)); continue; }
            if (node && references.has(node.ref)) {
                const detail = references.get(node.ref), anchor = element(parent, 'a', '[' + node.ref + ']');
                anchor.className = 'reader-ref'; anchor.href = '#' + detail.id;
                anchor.setAttribute('aria-label', detail.querySelector('summary').textContent);
                anchor.addEventListener('click', event => {
                    event.preventDefault(); detail.parentElement.open = true; detail.open = true;
                    detail.querySelector('summary').focus(); detail.scrollIntoView({block:'nearest'});
                });
            } else if (node && node.ref && node.fallback) {
                parent.append(document.createTextNode(node.fallback));
            } else if (node && semantic.has(node.tag)) {
                richText(element(parent, node.tag), node.children || [], references);
            }
        }
    }
    // Stored replies from an older server may contain only the original Markdown.
    // Keep code literal and pass text through the same DOM builder as current replies.
    function plainReply(text) {
        function inline(line) {
            const parts = [], tokens = /`([^`]+)`|\*\*(.+?)\*\*|__(.+?)__|\*([^*]+)\*|\[(\d{1,3})\]/g;
            let start = 0;
            for (const match of line.matchAll(tokens)) {
                parts.push(line.slice(start, match.index));
                if (match[5]) parts.push({ref:Number(match[5]), fallback:match[0]});
                else if (match[1]) parts.push({tag:'code', children:[match[1]]});
                else parts.push({tag:match[4] ? 'em' : 'strong', children:inline(match[2] || match[3] || match[4])});
                start = match.index + match[0].length;
            }
            parts.push(line.slice(start));
            return parts;
        }
        const blocks = [];
        text = String(text || '');
        const wrapped = text.trim().match(/^```(?:md|markdown)\s*\n([\s\S]*)\n```$/i);
        if (wrapped && !/^```/m.test(wrapped[1])) text = wrapped[1];
        let code = null, list = null;
        for (const line of text.split(/\r?\n/)) {
            if (/^\s*```/.test(line)) {
                if (code) code = null;
                else { code = []; blocks.push({tag:'pre', children:code}); }
                list = null; continue;
            }
            if (code) { code.push(line + '\n'); continue; }
            const bullet = line.match(/^\s*([-*+]|\d+\.)\s+(.*)$/);
            if (bullet) {
                const tag = /\d/.test(bullet[1]) ? 'ol' : 'ul';
                if (!list || list.tag !== tag) { list = {tag, children:[]}; blocks.push(list); }
                list.children.push({tag:'li', children:inline(bullet[2])});
            } else {
                list = null;
                const heading = line.match(/^(#{1,6})\s+(.+)$/);
                if (heading) blocks.push({tag:'h' + heading[1].length, children:inline(heading[2])});
                else if (line.trim()) blocks.push({tag:line.startsWith('> ') ? 'blockquote' : 'p', children:inline(line.replace(/^> /, ''))});
            }
        }
        return blocks;
    }
    function origin(source) {
        return ({book:turns.dataset.library, external:'Z-Library', bibliography:source.provider, note:turns.dataset.notes,
            passage:turns.dataset.passage, selection:turns.dataset.selection, activity:turns.dataset.activity,
            analysis:turns.dataset.analysis})[source.kind];
    }
    function sourceCards(parent, sources, turnId) {
        const references = new Map();
        if (!sources.length) return references;
        const shelf = element(parent, 'details'); shelf.className = 'reader-evidence';
        const summary = element(shelf, 'summary');
        element(summary, 'strong', turns.dataset.sources + ' (' + sources.length + ')');
        summary.append(document.createTextNode(' · ' + (sources[0].title || origin(sources[0]) || '')));
        for (const source of sources) {
            const details = element(shelf, 'details'); details.className = 'reader-source-detail';
            details.id = turnId + '-source-' + source.number;
            references.set(source.number, details);
            element(details, 'summary', '[' + source.number + '] ' + [source.title, source.chapter, origin(source)].filter(Boolean).join(' · '));
            if (source.detail_blocks) {
                const content = element(details, 'div'); content.className = 'reader-source-content';
                richText(content, source.detail_blocks, new Map());
            } else if (source.text) element(details, 'blockquote', source.text);
            if (source.note) element(details, 'p', source.note);
            const authors = source.authors || source.author;
            const metadata = [Array.isArray(authors) ? authors.join(', ') : authors, (source.tags || []).join(', '), source.format, source.language, source.date, (source.formats || []).join(', '), (source.languages || []).join(', ')];
            if (metadata.some(Boolean)) element(details, 'p', metadata.filter(Boolean).join(' · '));
            if (source.book_id && source.uuid) {
                link(details, d.open, d.source.replace(/0$/, String(source.book_id)) + '?uuid=' + encodeURIComponent(source.uuid));
                details.appendChild(document.createTextNode(' · '));
                link(details, d.discuss, d.bookChat + '?book=' + encodeURIComponent(source.book_id));
            }
            if (source.kind === 'activity' && source.period) link(details, source.title, d.activity + '?period=' + encodeURIComponent(source.period));

        }
        return references;
    }
    function catalogEditions(parent, editions, groups, turnId) {
        if (!editions.length) return;
        const shelf = element(parent, 'section'); shelf.className = 'reader-editions';
        element(shelf, 'h3', d.editions);
        const byNumber = new Map(editions.map(book => [book.number, book]));
        const works = groups && groups.length ? groups : editions.map(b => ({title:b.title, numbers:[b.number]}));
        for (const [index, work] of works.entries()) {
            const books = work.numbers.map(n => byNumber.get(n)).filter(Boolean);
            if (!books.length) continue;
            const tile = element(shelf, 'section'); tile.className = 'reader-edition';
            element(tile, 'h4', work.title);
            const picker = element(tile, 'details'); picker.className = 'reader-edition-picker';
            const toggle = element(picker, 'summary');
            const views = [], radios = [];
            const name = turnId + '-edition-' + index;
            const select = (book, remember) => {
                toggle.textContent = ['Z-Library', book.language, book.format].filter(Boolean).join(' · ') + ' (' + books.length + ')';
                for (let n = 0; n < books.length; n++) {
                    radios[n].checked = books[n] === book;
                    views[n].hidden = books[n] !== book;
                }
                if (remember) {
                    chat.editions = Object.assign(chat.editions || {}, {[name]:book.number}); save();
                    picker.open = false; toggle.focus();
                }
            };
            for (const book of books) {
                const choice = element(picker, 'label');
                const radio = element(choice, 'input'); radio.type = 'radio'; radio.name = name;
                radios.push(radio);
                element(choice, 'span', [book.title, book.author, book.language, book.format, book.year, book.publisher, book.size, book.isbn].filter(Boolean).join(' · '));
                radio.addEventListener('change', () => select(book, true));
                const view = element(tile, 'div'); views.push(view);
                editionDetails(view, book, work.title);
            }
            if (d.catalog) link(picker, d.moreEditions, d.catalog + '?q=' + encodeURIComponent(work.title));
            const saved = chat.editions && chat.editions[name];
            select(books.find(b => b.number === saved) || books[0], false);
        }
    }
    function editionDetails(tile, book, title) {
        if (book.title !== title) element(tile, 'strong', book.title);
        if (book.author) element(tile, 'p', book.author);
        const facts = [book.format, book.language, book.year, book.publisher, book.size, book.isbn];
        if (facts.some(Boolean)) element(tile, 'small', facts.filter(Boolean).join(' · '));
        if (book.description) {
            const detail = element(tile, 'details');
            element(detail, 'summary', d.description);
            element(detail, 'p', book.description);
        }
        if (!book.import_token) {
            const reason = ({upload_forbidden:d.uploadBlock, epub_upload_disabled:d.epubBlock})[book.import_block];
            element(tile, 'p', reason || (book.format && book.format.toLowerCase() !== 'epub' ? d.formatBlock : d.missingEdition));
            return;
        }
        const action = element(tile, 'form'); action.className = 'zlc-import';
        action.method = 'post'; action.action = d.import;
        Object.assign(action.dataset, {starting:d.starting, failure:d.importError, open:d.open});
        for (const [name, value] of Object.entries({csrf_token:token, token:book.import_token, start:'1', q:book.title})) {
            const field = element(action, 'input'); field.type = 'hidden'; field.name = name; field.value = value;
        }
        const button = element(action, 'button', d.add);
        button.setAttribute('aria-label', d.add + ' · ' + book.title);
        element(action, 'span').setAttribute('role', 'status');
    }
    function message(article, role, label) {
        const box = element(article, 'div'); box.className = 'reader-message reader-message-' + role;
        element(box, 'span', label).className = 'reader-role';
        return box;
    }
    function display(question, data, turnId) {
        const article = element(turns, 'article');
        richText(message(article, 'question', turns.dataset.you), plainReply(question), new Map());
        const answer = message(article, 'answer', turns.dataset.assistant);
        if (data) {
            const body = element(answer, 'div'); body.className = 'reader-body';
            catalogEditions(answer, data.catalog_results || (data.sources || []).filter(s => s.kind === 'external'), data.catalog_groups, turnId);
            const references = sourceCards(answer, data.sources || [], turnId);
            richText(body, data.blocks && data.blocks.length ? data.blocks : plainReply(data.answer), references);
        }
        return article;
    }
    for (const suggestion of start.querySelectorAll('button')) suggestion.addEventListener('click', () => {
        input.value = suggestion.textContent; input.focus();
    });
    async function run(rid, payload) {
        send.disabled = true;
        start.hidden = true;
        if (turns.contains(status) && status.textContent) {
            const previousStatus = element(status.parentElement, 'p', status.textContent);
            previousStatus.className = 'reader-book';
        }
        const pending = display(chat.question, null, rid);
        pending.lastChild.appendChild(status);
        status.className = ''; status.textContent = d.thinking;
        if (payload) pending.scrollIntoView({block:'nearest'});
        try {
            let body = payload;
            for (let attempt = 0; attempt < 240 && rid === chat.rid; attempt++) {
                const reply = await fetch(d.turn.replace('RID', rid), {method: body ? 'PUT' : 'GET',
                    headers: {'Content-Type':'application/json','X-CSRFToken':token}, body: body ? JSON.stringify(body) : undefined});
                if (!reply.ok) {
                    if (rid === chat.rid) status.textContent = diagnostic(d.connection + ' (HTTP ' + reply.status + ')', rid);
                    return;
                }
                const result = await reply.json();
                if (rid !== chat.rid) return;
                if (result.state === 'ready') {
                    const wasVisible = pending.getBoundingClientRect().bottom > 0 && pending.getBoundingClientRect().top < window.innerHeight;
                    form.before(status); status.className = 'sr-only'; status.textContent = d.ready;
                    if (Array.isArray(result.previous_turns)) {
                        turns.replaceChildren();
                        result.previous_turns.forEach((t, i) => display(t.question, t, rid + '-' + i));
                    } else pending.remove();
                    const latest = display(chat.question, result, rid);
                    if (wasVisible) latest.scrollIntoView({block:'start'});
                    return;
                }
                if (result.state === 'failed') {
                    status.textContent = diagnostic(result.message || d.error, result.reference || rid);
                    return;
                }
                if (result.state !== 'working' && result.state !== 'busy') {
                    if (result.state === 'unavailable_book' || result.state === 'missing') turns.replaceChildren(pending);
                    status.textContent = ({not_configured:d.config, limited:d.limit, missing:d.expired, unavailable_book:d.unavailable})[result.state] || d.error;
                    return;
                }
                if (result.state === 'working') body = null;
                await new Promise(resolve => setTimeout(resolve, 1500));
            }
            if (rid === chat.rid) status.textContent = diagnostic(d.waiting, rid);
        } catch (_) { if (rid === chat.rid) status.textContent = diagnostic(d.connection, rid); }
        finally { if (rid === chat.rid) send.disabled = false; }
    }
    let edition;
    if (section) fetch(d.sections).then(r => { if (!r.ok) throw Error(); return r.json(); }).then(result => {
        edition = result.edition;
        result.sections.forEach(s => section.add(new Option(s.index + ' · ' + s.title, s.index)));
        if (chat.edition === edition && chat.through) section.value = String(chat.through);
    }).catch(() => { section.disabled = true; });
    form.addEventListener('submit', event => {
        event.preventDefault();
        if (send.disabled || !input.value.trim()) return;
        const payload = {conversation:chat.conversation, question:input.value.trim(), sources:[...chat.sources]};
        if (d.book) Object.assign(payload, {book_id:Number(d.book),uuid:d.uuid});
        if (quote) {
            payload.selection = quote.textContent;
            if (d.selectionChapter) payload.selection_chapter = d.selectionChapter;
        }
        if (section && section.value && edition) Object.assign(payload, {through:Number(section.value), edition});
        Object.assign(chat, {rid:id(), question:payload.question, through:payload.through, edition:payload.edition});
        save(); input.value = ''; run(chat.rid, payload);
    });
    document.getElementById('reader-new').addEventListener('click', () => {
        chat = newChat(); save(); updateSources(); form.before(status); status.textContent = ''; turns.replaceChildren(); start.hidden = false; input.value = '';
        send.disabled = false; if (section) section.value = ''; input.focus();
    });
    if (submitted) form.requestSubmit();
    else if (chat.rid) { input.value = ''; run(chat.rid); }
}());

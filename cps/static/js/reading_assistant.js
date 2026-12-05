/* global crypto */
(function () {
    'use strict';
    const root = document.getElementById('reading-assistant');
    if (!root) return;
    const d = root.dataset, form = document.getElementById('reader-question');
    const input = document.getElementById('reader-input'), section = document.getElementById('reader-section');
    const buttons = Array.from(form.querySelectorAll('.reader-source')), status = document.getElementById('reader-status');
    const turns = document.getElementById('reader-turns'), send = document.getElementById('reader-send');
    const key = ['cwa.reader', d.turn, d.account, d.book, d.sources].join('/');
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
    function display(data) {
        const article = element(turns, 'article');
        turns.prepend(article);
        if (chat.question) element(article, 'h2', chat.question);
        element(article, 'p', data.answer);
        for (const source of data.sources) {
            const details = element(article, 'details');
            const origin = {book:turns.dataset.library, external:'Z-Library', note:turns.dataset.notes}[source.kind];
            element(details, 'summary', '[' + source.number + '] ' + [source.title, source.chapter, origin].filter(Boolean).join(' · '));
            if (source.text) element(details, 'blockquote', source.text);
            if (source.note) element(details, 'p', source.note);
            const metadata = [source.authors || source.author, (source.tags || []).join(', '), source.format, source.language];
            if (metadata.some(Boolean)) element(details, 'p', metadata.filter(Boolean).join(' · '));
            if (source.book_id) {
                link(details, d.open, d.source.replace(/0$/, String(source.book_id)) + '?uuid=' + encodeURIComponent(source.uuid));
                details.appendChild(document.createTextNode(' · '));
                link(details, d.discuss, d.bookChat + '?book=' + encodeURIComponent(source.book_id));
            }
            if (source.kind === 'activity') link(details, source.title, d.activity + '?period=' + encodeURIComponent(source.period));
            if (source.kind === 'external' && source.import_token) {
                const action = element(details, 'form');
                action.method = 'post'; action.action = d.import;
                for (const [name, value] of Object.entries({csrf_token: token, token: source.import_token, start: '1', q: source.title})) {
                    const field = element(action, 'input'); field.type = 'hidden'; field.name = name; field.value = value;
                }
                element(action, 'button', d.add).className = 'btn btn-default';
                action.addEventListener('submit', e => { if (!window.confirm(d.confirm)) e.preventDefault(); });
            }
        }
    }
    async function run(rid, payload) {
        send.disabled = true;
        status.textContent = d.thinking;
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
                if (result.state === 'ready') { display(result); status.textContent = ''; return; }
                if (result.state === 'failed') {
                    status.textContent = diagnostic(result.message || d.error, result.reference || rid);
                    return;
                }
                if (result.state !== 'working' && result.state !== 'busy') {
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
        if (section && section.value && edition) Object.assign(payload, {through:Number(section.value), edition});
        Object.assign(chat, {rid:id(), question:payload.question, through:payload.through, edition:payload.edition});
        save(); input.value = ''; run(chat.rid, payload);
    });
    document.getElementById('reader-new').addEventListener('click', () => {
        chat = newChat(); save(); updateSources(); turns.replaceChildren(); status.textContent = ''; input.value = '';
        send.disabled = false; if (section) section.value = ''; input.focus();
    });
    if (submitted) form.requestSubmit();
    else if (chat.rid) { input.value = ''; run(chat.rid); }
}());

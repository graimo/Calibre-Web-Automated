# SPDX-License-Identifier: GPL-3.0-or-later
"""Resolve public reading suggestions into editions the reader can actually open."""
import re
import unicodedata

from babel import Locale

from . import isoLanguages, notebook_semantic, zlibrary_catalog

MAX_BOOKS = 3
CATALOG_PROBLEMS = {
    "not_configured": "The Z-Library connection has not been set up in CWA. An administrator can connect it in settings.",
    "provider_sign_in": "Z-Library refused the saved sign-in. Reconnect the account in CWA settings.",
    "provider_limit": "Z-Library is limiting searches. Try again later.",
}


def catalog_problem(error):
    return CATALOG_PROBLEMS.get(error.code, "Z-Library did not return a usable response this time. Try again later.")


def _key(text):
    folded = unicodedata.normalize('NFKD', text.casefold())
    return ' '.join(re.findall(r'[^\W_]+', ''.join(c for c in folded if not unicodedata.combining(c))))


def _candidates(items):
    result, seen = [], set()
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        title, author = item.get('title'), item.get('author')
        if not all(isinstance(s, str) and s.isprintable() and s.strip() for s in (title, author)):
            continue
        if len(title) > 150 or len(author) > 90 or len(title) + len(author) >= 200:
            continue
        key = (_key(title), _key(author))
        if all(key) and key not in seen:
            result.append(dict(title=title.strip(), author=author.strip()))
            seen.add(key)
        if len(result) == MAX_BOOKS:
            break
    return result


def matches(book, edition):
    # Some catalogs append a subtitle or list the family name first.
    title = edition.get('title', '')
    titles = (title, re.split(r'\s*:\s*|\s+[-–—]\s+', title, maxsplit=1)[0])
    authors = _key(edition.get('authors') or edition.get('author') or '').split()
    return any(_key(book['title']) == _key(t) for t in titles) and set(_key(book['author']).split()).issubset(authors)


def asks_for_books(question):
    requests_books = (re.search(r"\b(?:consigli\w*|sugger\w*|propon\w*|propor\w*|raccomand\w*|recommend\w*|suggest\w*)\b", question, re.I)
                      and re.search(r"\b(?:libr[io]|romanz[io]|lettur[ae]|book[s]?|novel[s]?|read)\b", question, re.I))
    asks_what_to_read = re.search(r"\b(?:cosa|che libro) (?:posso |dovrei )?leggere\b|what should i read", question, re.I)
    return bool(requests_books or asks_what_to_read)


def needs_shortlist(question, answer, cards):
    # A prose-only model can skip structured output. Recover suggestions without forwarding
    # any part of its answer, including apparent titles, to the public catalog.
    proposes_title = re.search(r"\b(?:ti consiglio|ti suggerisco|i recommend|i suggest)\b[^\n]{0,80}\*\*", answer, re.I)
    if not (asks_for_books(question) or proposes_title):
        return False
    known = {_key(c['title']) for c in cards if c.get('kind') in ('book', 'external', 'bibliography') and c.get('title')}
    has_reference = any(0 < int(i) <= len(cards) and cards[int(i) - 1].get('kind') in ('book', 'external', 'bibliography')
                        for i in re.findall(r'\[(\d{1,3})\]', answer))
    return not has_reference or any(_key(t) not in known for t in re.findall(r'\*\*([^*\n]{1,150})\*\*', answer))


def shortlist(question, proposed, bibliography, private_context):
    books = _candidates(proposed)

    def grounded(book):
        return ((book['title'].casefold() in question.casefold() and book['author'].casefold() in question.casefold())
                or any(book['title'].casefold() == item['title'].casefold()
                       and book['author'].casefold() == (item.get('authors') or item.get('author') or '').casefold()
                       for item in bibliography))

    # The main model may have seen notes, EPUB passages or private conversation history.
    # Only a clean context may invent public names to send to another service.
    if books and (not private_context or all(grounded(b) for b in books)):
        return books
    packet = dict(question=question, focus=dict(catalog_shortlist=True, titles=bibliography[-16:]),
                  history=[], lookups=[], evidence=[], external=True, finish=False)
    reply = notebook_semantic.gateway_request('/reader/step', packet, 42)
    args = reply.get('arguments') or {}
    clean = _candidates(args.get('recommendations')) if reply.get('tool') == 'answer' and isinstance(args, dict) else []
    verified = []
    for book in books:
        match = book if grounded(book) else next((item for item in clean if matches(book, item)), None)
        if match:
            verified.append(match)
    if books and not asks_for_books(question):
        return verified
    # For open-ended discovery the clean shortlist may supply fresh alternatives.
    # A title present only as background must not replace a proposed book.
    background = {_key(item['title']) for item in bibliography}
    return _candidates(verified + [b for b in clean if _key(b['title']) not in background])


def preferred_language(user):
    code = (user.default_language or 'all').lower()
    if code == 'all':
        code = re.split('[-_]', user.locale or 'en')[0].lower()
    english = Locale('en')
    return (english.languages.get(code) or isoLanguages.get_language_names(english).get(code) or code).casefold()


def language_name(value):
    language = (value or '').casefold()
    if len(language) in (2, 3):
        english = Locale('en')
        language = (english.languages.get(language) or isoLanguages.get_language_names(english).get(language) or language).casefold()
    return language


def allowed_local_edition(card, filters):
    if filters.get("strict_language") and filters["language"] not in map(language_name, card.get("languages", ())):
        return False
    return not filters.get("strict_format") or filters["format"] in {fmt.lower() for fmt in card.get("formats", ())}


def _edition_rank(user, card):
    return (not card.get('import_token'), language_name(card.get('language')) != preferred_language(user),
            (card.get('format') or '').lower() not in zlibrary_catalog.DEFAULT_FORMATS)


def group_editions(user, catalog, works):
    groups = {}
    for card in catalog:
        work = next((w for w in works if matches(w, card)), card)
        key = (_key(work['title']), _key(work.get('author') or ''))
        groups.setdefault(key, (work['title'], []))[1].append(card)
    return [dict(title=title, numbers=[c['number'] for c in sorted(choices, key=lambda c: _edition_rank(user, c))])
            for title, choices in groups.values()]


def resolve(tools, books, cards, check_library, trace_ref, extra_editions, new_only=False, filters=None,
            reuse_external=True):
    """Check Z-Library for each suggestion, retaining any local copy and verified editions."""
    results = []
    filters = filters or {}
    service_problem = None
    for book in books:
        local = tools.exact_title(book['title']) if check_library else []
        hits = [c for c in local if matches(book, c)]
        if hits and new_only:
            continue
        hits = [c for c in hits if allowed_local_edition(c, filters)]
        owned = hits[:1]
        external = [c for c in cards if reuse_external and c['kind'] == 'external' and matches(book, c) and not filters]
        problem = service_problem
        if not external and not problem:
            try:
                external = tools.external(book['title'] + ' ' + book['author'], work=book, **filters)
            except zlibrary_catalog.CatalogError as error:
                problem = catalog_problem(error)
                zlibrary_catalog.log_search_failure(error, trace_ref)
                if error.code in CATALOG_PROBLEMS:
                    service_problem = problem
        outcome = 'Matching Z-Library editions.' if external else problem or 'No matching edition found.'
        if owned:
            outcome = 'In the CWA library. ' + outcome
        external.sort(key=lambda c: _edition_rank(tools.user, c))
        extra_editions.extend(external[2:])
        hits = owned + external[:2]
        numbers = []
        for card in hits:
            if card not in cards:
                cards.append(card)
            numbers.append(cards.index(card) + 1)
        results.append(dict(**book, outcome=outcome, numbers=numbers))
    return results

# SPDX-License-Identifier: GPL-3.0-or-later
"""Portable reading-assistant markup for the browser and KOReader's e-ink renderer."""
import json
import re
from datetime import timedelta

import markdown2
from bs4 import BeautifulSoup, Comment, NavigableString
from flask_babel import gettext as _


# Only semantic elements cross the API. URLs, images and HTML attributes never do.
TAGS = frozenset('p br hr strong em s del code pre ul ol li blockquote h1 h2 h3 h4 h5 h6 table thead tbody tr th td'.split())
REFERENCE = re.compile(r'(\[\d{1,3}\])')


def answer_blocks(text, sources):
    numbers = {card['number'] for card in sources}

    def children(parent, literal=False, depth=0):
        result = []
        for node in parent.children:
            if isinstance(node, Comment):
                continue
            if isinstance(node, NavigableString):
                parts = [str(node)] if literal else REFERENCE.split(str(node))
                for part in filter(None, parts):
                    if not literal and REFERENCE.fullmatch(part) and int(part[1:-1]) in numbers:
                        result.append({'ref': int(part[1:-1])})
                    else:
                        result.append(part)
            elif node.name == 'img':
                result.append(node.get('alt', ''))
            elif depth >= 24:
                result.append(node.get_text())
            else:
                content = children(node, literal or node.name in ('pre', 'code'), depth + 1)
                if node.name in TAGS:
                    result.append({'tag': node.name, 'children': content})
                else:
                    result.extend(content)
        return result

    # Some models wrap the complete reply in a Markdown-language fence for transport.
    wrapper = re.fullmatch(r"```(?:markdown|md)[ \t]*\n(.*)\n```", text.strip(), re.I | re.S)
    if wrapper and not re.search(r"^```", wrapper[1], re.M):
        text = wrapper[1]
    try:
        html = markdown2.markdown(text, safe_mode='escape', extras=['fenced-code-blocks', 'tables', 'strike'])
        return children(BeautifulSoup(html, 'html.parser'))
    except RecursionError:
        return [text]


def source_for_reader(card, rich):
    """Present query evidence to a reader. Never interpret a passage or a SQL value as markup."""
    if card.get('kind') != 'analysis':
        return card
    data = card
    if 'rows' not in data and isinstance(card.get('text'), str):
        # Conversations saved before structured query results stored a serialized table in text.
        try:
            data = json.loads(card['text'])
        except ValueError:
            data = None
    blocks, plain = [], []

    def line(tag, text, label=None):
        children = [dict(tag='strong', children=[label]), ' · ', text] if label else [text]
        blocks.append(dict(tag=tag, children=children))
        plain.append(f'{label} · {text}' if label else text)

    columns = data.get('columns') if isinstance(data, dict) else None
    rows = data.get('rows') if isinstance(data, dict) else None
    if isinstance(columns, list) and isinstance(rows, list):
        for row in rows:
            if not isinstance(row, list):
                continue
            cells = [(str(name), str(value)) for name, value in zip(columns, row) if value is not None and value != '']
            # Keep arbitrary SELECT aliases and aggregates in their original order after the excerpt.
            fields = {name.casefold(): value for name, value in cells}
            if plain:
                plain.append('')
                blocks.append(dict(tag='hr'))
            if fields.get('title'):
                line('h4', fields['title'])
            byline = [fields.get('authors') or fields.get('author'), fields.get('chapter')]
            if any(byline):
                line('p', ' · '.join(filter(None, byline)))
            for name in ('passage', 'text', 'note'):
                if fields.get(name):
                    line('p' if name == 'note' else 'blockquote', fields[name], _('Note') if name == 'note' else None)
            for name, value in cells:
                key = name.casefold()
                if key in ('title', 'author', 'authors', 'chapter', 'passage', 'text', 'note'):
                    continue
                if key in ('id', 'book_id', 'edition_ref') and any(fields.get(k) for k in ('title', 'passage', 'note')):
                    continue
                if key in ('count(*)', 'count(1)', 'count', 'n'):
                    label = _('Count')
                elif key in ('sum(seconds)', 'seconds', 'total_seconds') and value.isdecimal() and len(value) < 13:
                    label, value = _('Reading time'), str(timedelta(seconds=int(value)))
                else:
                    label = _(name.replace('_', ' ').strip().capitalize())
                line('p', value, label)
        if not rows:
            line('p', _('No matching results.'))
        elif data.get('more'):
            line('p', _('Showing the first results.'))
    if not plain:
        line('p', _('Source details are unavailable for this earlier reply.'))
    title = card.get('title')
    if not title or title == 'Library search results':
        title = _('Library search results')
    result = dict(number=card['number'], kind='analysis', title=title, text='\n'.join(plain))
    if rich:
        result['detail_blocks'] = blocks
    return result

# SPDX-License-Identifier: GPL-3.0-or-later
"""Portable reading-assistant markup for the browser and KOReader's e-ink renderer."""
import re

import markdown2
from bs4 import BeautifulSoup, Comment, NavigableString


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

    try:
        html = markdown2.markdown(text, safe_mode='escape', extras=['fenced-code-blocks', 'tables', 'strike'])
        return children(BeautifulSoup(html, 'html.parser'))
    except RecursionError:
        return [text]

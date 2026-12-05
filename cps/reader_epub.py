# SPDX-License-Identifier: GPL-3.0-or-later
"""Bounded, read-only extraction from the spine of a local EPUB selected by the reader."""

from hashlib import sha256
from itertools import groupby
from pathlib import Path
from posixpath import dirname, join, normpath
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZipFile

from lxml import etree


class Unavailable(ValueError):
    pass


def local_path(root, book_dir, name):
    if not name or Path(name).name != name:
        raise Unavailable("Invalid EPUB location")
    relative = Path(book_dir) / (name + ".epub")
    path = Path(root).resolve() / relative
    if relative.is_absolute() or ".." in relative.parts or path.resolve() != path:
        raise Unavailable("Invalid EPUB location")
    return path


def edition_stamp(path):
    stat = path.stat()
    return sha256(f"{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}".encode()).hexdigest()[:32]


def _member(base, href):
    ref = urlsplit(href)
    path = normpath(join(dirname(base), unquote(ref.path)))
    if ref.scheme or ref.netloc or path.startswith(("/", "../")) or path == ".." or "\\" in path:
        raise Unavailable("Invalid EPUB reference")
    return path


def _xml(archive, name, budget):
    info = archive.getinfo(name)
    if info.file_size > min(1024 * 1024, budget[0]):
        raise Unavailable("EPUB section exceeds reading limit")
    budget[0] -= info.file_size
    parser = etree.XMLParser(no_network=True, resolve_entities=False, load_dtd=False, recover=False)
    return etree.fromstring(archive.read(info), parser=parser)


def _spine(archive, budget):
    root = _xml(archive, "META-INF/container.xml", budget)
    path = _member("", root.xpath('string(//*[local-name()="rootfile"]/@full-path)'))
    package = _xml(archive, path, budget)
    items = {n.get("id"): n for n in package.xpath('//*[local-name()="manifest"]/*')}
    labels = {}
    nav = next((n for n in items.values() if "nav" in n.get("properties", "").split()), None)
    ncx = next((n for n in items.values() if n.get("media-type") == "application/x-dtbncx+xml"), None)
    if nav is not None or ncx is not None:
        index = nav if nav is not None else ncx
        filename = _member(path, index.get("href", ""))
        doc = _xml(archive, filename, budget)
        if nav is not None:
            navs = doc.xpath('//*[local-name()="nav"]')
            toc = next(
                (n for n in navs if "toc" in n.get("{http://www.idpf.org/2007/ops}type", "").split()), None
            )
            links = toc.xpath('.//*[local-name()="a"]') if toc is not None else []
            pairs = [(n.get("href"), "".join(n.itertext())) for n in links]
        else:
            pairs = [
                (
                    n.xpath('string(./*[local-name()="content"]/@src)'),
                    n.xpath('string(./*[local-name()="navLabel"])'),
                )
                for n in doc.xpath('//*[local-name()="navPoint"]')
            ]
        for href, label in pairs:
            if href and label.strip():
                try:
                    member = _member(filename, href) if urlsplit(href).path else filename
                    fragment = unquote(urlsplit(href).fragment)
                    labels.setdefault(member, {}).setdefault(fragment, " ".join(label.split())[:140])
                except Unavailable:
                    continue
    sections = []
    for ref in package.xpath('//*[local-name()="spine"]/*[local-name()="itemref"]'):
        item = items.get(ref.get("idref"))
        if item is None or item.get("media-type") not in ("application/xhtml+xml", "text/html"):
            continue
        member = _member(path, item.get("href", ""))
        entries = list(labels.get(member, {"": Path(member).stem}).items())
        for index, (start, title) in enumerate(entries):
            stop = entries[index + 1][0] if index + 1 < len(entries) else None
            sections.append((member, title, start, stop))
    return sections


def _text_positions(node):
    # An anchor may occur inside a paragraph. Text following its start tag is
    # already part of the next chapter, even when it shares the same XHTML file.
    body = next(iter(node.xpath('descendant-or-self::*[local-name()="body"]')), node)
    for hidden in body.xpath('.//*[local-name()="script" or local-name()="style"]'):
        hidden.getparent().remove(hidden)
    pieces = []
    positions = {"": 0}
    blocks = {"p", "div", "h1", "h2", "h3", "h4", "li", "blockquote", "section", "br"}
    for event, el in etree.iterwalk(body, events=("start", "end")):
        if not isinstance(el.tag, str):
            continue
        if event == "start":
            for attr in ("id", "{http://www.w3.org/XML/1998/namespace}id", "name"):
                anchor = el.get(attr)
                if anchor:
                    positions[anchor] = len(pieces) if anchor not in positions else -1
        if etree.QName(el).localname in blocks:
            pieces.append("\n")
        text = el.text if event == "start" else el.tail
        if text:
            pieces.append(" ".join(text.split()) + " ")
    return pieces, positions


def read(path, through=None, terms=()):
    """`through` is a one-based section that the reader explicitly marked as completed."""
    try:
        if path.stat().st_size > 128 * 1024 * 1024:
            raise Unavailable("EPUB exceeds reading limit")
        with ZipFile(path) as archive:
            budget = [16 * 1024 * 1024]
            sections = _spine(archive, budget)
            if len(sections) > 1500:
                raise Unavailable("Too many EPUB sections")
            if through is None:
                return [dict(index=i, title=title) for i, (_, title, _, _) in enumerate(sections, 1)]
            if not 1 <= through <= len(sections):
                raise Unavailable("Unknown EPUB section")
            matches = []
            for i, title, section_text in _section_texts(archive, budget, sections[:through]):
                for paragraph in section_text.splitlines():
                    text = " ".join(paragraph.split())[:1400]
                    if text:
                        score = sum(word in text.casefold() for word in terms)
                        matches.append((score, i, title, text))
                matches.sort(key=lambda row: (row[0], row[1]), reverse=True)
                del matches[5:]
            return [dict(section=i, chapter=title, text=text) for _, i, title, text in matches]
    except (OSError, BadZipFile, KeyError, RuntimeError, etree.XMLSyntaxError, ValueError) as exc:
        raise Unavailable("EPUB sections unavailable") from exc


def _section_texts(archive, budget, sections):
    numbered = enumerate(sections, 1)
    for filename, group in groupby(numbered, key=lambda pair: pair[1][0]):
        pieces, positions = _text_positions(_xml(archive, filename, budget))
        for offset, (i, (_, title, start, stop)) in enumerate(group):
            begin = positions.get(start, -1)
            end = positions.get(stop, -1) if stop is not None else len(pieces)
            if begin < 0 or end < begin:
                raise Unavailable("Cannot verify chapter boundary")
            # Front matter before the first TOC anchor belongs to the first section.
            yield i, title, "".join(pieces[begin if offset else 0:end])


def passages_for_index(path):
    """Stream bounded chunks in reading order, preserving section boundaries and long paragraphs."""
    try:
        if path.stat().st_size > 128 * 1024 * 1024:
            raise Unavailable("EPUB exceeds reading limit")
        with ZipFile(path) as archive:
            budget = [128 * 1024 * 1024]
            sections = _spine(archive, budget)
            if not sections or len(sections) > 1500:
                raise Unavailable("Invalid EPUB spine")
            for section, title, text in _section_texts(archive, budget, sections):
                text = " ".join(text.split())
                start = 0
                while start < len(text):
                    end = min(start + 2200, len(text))
                    if end < len(text):
                        space = text.rfind(" ", start + 1400, end + 1)
                        if space >= 0:
                            end = space
                    yield section, title, text[start:end]
                    if end == len(text):
                        break
                    # Keep sentence context across neighboring chunks without crossing a section.
                    overlap = text.find(" ", end - 320, end)
                    start = overlap + 1 if overlap >= 0 else end
    except (OSError, BadZipFile, KeyError, RuntimeError, etree.XMLSyntaxError, ValueError) as exc:
        raise Unavailable("EPUB cannot be indexed") from exc

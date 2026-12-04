# SPDX-License-Identifier: GPL-3.0-or-later

import re
import unicodedata
from itertools import islice

from flask import Blueprint, Response, abort, redirect, request, stream_with_context, url_for
from flask_babel import gettext as _
from sqlalchemy import or_
from sqlalchemy.dialects.sqlite import insert

from . import reading_activity, ub
from .cw_login import current_user, login_required
from .render_template import render_title_template


notebook = Blueprint("reading_notebook", __name__)
MAX_BATCH = 50
MAX_BODY = 2 * 1024 * 1024
DEVICE_PAGE_SIZE = 12
PAGE_SIZE = 30
HEX_ID = re.compile(r"[a-f0-9]{32}\Z")
DATE = re.compile(r"(?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})?\Z")


def valid_id(value):
    return isinstance(value, str) and HEX_ID.fullmatch(value) is not None


def _text(value, limit):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ValueError("Invalid text field")
    value.encode("utf-8")
    return value


def _position(value):
    if type(value) is int and 0 < value <= 1_000_000:
        return value
    value = _text(value, 4096)
    if not value.startswith("/") or any(ord(char) < 32 for char in value):
        raise ValueError("Invalid position")
    return value


def _fold(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _entry(raw, user_id, document, title, authors):
    if not isinstance(raw, dict) or not valid_id(raw.get("key")):
        raise ValueError("Invalid annotation")
    data = {
        name: _text(raw.get(name, ""), limit)
        for name, limit in (
            ("text", 65536), ("note", 65536), ("chapter", 1024), ("datetime", 19),
            ("datetime_updated", 19), ("drawer", 64), ("color", 64), ("note_format", 16),
        )
    }
    if not (data["text"].strip() or data["note"].strip()):
        raise ValueError("Empty annotation")
    if not DATE.fullmatch(data["datetime"]) or not DATE.fullmatch(data["datetime_updated"]):
        raise ValueError("Invalid annotation date")
    data["page"] = _position(raw.get("page"))
    # Keep numeric page locations for paged books. Native ranges can be restored
    # when the client has a matching reflowable document.
    if isinstance(data["page"], str) and isinstance(raw.get("pos1"), str):
        data["pos1"] = _position(raw["pos1"])
    return dict(
        user_id=user_id, document=document, annotation_key=raw["key"],
        title=title, authors=authors, annotation=data, favorite=False,
        modified_at=data["datetime_updated"] or data["datetime"],
        search_text=_fold("\n".join((title, authors, data["chapter"], data["text"], data["note"]))),
    )


def save_annotations(user_id, payload):
    if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1:
        raise ValueError("Invalid notebook payload")
    document, entries = payload.get("document"), payload.get("entries")
    if not valid_id(document) or not isinstance(entries, list) or not 0 < len(entries) <= MAX_BATCH:
        raise ValueError("Invalid document or batch")
    title = _text(payload.get("title"), 512)
    authors = _text(payload.get("authors", ""), 512)
    if not title.strip():
        raise ValueError("A title is required")
    rows = [_entry(raw, user_id, document, title, authors) for raw in entries]
    table = ub.ReadingNotebookEntry.__table__
    statement = insert(table)
    ub.session.execute(statement.on_conflict_do_update(
        index_elements=["user_id", "document", "annotation_key"],
        set_={field: statement.excluded[field] for field in (
            "title", "authors", "annotation", "search_text", "modified_at",
        )},
        where=statement.excluded.modified_at >= table.c.modified_at,
    ), rows)
    ub.session.commit()
    return len(rows)


def device_entries(user_id, document, after):
    rows = _entries(user_id).filter_by(document=document).filter(
        ub.ReadingNotebookEntry.id > after
    ).order_by(ub.ReadingNotebookEntry.id).limit(DEVICE_PAGE_SIZE + 1).all()
    return {
        "version": 1,
        "entries": [dict(row.annotation, key=row.annotation_key) for row in rows[:DEVICE_PAGE_SIZE]],
        "next": rows[DEVICE_PAGE_SIZE - 1].id if len(rows) > DEVICE_PAGE_SIZE else None,
    }


MAX_SHARED_HIGHLIGHTS = 1000
SHARED_PAGE = 40
MAX_SHARED_BODY = 4 * 1024 * 1024


def _shared_book(user_id, document):
    from . import calibre_db, db, owner_library

    calibre_db.ensure_session()
    books = (calibre_db.session.query(db.Books).enable_eagerloads(False)
             .join(db.BookFormatChecksum, db.BookFormatChecksum.book == db.Books.id)
             .filter(calibre_db.common_filters(), db.BookFormatChecksum.checksum == document,
                     db.BookFormatChecksum.format == "EPUB", db.Books.data.any(db.Data.format == "EPUB"))
             .distinct().limit(2).all())
    if len(books) != 1:
        return None, set()
    book = books[0]
    owners = set(owner_library.get_book_owner_ids(book))
    if user_id not in owners:
        return None, set()
    grants = (ub.session.query(ub.OwnerGrant.user_id, ub.OwnerGrant.granted_by_user_id)
              .filter(ub.OwnerGrant.book_id == book.id, ub.OwnerGrant.source == ub.OwnerGrant.SOURCE_SHARE,
                      or_(ub.OwnerGrant.user_id == user_id, ub.OwnerGrant.granted_by_user_id == user_id)))
    peers = {giver if reader == user_id else reader for reader, giver in grants}
    return book, (peers & owners) - {user_id}


def _shared_entries(payload):
    entries = payload.get("entries")
    if not isinstance(entries, list) or len(entries) > MAX_SHARED_HIGHLIGHTS:
        raise ValueError("Invalid shared highlights")
    result = []
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError("Invalid shared highlight")
        start, end = _position(item.get("start")), _position(item.get("end"))
        text = _text(item.get("text"), 4096)
        if not isinstance(start, str) or not isinstance(end, str) or not text.strip():
            raise ValueError("Invalid shared highlight range")
        result.append({"start": start, "end": end, "text": text})
    return result


def shared_highlights(user_id, document, after=0, change=None):
    book, peers = _shared_book(user_id, document)
    if book is None:
        return None
    share = ub.SharedReadingHighlights
    if change is not None:
        action = change.get("action")
        if action == "revoke":
            ub.session.query(share).filter_by(book_uuid=book.uuid, user_id=user_id).delete()
            ub.session.commit()
            return {"version": 1, "published": False}
        if not peers:
            return None
        values = {"document": document, "highlights": _shared_entries(change)}
        if action == "publish":
            statement = insert(share).values(book_uuid=book.uuid, user_id=user_id, **values)
            ub.session.execute(statement.on_conflict_do_update(
                index_elements=["book_uuid", "user_id"], set_=values))
            published = True
        elif action == "update":
            # Updating an old device cannot re-enable sharing after revocation.
            published = bool(ub.session.query(share).filter_by(
                book_uuid=book.uuid, user_id=user_id, document=document).update(values))
        else:
            raise ValueError("Invalid sharing action")
        ub.session.commit()
        return {"version": 1, "published": published}

    if not peers:
        return None
    sources = (ub.session.query(share, ub.User).join(ub.User, ub.User.id == share.user_id)
               .filter(share.book_uuid == book.uuid, share.document == document, share.user_id.in_(peers))
               .order_by(share.user_id).yield_per(2))
    entries = (dict(entry, shared_by=author.name)
               for snapshot, author in sources if not author.role_anonymous() for entry in snapshot.highlights)
    page = list(islice(entries, after, after + SHARED_PAGE + 1))
    return {"version": 1, "entries": page[:SHARED_PAGE],
            "next": after + SHARED_PAGE if len(page) > SHARED_PAGE else None}


def _entries(user_id):
    return ub.session.query(ub.ReadingNotebookEntry).filter_by(user_id=user_id)


def _filters():
    terms = {"q": request.args.get("q", "").strip()[:250]}
    if request.args.get("favorites") == "1":
        terms["favorites"] = "1"
    document = request.args.get("document", "")
    if valid_id(document):
        terms["document"] = document
    return terms


def _results(terms):
    query = _entries(current_user.id)
    if terms["q"]:
        query = query.filter(ub.ReadingNotebookEntry.search_text.contains(_fold(terms["q"]), autoescape=True))
    if "favorites" in terms:
        query = query.filter_by(favorite=True)
    if "document" in terms:
        query = query.filter_by(document=terms["document"])
    return query.order_by(ub.ReadingNotebookEntry.modified_at.desc(), ub.ReadingNotebookEntry.id.desc())


@notebook.after_request
def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


@notebook.get("/reading-notebook")
@login_required
def index():
    terms = _filters()
    page = min(100000, max(1, request.args.get("page", 1, type=int)))
    entries = _results(terms).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1).all()
    return render_title_template(
        "reading_notebook.html", title=_("Reading Notebook"), page="reading-notebook",
        entries=entries[:PAGE_SIZE], filters=terms, current_page=page, has_next=len(entries) > PAGE_SIZE,
    )


@notebook.get("/reading-activity")
@login_required
def activity():
    period = request.args.get("period", "month")
    if period not in {"month", "year", "all"}:
        period = "month"
    day_page = min(100000, max(1, request.args.get("day_page", 1, type=int)))
    book_page = min(100000, max(1, request.args.get("book_page", 1, type=int)))
    report = reading_activity.activity(current_user.id, period, day_page, book_page)
    return render_title_template(
        "reading_activity.html", title=_("My Reading"), page="reading-activity",
        report=report, period=period, day_page=day_page, book_page=book_page,
    )


@notebook.post("/reading-notebook/<int:entry_id>/favorite")
@login_required
def favorite(entry_id):
    entry = _entries(current_user.id).filter_by(id=entry_id).first()
    if entry is None:
        abort(404)
    entry.favorite = request.form.get("favorite") == "1"
    ub.session.commit()
    return redirect(url_for("reading_notebook.index", **_filters(),
                            page=request.args.get("page", 1, type=int)), code=303)


def _markdown(text):
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|><&~=])", r"\\\1", text)


@notebook.get("/reading-notebook/export.md")
@login_required
def export():
    def stream():
        yield "# " + _("Reading Notebook") + "\n"
        for row in _results(_filters()).yield_per(100):
            heading = " · ".join(part for part in (row.title, row.authors, row.annotation["chapter"]) if part)
            yield "\n## " + _markdown(" ".join(heading.splitlines())) + "\n\n"
            for line in row.annotation["text"].splitlines():
                yield "> " + _markdown(line) + "\n"
            if row.annotation["note"]:
                yield "\n" + "\n".join("> " + _markdown(line) for line in row.annotation["note"].splitlines()) + "\n"

    return Response(stream_with_context(stream()), mimetype="text/markdown", headers={
        "Content-Disposition": 'attachment; filename="reading-notebook.md"',
    })

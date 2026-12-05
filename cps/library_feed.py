# -*- coding: utf-8 -*-
# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Per-user library listing for sync clients (the KOReader cwasync plugin).

Lists every book the authenticated user can see, using the same visibility rules
as the web UI (cps.db.common_filters: owner isolation including books shared with
the user, tag/language restrictions; archived books excluded), together with what
a client needs to mirror the library on a device: download path, file checksums
(latest and previous), "owned since" / "shared by" provenance, the user's shelves
and their read status.

The caller must make the user the request's current user (g.flask_httpauth_user)
before calling build_library_payload, so common_filters applies to them.
"""

from datetime import datetime, timezone

from . import logger
from .constants import ZLIBRARY_PENDING_IDENTIFIER

log = logger.create()

FEED_VERSION = 1
MAX_PREVIOUS_CHECKSUMS = 5
_CHUNK = 500  # stay well below SQLite's bound-parameter limit

# ub.ReadBook.STATUS_* -> stable names for clients
READ_STATUS_NAMES = {0: "unread", 1: "finished", 2: "in_progress"}


def iso_utc(value):
    """ISO-8601 UTC string ("...Z") for a datetime; naive values are taken as UTC."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def group_checksums(rows, max_previous=MAX_PREVIOUS_CHECKSUMS):
    """Group checksum rows into latest + previous per (book, format).

    ``rows`` are (book_id, format, checksum) tuples ordered newest first. Previous
    checksums let a client recognise a file it downloaded before CWA rewrote it
    (e.g. after a metadata edit).
    """
    grouped = {}
    for book_id, fmt, checksum in rows:
        key = (int(book_id), str(fmt).upper())
        entry = grouped.get(key)
        if entry is None:
            grouped[key] = {"latest": checksum, "previous": []}
        elif (checksum != entry["latest"] and checksum not in entry["previous"]
              and len(entry["previous"]) < max_previous):
            entry["previous"].append(checksum)
    return grouped


def serialize_book(book, formats, ctx, download_url):
    """Build one library entry from a Books row and prefetched lookups in ``ctx``."""
    entry_formats = []
    for data in getattr(book, "data", None) or []:
        fmt = str(data.format).upper()
        if formats is not None and fmt not in formats:
            continue
        sums = ctx["checksums"].get((book.id, fmt), {})
        entry_formats.append({
            "format": fmt,
            "size": data.uncompressed_size,
            "url": download_url(book.id, fmt),
            "checksum": sums.get("latest"),
            "previous_checksums": list(sums.get("previous", [])),
        })

    grant = ctx["grants"].get(book.id)
    shared_by = None
    if grant is not None and grant.granted_by_user_id:
        shared_by = ctx["user_names"].get(grant.granted_by_user_id)
    owned_since = grant.created_at if grant is not None else book.timestamp

    series_list = getattr(book, "series", None) or []
    series = series_list[0].name if series_list else None
    series_index = None
    if series:
        try:
            series_index = float(book.series_index)
        except (TypeError, ValueError):
            series_index = None

    return {
        "id": book.id,
        "uuid": book.uuid,
        "title": book.title,
        "authors": [a.name.replace("|", ",") for a in (getattr(book, "authors", None) or [])],
        "series": series,
        "series_index": series_index,
        "formats": entry_formats,
        "owned_since": iso_utc(owned_since),
        "shared_by": shared_by,
        "shelves": sorted(ctx["shelves"].get(book.id, [])),
        "read_status": READ_STATUS_NAMES.get(ctx["read"].get(book.id, 0), "unread"),
        "last_modified": iso_utc(book.last_modified),
    }


def _chunks(seq, size=_CHUNK):
    for start in range(0, len(seq), size):
        yield seq[start:start + size]


def _load_checksums(session, book_ids, formats):
    """Latest/previous checksums for the given books, in one query per chunk."""
    from sqlalchemy import text
    book_params = {f"b{i}": int(v) for i, v in enumerate(book_ids)}
    fmt_params = {f"f{i}": v for i, v in enumerate(formats or ())}
    sql = (
        "SELECT book, format, checksum FROM book_format_checksums "
        "WHERE book IN (" + ",".join(":" + k for k in book_params) + ") "
    )
    if fmt_params:
        sql += "AND upper(format) IN (" + ",".join(":" + k for k in fmt_params) + ") "
    sql += "ORDER BY created DESC, id DESC"
    rows = session.execute(text(sql), {**book_params, **fmt_params}).fetchall()
    return group_checksums(rows)


def build_library_payload(user, formats=("EPUB",), download_url=None, *, all_books=False):
    """Return the JSON-serialisable library listing for ``user``.

    Books are sorted by "owned since", newest first. ``download_url(book_id, fmt)``
    returns the path a client should GET (with the same Basic auth); pass a function
    returning None to omit download links (e.g. user without download permission).
    Catalog browsing can include all visible books and their available formats.
    """
    from flask import url_for
    from . import calibre_db, db, ub

    formats = tuple(str(f).upper() for f in formats) or ("EPUB",)
    if download_url is None:
        def download_url(book_id, fmt):
            return url_for("opds.opds_download_link", book_id=book_id, book_format=fmt.lower())

    calibre_db.ensure_session()
    query = calibre_db.session.query(db.Books).filter(
        calibre_db.common_filters(),
        ~db.Books.identifiers.any(db.Identifiers.type == ZLIBRARY_PENDING_IDENTIFIER),
    )
    if not all_books:
        query = query.filter(db.Books.data.any(db.Data.format.in_(formats)))
    books = query.all()
    entry_formats = None if all_books else formats

    ctx = {"checksums": {}, "grants": {}, "user_names": {}, "shelves": {}, "read": {}}
    ids = [book.id for book in books]
    for chunk in _chunks(ids):
        for grant in ub.session.query(ub.OwnerGrant).filter(
                ub.OwnerGrant.user_id == user.id, ub.OwnerGrant.book_id.in_(chunk)):
            ctx["grants"][grant.book_id] = grant
        for book_id, name in (ub.session.query(ub.BookShelf.book_id, ub.Shelf.name)
                              .join(ub.Shelf, ub.Shelf.id == ub.BookShelf.shelf)
                              .filter(ub.Shelf.user_id == user.id,
                                      ub.BookShelf.book_id.in_(chunk))):
            ctx["shelves"].setdefault(book_id, []).append(name)
        for book_id, status in ub.session.query(ub.ReadBook.book_id, ub.ReadBook.read_status).filter(
                ub.ReadBook.user_id == user.id, ub.ReadBook.book_id.in_(chunk)):
            ctx["read"][book_id] = status
        try:
            ctx["checksums"].update(_load_checksums(calibre_db.session, chunk, entry_formats))
        except Exception as error:
            # Missing checksum table (KOReader sync never enabled): entries simply
            # carry no checksum and clients skip verification.
            log.debug("Library feed: checksums unavailable: %s", error)

    granters = {g.granted_by_user_id for g in ctx["grants"].values() if g.granted_by_user_id}
    if granters:
        ctx["user_names"] = dict(ub.session.query(ub.User.id, ub.User.name).filter(
            ub.User.id.in_(list(granters))).all())

    entries = [serialize_book(book, entry_formats, ctx, download_url) for book in books]
    entries.sort(key=lambda entry: entry["owned_since"] or "", reverse=True)
    shelves = [name for (name,) in ub.session.query(ub.Shelf.name)
               .filter(ub.Shelf.user_id == user.id).order_by(ub.Shelf.name)]
    return {
        "version": FEED_VERSION,
        "generated_at": iso_utc(datetime.now(timezone.utc)),
        "user": user.name,
        "count": len(entries),
        "books": entries,
        "shelves": shelves,
    }


def catalog_details(book_id, user):
    """Return preview metadata from the same filtered library as the feed."""
    from bs4 import BeautifulSoup
    from . import calibre_db, owner_library

    book = calibre_db.get_filtered_book(book_id)
    if book is None:
        return None
    description = ""
    if book.comments and book.comments[0].text:
        markup = BeautifulSoup(book.comments[0].text, "html.parser")
        for node in markup(["script", "style"]):
            node.decompose()
        description = markup.get_text(" ", strip=True)[:16000]
    return {
        "version": 1,
        "uuid": book.uuid,
        "description": description,
        "languages": [language.lang_code for language in book.languages],
        "publisher": book.publishers[0].name if book.publishers else "",
        "can_share": owner_library.can_manage_sharing(book, user),
    }


def catalog_share(user, book_id, uuid, recipient_id=None):
    """List eligible accounts or add one owner to a visible, processed book."""
    from . import calibre_db, db, owner_library, ub

    calibre_db.ensure_session()
    session = calibre_db.session
    try:
        if recipient_id is not None:
            # Serialize grants so two simultaneous requests cannot add the same link.
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        book = session.query(db.Books).filter(
            db.Books.id == book_id, db.Books.uuid == uuid, calibre_db.common_filters(),
            ~db.Books.identifiers.any(db.Identifiers.type == ZLIBRARY_PENDING_IDENTIFIER),
        ).first()
        if book is None:
            return None
        col = owner_library.get_owner_column(session)
        if col is None or not owner_library.can_manage_sharing(book, user, col):
            raise PermissionError("Sharing is unavailable")
        existing = set(owner_library.get_book_owner_ids(book, col))
        if recipient_id is None:
            return {
                "version": 1,
                "uuid": uuid,
                "recipients": [
                    {"id": account.id, "name": account.name}
                    for account in owner_library.sharing_users()
                    if account.id != user.id and account.id not in existing
                ],
            }
        recipient = ub.session.get(ub.User, recipient_id)
        if recipient is None or recipient.role_anonymous() or recipient.id == user.id:
            raise ValueError("Recipient is unavailable")
        if recipient_id not in existing:
            owner_library.add_book_owners(book, [recipient_id], col,
                                          granted_by=user.id, source=ub.OwnerGrant.SOURCE_SHARE)
        return {"version": 1, "uuid": uuid, "recipient_id": recipient_id}
    finally:
        if recipient_id is not None:
            session.rollback()


def _visible_book_uuids(ids):
    from . import calibre_db, db

    calibre_db.ensure_session()
    return dict(calibre_db.session.query(db.Books.id, db.Books.uuid)
                .filter(calibre_db.common_filters(), db.Books.id.in_(ids)).all())


def sync_finished(user, changes):
    """Apply confirmed changes to the user's finished flags, independently of position."""
    from . import ub

    if (not isinstance(changes, list) or not 0 < len(changes) <= 100
            or any(not isinstance(v, dict) or type(v.get("id")) is not int
                   or not 0 < v["id"] < 2**63 or not isinstance(v.get("uuid"), str)
                   or not 0 < len(v["uuid"]) <= 128 or type(v.get("finished")) is not bool
                   or type(v.get("expected")) is not bool for v in changes)):
        raise ValueError("Invalid finished flags")
    ids = {v["id"] for v in changes}
    if len(ids) != len(changes):
        raise ValueError("Duplicate book IDs")
    visible = _visible_book_uuids(ids)
    records = {row.book_id: row for row in ub.session.query(ub.ReadBook)
               .filter(ub.ReadBook.user_id == user.id, ub.ReadBook.book_id.in_(visible))}
    results = []
    for change in changes:
        book_id = change["id"]
        if visible.get(book_id) != change["uuid"]:
            continue
        record = records.get(book_id)
        finished = record is not None and record.read_status == ub.ReadBook.STATUS_FINISHED
        if finished == change["expected"] and finished != change["finished"]:
            finished = change["finished"]
            if record is None:
                record = ub.ReadBook(user_id=user.id, book_id=book_id)
                ub.session.add(record)
            record.read_status = ub.ReadBook.STATUS_FINISHED if finished else ub.ReadBook.STATUS_UNREAD
        results.append({"id": book_id, "uuid": change["uuid"], "finished": finished})
    ub.session.commit()
    return results


def catalog_shelves(user, book_id, uuid=None, change=None):
    """List and edit membership on shelves owned and editable by this account."""
    from sqlalchemy import func
    from . import ub

    book_uuid = _visible_book_uuids([book_id]).get(book_id)
    if book_uuid is None or (uuid is not None and book_uuid != uuid):
        return None
    shelves = ub.session.query(ub.Shelf).filter(ub.Shelf.user_id == user.id)
    memberships = ub.session.query(ub.BookShelf).filter(ub.BookShelf.book_id == book_id)
    if change is not None:
        shelf_id, included = change
        shelf = shelves.filter(ub.Shelf.id == shelf_id).first()
        if shelf is None or (shelf.is_public and not user.role_edit_shelfs()):
            raise PermissionError("Shelf is unavailable")
        links = memberships.filter(ub.BookShelf.shelf == shelf_id)
        link = links.first()
        if included and link is None:
            order = ub.session.query(func.max(ub.BookShelf.order)).filter(ub.BookShelf.shelf == shelf_id).scalar()
            shelf.books.append(ub.BookShelf(shelf=shelf_id, book_id=book_id, order=(order or 0) + 1))
        elif not included and link is not None:
            links.delete(synchronize_session=False)
        shelf.last_modified = datetime.now(timezone.utc)
        ub.session.commit()
    assigned = {row.shelf for row in memberships}
    return {
        "version": 1,
        "uuid": book_uuid,
        "shelves": [
            {"id": shelf.id, "name": shelf.name, "included": shelf.id in assigned,
             "editable": not shelf.is_public or user.role_edit_shelfs()}
            for shelf in shelves.order_by(ub.Shelf.name)
        ],
    }

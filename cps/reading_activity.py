# SPDX-License-Identifier: GPL-3.0-or-later

from datetime import date, timedelta
import re

from sqlalchemy import case, cast, func, String
from sqlalchemy.dialects.sqlite import insert

from . import ub


MAX_BATCH = 500
MAX_BODY = 768 * 1024
PAGE_SIZE = 30
MAX_TIME = 4102444800  # 2100-01-01
DOCUMENT = re.compile(r"[a-f0-9]{32}\Z")


def _metadata(value):
    if not isinstance(value, str) or len(value) > 512 or "\x00" in value:
        raise ValueError("Invalid book metadata")
    value.encode("utf-8")
    return value


def save_pages(user_id, payload):
    """Merge KOReader's page events for one account. Device retries are idempotent."""
    if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1:
        raise ValueError("Invalid reading activity version")
    books, pages = payload.get("books"), payload.get("pages")
    if (not isinstance(pages, list) or not 0 < len(pages) <= MAX_BATCH
            or not isinstance(books, dict) or not 0 < len(books) <= len(pages)):
        raise ValueError("Invalid reading activity batch")
    documents = {}
    for document, metadata in books.items():
        if not isinstance(document, str) or not DOCUMENT.fullmatch(document) or not isinstance(metadata, list) or len(metadata) != 2:
            raise ValueError("Invalid reading activity book")
        title, authors = map(_metadata, metadata)
        documents[document] = dict(user_id=user_id, document=document, title=title.strip(), authors=authors.strip())
    events = []
    for raw in pages:
        if not isinstance(raw, list) or len(raw) != 5 or not isinstance(raw[0], str) or raw[0] not in documents:
            raise ValueError("Invalid reading activity event")
        document, page, started, seconds, day = raw
        if (type(page) is not int or not 1 <= page <= 1_000_000
                or type(started) is not int or not 0 < started < MAX_TIME
                or type(seconds) is not int or not 1 <= seconds <= 86400
                or not isinstance(day, str) or len(day) != 10):
            raise ValueError("Invalid reading activity event")
        local_day = date.fromisoformat(day)
        if local_day.isoformat() != day:
            raise ValueError("Invalid reading day")
        # A local day can differ from the UTC date near midnight.
        if abs((local_day - date(1970, 1, 1)).days - started // 86400) > 1:
            raise ValueError("Invalid local reading day")
        events.append((document, page, started, seconds, day))
    book_table = ub.ReadingActivityBook.__table__
    add_books = insert(book_table)
    ub.session.execute(add_books.on_conflict_do_update(
        index_elements=["user_id", "document"],
        set_={name: func.coalesce(func.nullif(add_books.excluded[name], ""), book_table.c[name])
              for name in ("title", "authors")},
    ), list(documents.values()))
    ids = dict(ub.session.query(ub.ReadingActivityBook.document, ub.ReadingActivityBook.id)
               .filter(ub.ReadingActivityBook.user_id == user_id,
                       ub.ReadingActivityBook.document.in_(documents)).all())
    table = ub.ReadingActivityPage.__table__
    add_pages = insert(table)
    ub.session.execute(add_pages.on_conflict_do_update(
        index_elements=["book_id", "page", "started_at"],
        set_={"seconds": func.max(table.c.seconds, add_pages.excluded.seconds)},
        where=add_pages.excluded.seconds > table.c.seconds,
    ), [dict(book_id=ids[document], page=page, started_at=started, seconds=seconds, day=day)
        for document, page, started, seconds, day in events])
    ub.session.commit()
    return len(events)


def activity(user_id, period, day_page, book_page, today=None, *, session=None):
    session = ub.session if session is None else session
    today = today or date.today()
    book, page = ub.ReadingActivityBook, ub.ReadingActivityPage
    query = session.query(page).join(book, book.id == page.book_id).filter(book.user_id == user_id)
    if period == "month":
        query = query.filter(page.day >= (today - timedelta(days=29)).isoformat())
    elif period == "year":
        query = query.filter(page.day >= today.replace(month=1, day=1).isoformat())

    count_page = cast(page.book_id, String) + ":" + cast(page.page, String)
    by_day = (query.with_entities(page.day, func.sum(page.seconds).label("seconds"),
                                  func.count(func.distinct(count_page)).label("pages"))
              .group_by(page.day).subquery())
    total_seconds, total_pages, active_days = session.query(
        func.coalesce(func.sum(by_day.c.seconds), 0), func.coalesce(func.sum(by_day.c.pages), 0), func.count(),
    ).select_from(by_day).one()
    days = (session.query(by_day).order_by(by_day.c.day.desc()).offset((day_page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE + 1).all())
    # Count a revised copy with the same title/author together in the reading report.
    by_book = (query.with_entities(book.title, book.authors, func.sum(page.seconds).label("seconds"),
                                   func.count(func.distinct(page.day + ":" + count_page)).label("pages"))
               .group_by(book.title, book.authors, case((book.title == "", book.document), else_=""))
               .order_by(func.sum(page.seconds).desc(), book.title, book.authors)
               .offset((book_page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1).all())
    timeline = query.with_entities(
        page.started_at,
        func.max(page.started_at + page.seconds).over(
            order_by=(page.started_at, page.id), rows=(None, -1),
        ).label("previous_end"),
    ).subquery()
    sessions = session.query(func.coalesce(func.sum(case(
        (timeline.c.previous_end.is_(None), 1),
        (timeline.c.started_at - timeline.c.previous_end >= 30 * 60, 1),
        else_=0,
    )), 0)).scalar()
    islands = session.query(
        (func.julianday(by_day.c.day) - func.row_number().over(order_by=by_day.c.day)).label("island"),
    ).subquery()
    lengths = session.query(func.count().label("days")).select_from(islands).group_by(islands.c.island).subquery()
    streak = session.query(func.coalesce(func.max(lengths.c.days), 0)).scalar()
    return dict(seconds=total_seconds, pages=total_pages, active_days=active_days, sessions=sessions, streak=streak,
                days=days[:PAGE_SIZE], more_days=len(days) > PAGE_SIZE,
                books=by_book[:PAGE_SIZE], more_books=len(by_book) > PAGE_SIZE)

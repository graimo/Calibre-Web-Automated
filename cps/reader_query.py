# SPDX-License-Identifier: GPL-3.0-or-later
"""Analytical SELECTs run on an ephemeral copy of the reader's permitted data."""

from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from time import monotonic

from sqlalchemy import func

from . import db, library_feed, ub

# These are also the schemas shown to the model. All data loaders below are trusted code.
SCHEMA = {
    "books": "id INTEGER PRIMARY KEY, title TEXT, published TEXT, added TEXT, status TEXT, shared_by TEXT",
    "metadata": "book_id INTEGER, field TEXT, value TEXT",
    "highlights": "edition_ref INTEGER, title TEXT, authors TEXT, chapter TEXT, passage TEXT, note TEXT, created TEXT, modified TEXT, favorite INTEGER",
    "reading": "edition_ref INTEGER, title TEXT, authors TEXT, day TEXT, page INTEGER, seconds INTEGER, started_at INTEGER",
}
METADATA = {
    "author": (db.Books.authors, db.Authors.name), "tag": (db.Books.tags, db.Tags.name),
    "series": (db.Books.series, db.Series.name), "language": (db.Books.languages, db.Languages.lang_code),
    "format": (db.Books.data, db.Data.format), "publisher": (db.Books.publishers, db.Publishers.name),
    "rating": (db.Books.ratings, db.Ratings.rating),
}
FUNCTIONS = frozenset("abs avg coalesce count date datetime dense_rank glob group_concat ifnull instr julianday lag lead length like lower ltrim max min nullif rank replace round row_number rtrim strftime substr sum total trim unixepoch upper".split())


def tables_for(sources, payload):
    names = {"books", "metadata", "reading"} if "library" in sources else set()
    if "notes" in sources and (not (payload.get("book_id") or payload.get("selection"))
                              or payload.get("scope") == "notes" or "notes" in (payload.get("sources") or [])):
        names.add("highlights")
    return names


def catalog_scope(tools):
    digest = sha256()
    for book_id, uuid in tools.visible().with_entities(db.Books.id, db.Books.uuid).order_by(db.Books.id):
        digest.update(f"{book_id}:{uuid}\n".encode())
    return digest.hexdigest()


def _rows(tools, table, editions):
    user = tools.user.id
    session = tools.session
    if table == "highlights":
        entry = ub.ReadingNotebookEntry
        a = entry.annotation
        rows = session.query(entry.document, entry.title, entry.authors, a['chapter'].as_string(), a['text'].as_string(),
                             a['note'].as_string(), func.coalesce(func.nullif(a['datetime'].as_string(), ''), entry.modified_at),
                             entry.modified_at, entry.favorite).filter(entry.user_id == user)
    elif table == "reading":
        book, page = ub.ReadingActivityBook, ub.ReadingActivityPage
        rows = session.query(book.document, book.title, book.authors, page.day, page.page, page.seconds, page.started_at).join(
            page, page.book_id == book.id).filter(book.user_id == user)
    else:
        return _catalog_rows(tools, table)
    # Provide an exact join within this request without exposing Kindle document fingerprints.
    return ((editions.setdefault(doc, len(editions) + 1), *fields) for doc, *fields in rows.yield_per(256))


def _catalog_rows(tools, table):
    user = tools.user.id
    session = tools.session
    visible = tools.visible()
    if table == "metadata":
        return _metadata_rows(tools, visible)
    reads = dict(session.query(ub.ReadBook.book_id, ub.ReadBook.read_status).filter_by(user_id=user).all())
    grants = dict(session.query(ub.OwnerGrant.book_id, ub.User.name).join(ub.User, ub.User.id == ub.OwnerGrant.granted_by_user_id)
                  .filter(ub.OwnerGrant.user_id == user, ub.OwnerGrant.source == ub.OwnerGrant.SOURCE_SHARE).all())
    books = visible.with_entities(db.Books.id, db.Books.title, func.date(db.Books.pubdate), func.date(db.Books.timestamp))
    return ((bid, title, published if published and published >= '1000' else None, added,
             library_feed.READ_STATUS_NAMES.get(reads.get(bid), 'unread'), grants.get(bid))
            for bid, title, published, added in books)


def _metadata_rows(tools, visible):
    for field, (relation, column) in METADATA.items():
        for book_id, value in visible.with_entities(db.Books.id, column).join(relation):
            yield book_id, field, value.replace('|', ',') if field == 'author' else value
    ids = {r[0] for r in visible.with_entities(db.Books.id)}
    shelves = tools.session.query(ub.BookShelf.book_id, ub.Shelf.name).join(ub.Shelf).filter(ub.Shelf.user_id == tools.user.id)
    for book_id, shelf in shelves:
        if book_id in ids:
            yield book_id, 'shelf', shelf
    for book_id, kind, value in visible.with_entities(db.Books.id, db.Identifiers.type, db.Identifiers.val).join(db.Books.identifiers):
        if kind in ('isbn', 'doi'):
            yield book_id, kind, value


def run(tools, tables, sql):
    touched = set()

    def authorize(op, arg1, arg2, database, trigger):
        if op == sqlite3.SQLITE_READ and arg1 in tables and database in (None, 'main'):
            touched.add(arg1)
        elif op == sqlite3.SQLITE_FUNCTION and arg2 in FUNCTIONS:
            pass
        elif op != sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with closing(sqlite3.connect(':memory:', cached_statements=0)) as conn:
        # Constrain temporary storage, query complexity and intermediate values as well as output.
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute('PRAGMA max_page_count=16384')
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 256 * 1024)
        conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 32)
        conn.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 30)
        conn.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 5)
        for table in tables:
            conn.execute(f'CREATE TABLE {table} ({SCHEMA[table]})')
        try:
            conn.set_authorizer(authorize)
            conn.execute('EXPLAIN ' + sql)
            if not touched:
                return [], dict(tool='query_data', status='invalid_query', hint='Read at least one listed table.')
            conn.set_authorizer(None)
            catalog = bool(touched & {'books', 'metadata'})
            scope = catalog_scope(tools) if catalog else None
            editions = {}
            for table in sorted(touched):
                placeholders = ','.join('?' for _ in SCHEMA[table].split(','))
                conn.executemany(f'INSERT INTO {table} VALUES ({placeholders})', _rows(tools, table, editions))
            conn.execute('PRAGMA query_only=ON')
            deadline = monotonic() + 2
            conn.set_progress_handler(lambda: monotonic() > deadline, 1000)
            conn.set_authorizer(authorize)
            cur = conn.execute(sql)
            columns = [d[0][:100] for d in cur.description]
            rows = cur.fetchmany(21)
        except sqlite3.Error as error:
            # Report schema mistakes so the model can correct its query, without echoing row data.
            detail = str(error)
            if not detail.startswith(('no such column:', 'no such table:', 'ambiguous column name:')):
                detail = 'Use one bounded SELECT on the listed tables and fields.'
            return [], dict(tool='query_data', status='invalid_query', hint=detail[:180])
    if scope:
        tools.query_catalog_scopes.add(scope)
    output = []
    budget = 8000
    more = len(rows) > 20
    cell_limit = min(1200, 4000 // len(columns))
    for row in rows[:20]:
        values = [(v[:cell_limit - 1] + '…' if len(v) > cell_limit else v) if isinstance(v, str) else
                  ('[binary value]' if isinstance(v, bytes) else v) for v in row]
        budget -= len(json.dumps(values, ensure_ascii=False))
        if budget < 0:
            more = True
            break
        output.append(values)
    # Give each book or excerpt its own citation. Group statistical series without a title in one source.
    keys = [col.casefold() for col in columns]
    if output and any(key in keys for key in ('title', 'passage', 'text', 'note')):
        cards = []
        for row in output:
            values = dict(zip(keys, row))
            title = values.get('title') or values.get('passage') or values.get('text') or values.get('note')
            title = str(title or 'Library search results')
            cards.append(dict(kind='analysis', title=title if len(title) <= 140 else title[:139] + '…',
                              columns=columns, rows=[row]))
    else:
        cards = [dict(kind='analysis', title='Library search results', columns=columns, rows=output, more=more)]
    return cards, dict(tool='query_data', status='found' if rows else 'no_match', more=more)

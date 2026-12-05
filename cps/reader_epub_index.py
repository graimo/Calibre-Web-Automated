# SPDX-License-Identifier: GPL-3.0-or-later
"""Persistent EPUB passage vectors, built once per edition and paged in for searches."""

from collections import OrderedDict
from contextlib import closing, ExitStack
from datetime import datetime
from hashlib import sha256
from heapq import heappush, heapreplace
from itertools import groupby, islice
from pathlib import Path
import sqlite3
from threading import Lock, Thread

from requests import RequestException
from sqlalchemy.orm import Session

from . import config, logger, notebook_semantic, reader_epub, ub
from .constants import ZLIBRARY_PENDING_IDENTIFIER

log = logger.create()
MIB = 1024 * 1024
DEFAULT_MIB = 16
MAX_MIB = 512
BLOCK = 8
_worker = Lock()
_policy_lock = Lock()
_progress = {'state': 'idle', 'ready': 0, 'errors': 0}


class VectorCache:
    """LRU of immutable vector blocks. Text and highlights are never admitted here."""

    def __init__(self):
        self.blocks = OrderedDict()
        self.used = 0
        self.limit = 0
        self.lock = Lock()

    def _trim(self, reserve):
        while self.blocks and self.used + reserve > self.limit:
            _, blob = self.blocks.popitem(last=False)
            self.used -= len(blob)

    def resize(self, limit):
        with self.lock:
            self.limit = limit
            self._trim(0)

    def read(self, db, edition, first):
        key = (edition, first)
        with self.lock:
            if key in self.blocks:
                self.blocks.move_to_end(key)
                return self.blocks[key]
            blob, = db.execute('SELECT vectors FROM blocks WHERE first=?', (first,)).fetchone()
            if len(blob) <= self.limit:
                self._trim(len(blob))
                self.blocks[key] = blob
                self.used += len(blob)
            return blob


cache = VectorCache()


def settings():
    with Session(ub.session.get_bind()) as session:
        row = session.get(ub.ReaderEpubIndexSettings, 1)
        return (row.enabled, row.cache_mib) if row else (False, DEFAULT_MIB)


def save(enabled, mib):
    if type(mib) is not int or not 0 <= mib <= MAX_MIB:
        raise ValueError('Invalid vector cache size')
    from sqlalchemy.dialects.sqlite import insert
    table = ub.ReaderEpubIndexSettings.__table__
    values = dict(enabled=enabled, cache_mib=mib)
    with _policy_lock:
        with Session(ub.session.get_bind()) as session, session.begin():
            session.execute(insert(table).values(id=1, **values).on_conflict_do_update(index_elements=['id'], set_=values))
        cache.resize(mib * MIB if enabled else 0)
    if enabled:
        schedule_scan()


def status():
    return dict(_progress, cached_mib=round(cache.used / MIB, 2))


def _directory():
    return Path(ub.session.get_bind().url.database).resolve().parent / 'reader-epub-index'


def _identity(uuid, provider):
    return sha256('\0'.join(('epub-v1', uuid, *provider)).encode()).hexdigest()[:32]


def _index_path(path, uuid, stamp, provider):
    edition = sha256('\0'.join((str(path), stamp)).encode()).hexdigest()[:32]
    return _directory() / (_identity(uuid, provider) + edition + '.sqlite')


def _build(source, stamp, dest, provider, keep_running):
    # Each transaction records a complete block. Restart from the first uncommitted passage.
    partial = dest.with_suffix('.part')
    with ExitStack() as stack:
        disk = stack.enter_context(closing(sqlite3.connect(partial)))
        previous = next(dest.parent.glob(dest.stem[:32] + '*.sqlite'), None)
        old = stack.enter_context(closing(sqlite3.connect(previous.as_uri() + '?mode=ro', uri=True))) if previous else None
        disk.executescript('''PRAGMA cache_size=-512;
            CREATE TABLE IF NOT EXISTS passages(seq INTEGER PRIMARY KEY, title TEXT, body TEXT);
            CREATE TABLE IF NOT EXISTS blocks(first INTEGER PRIMARY KEY, section INTEGER, width INTEGER, vectors BLOB, digest TEXT);
            CREATE INDEX IF NOT EXISTS by_digest ON blocks(digest);
            CREATE TABLE IF NOT EXISTS book_info(sections INTEGER);
        ''')
        next_seq, = disk.execute('SELECT coalesce(max(seq)+1,0) FROM passages').fetchone()
        chunks = islice(reader_epub.passages_for_index(source), next_seq, None)
        for section, section_chunks in groupby(chunks, key=lambda c: c[0]):
            while batch := list(islice(section_chunks, BLOCK)):
                if not keep_running() or reader_epub.edition_stamp(source) != stamp:
                    return False
                texts = [body for _, _, body in batch]
                digest = sha256('\0'.join(texts).encode()).hexdigest()
                saved = old.execute('SELECT width,vectors FROM blocks WHERE digest=? LIMIT 1', (digest,)).fetchone() if old else None
                if saved:
                    width, packed = saved
                else:
                    vectors = notebook_semantic._embed(provider, texts, timeout=45)
                    width = len(vectors[0])
                    if any(len(v) != width for v in vectors):
                        raise ValueError('Inconsistent vector dimensions')
                    packed = b''.join(v.tobytes() for v in vectors)
                with disk:
                    disk.execute('INSERT INTO blocks VALUES (?,?,?,?,?)', (next_seq, section, width, packed, digest))
                    disk.executemany('INSERT INTO passages VALUES (?,?,?)',
                                     ((next_seq+i, title, body) for i, (_, title, body) in enumerate(batch)))
                next_seq += len(batch)
                _progress["passages"] = next_seq
        with disk:
            disk.execute('DELETE FROM book_info')
            disk.execute('INSERT INTO book_info VALUES (?)', (len(reader_epub.read(source)),))
    if not next_seq:
        raise reader_epub.Unavailable('No searchable text')
    if not keep_running() or reader_epub.edition_stamp(source) != stamp:
        return False
    partial.replace(dest)
    return True


def _catalog_pages(root):
    # Release the metadata.db read transaction before processing a batch of books.
    with closing(sqlite3.connect((root / 'metadata.db').as_uri() + '?mode=ro', uri=True)) as db:
        eligible = """FROM data d JOIN books b ON b.id=d.book WHERE upper(d.format)='EPUB' AND NOT EXISTS
                      (SELECT 1 FROM identifiers i WHERE i.book=b.id AND i.type COLLATE NOCASE=?)"""
        _progress['total'], = db.execute('SELECT count(*) ' + eligible, (ZLIBRARY_PENDING_IDENTIFIER,)).fetchone()
        after = 0
        while True:
            rows = db.execute('SELECT d.id,b.uuid,b.path,d.name,b.title ' + eligible +
                              ' AND d.id>? ORDER BY d.id LIMIT 32', (ZLIBRARY_PENDING_IDENTIFIER, after)).fetchall()
            if not rows:
                return
            yield from rows
            after = rows[-1][0]


def _scan_library(root, provider, folder):
    _progress.update(state='scanning', ready=0, errors=0, total=0, title='', passages=0, started=datetime.now(), ended=None)
    live = set()
    retry = set()

    def active():
        return (settings()[0] and notebook_semantic.configuration() == provider
                and config.config_calibre_dir and Path(config.config_calibre_dir).resolve() == root)

    failures = 0
    for format_id, uuid, directory, name, title in _catalog_pages(root):
        if not active():
            _progress.update(state="stopped")
            return
        try:
            _progress.update(title=title, passages=0)
            path = reader_epub.local_path(root, directory, name)
            stamp = reader_epub.edition_stamp(path)
            dest = _index_path(path, uuid, stamp, provider)
            live.add(dest.stem)
            if dest.exists() or _build(path, stamp, dest, provider, active):
                _progress['ready'] += 1
                failures = 0
        except RequestException as exc:
            _progress.update(state='retry')
            log.warning('EPUB index provider unavailable (%s)', type(exc).__name__)
            return
        except (OSError, reader_epub.Unavailable) as exc:
            retry.add(_identity(uuid, provider))
            _progress['errors'] += 1
            log.warning('EPUB index skipped format %d (%s)', format_id, type(exc).__name__)
        except ValueError as exc:
            retry.add(_identity(uuid, provider))
            _progress['errors'] += 1
            failures += 1
            log.warning('EPUB embedding failed for format %d (%s)', format_id, type(exc).__name__)
            if failures >= 3:
                _progress.update(state='retry')
                return
    if not active():
        _progress.update(state='stopped')
        return
    for f in folder.iterdir():
        if (f.suffix in ('.part', '.sqlite') and len(f.stem) == 64
                and f.stem not in live and f.stem[:32] not in retry):
            f.unlink(missing_ok=True)


def _scan():
    try:
        if not settings()[0]:
            _progress.update(state="idle", started=None)
            return
        provider = notebook_semantic.configuration()
        if not provider or not config.config_calibre_dir:
            _progress.update(state='unconfigured')
            return
        root = Path(config.config_calibre_dir).resolve()
        folder = _directory()
        folder.mkdir(mode=0o700, exist_ok=True)
        # Serialize writers even if two CWA processes use the same configuration volume.
        with closing(sqlite3.connect(folder / 'worker.lock', timeout=0)) as lease:
            try:
                lease.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError:
                return
            _scan_library(root, provider, folder)
    except Exception as exc:
        # Provider outages and full disks are retried by the scheduler, using committed blocks.
        _progress.update(state='retry')
        log.warning('EPUB index paused (%s)', type(exc).__name__)
    finally:
        _progress.update(ended=datetime.now(), title='')
        if _progress['state'] == 'scanning':
            _progress.update(state='idle')
        _worker.release()


def schedule_scan():
    if _worker.acquire(blocking=False):
        Thread(target=_scan, daemon=True, name='reader-epub-index').start()


def search(path, uuid, stamp, through, query):
    """Return None for local lexical fallback; the caller authorizes the edition and boundary."""
    with _policy_lock:
        enabled, mib = settings()
        cache.resize(mib * MIB if enabled else 0)
    if not enabled:
        return None
    provider = notebook_semantic.configuration()
    if not provider:
        return None
    dest = _index_path(path, uuid, stamp, provider)
    if not dest.exists():
        return None
    try:
        # Read vector metadata first. On a warm cache the vector blobs stay on disk untouched.
        with closing(sqlite3.connect(dest.as_uri() + '?mode=ro', uri=True)) as disk:
            disk.execute('PRAGMA cache_size=-256')
            sections, = disk.execute('SELECT sections FROM book_info').fetchone()
            if through is not None and not 1 <= through <= sections:
                return []
            through = through or sections
            needle, = notebook_semantic._embed(provider, [query], timeout=15)
            best = []
            for first, section, width in disk.execute('SELECT first,section,width FROM blocks WHERE section<=?', (through,)):
                if width != len(needle):
                    raise ValueError('Embedding dimensions changed')
                values = memoryview(cache.read(disk, dest.stem, first)).cast('f')
                for offset in range(0, len(values), width):
                    score = sum(x*y for x, y in zip(values[offset:offset+width], needle))
                    match = (score, first + offset // width, section)
                    if len(best) < 5:
                        heappush(best, match)
                    elif match > best[0]:
                        heapreplace(best, match)
            found = []
            for _, seq, section in sorted(best, reverse=True):
                title, body = disk.execute('SELECT title,body FROM passages WHERE seq=?', (seq,)).fetchone()
                first, = disk.execute('SELECT min(first) FROM blocks WHERE section=?', (section,)).fetchone()
                found.append(dict(section=section, chapter=title, text=body, chunk=seq-first))
            return found
    except (OSError, ValueError, sqlite3.Error, RequestException):
        log.warning('EPUB vector search unavailable; using local passages')
        return None

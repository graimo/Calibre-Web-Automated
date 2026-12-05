# SPDX-License-Identifier: GPL-3.0-or-later
from array import array
import os
import re
import sqlite3

import pytest

from cps import constants, db, notebook_semantic, reader_epub, reader_epub_index as index, ub
from .test_reading_assistant import library, turn
from .test_reading_notebook import app_data, annotation, device, put

pytestmark = pytest.mark.unit


@pytest.fixture
def backend(library, monkeypatch):
    client, state, epub = library
    monkeypatch.setattr(index, 'config', db.CalibreDB.config)
    monkeypatch.setattr(index, 'cache', index.VectorCache())
    monkeypatch.setattr(index, 'schedule_scan', lambda: None)
    monkeypatch.setattr(index, '_progress', dict(state='idle', ready=0, errors=0))
    calls = []

    def embed(provider, texts, timeout):
        calls.extend(texts)
        return [array('f', [1, 0] if 'storm' in text.lower() or text == 'tempest' else [0, 1]) for text in texts]

    monkeypatch.setattr(notebook_semantic, '_embed', embed)
    return client, state, epub, calls


def scan():
    assert index._worker.acquire(blocking=False)
    index._scan()


def test_index_appears_in_task_queue_while_it_is_embedding(backend, monkeypatch):
    from types import SimpleNamespace
    from cps import tasks_status, usermanagement
    client, state, _, _ = backend
    user = state.get(ub.User, 1)
    user.role |= constants.ROLE_ADMIN
    state.commit()
    client.application.register_blueprint(tasks_status.tasks)
    monkeypatch.setattr(usermanagement, 'config', SimpleNamespace(config_allow_reverse_proxy_header_login=False))
    monkeypatch.setattr(tasks_status.WorkerThread, 'get_instance', lambda: SimpleNamespace(tasks=[]))
    embed = notebook_semantic._embed
    def inspect_task(*args, **kwargs):
        visible, = client.get('/ajax/emailstat', headers={'X-Test-User':'1'}).json
        assert visible['progress'] == '0 / 1' and 'Ocean' in visible['taskMessage'] and visible['status'] == 'Started'
        assert client.get('/ajax/emailstat', headers={'X-Test-User':'2'}).json == []
        return embed(*args, **kwargs)
    monkeypatch.setattr(notebook_semantic, '_embed', inspect_task)
    index.save(True, 0)
    scan()
    done, = client.get('/ajax/emailstat', headers={'X-Test-User':'1'}).json
    assert done['status'] == 'Finished' and done['progress'] == '1 / 1'


def test_admin_cache_limit_and_persistent_index_used_by_kindle(backend, monkeypatch):
    client, state, epub, calls = backend
    user = state.get(ub.User, 1)
    user.role |= constants.ROLE_ADMIN
    state.commit()
    route = '/reading-assistant/settings'
    header = {'X-Test-User': '1'}
    monkeypatch.setattr(notebook_semantic, 'gateway_request', lambda *args: {'default': 'model', 'models': ['model']})
    html = client.get(route, headers=header).text
    token = re.search(r'name="csrf_token" value="([^"]+)"', html)[1]
    form = dict(action='save_epub_index', csrf_token=token, index_epubs='on', cache_mib='1')
    assert client.post(route, headers={'X-Test-User': '2'}, data=form).status_code == 403
    assert client.post(route, headers=header, data={**form, 'cache_mib':'-1'}).status_code == 400
    assert client.post(route, headers=header, data=form).status_code == 303
    scan()
    assert index.status()['ready'] == 1
    assert calls == ['A storm arrives.', 'Secret ending.']
    stamp = reader_epub.edition_stamp(epub)
    files = list(index._directory().glob('*.sqlite'))
    assert len(files) == 1

    def infer(_, packet, timeout):
        if not packet['lookups']:
            return dict(tool='passages', arguments={'book_id':1, 'query':'tempest'})
        assert [r['text'] for r in packet['evidence'] if r['kind']=='passage'] == ['A storm arrives.']
        return dict(tool='answer', arguments={'text':'[2]'})

    payload = dict(question='What happened?', book_id=1, uuid='edition-1', through=1, edition=stamp)
    monkeypatch.setattr(notebook_semantic, 'gateway_request', infer)
    assert turn(client, '4', payload)['sources'][0]['text'] == 'A storm arrives.'
    assert index.cache.used == 8
    calls.clear()
    assert turn(client, '5', payload)['state'] == 'ready'
    assert calls == ['tempest']
    # Shrink the budget immediately. Simulate cold searches after a service restart.
    assert client.post(route, headers=header, data={**form, 'cache_mib':'0'}).status_code == 303
    assert index.cache.used == 0
    monkeypatch.setattr(index, 'cache', index.VectorCache())
    scan()
    assert turn(client, '6', payload)['state'] == 'ready'
    assert calls == ['tempest', 'tempest'] and index.cache.used == 0
    assert index.search(epub, 'edition-1', stamp, 9, 'tempest') == []


def test_interrupted_build_resumes_and_metadata_rewrite_reuses_vectors(backend, monkeypatch):
    _, _, epub, calls = backend
    index.save(True, 0)
    provider = notebook_semantic.configuration()
    stamp = reader_epub.edition_stamp(epub)
    dest = index._index_path(epub, 'edition-1', stamp, provider)
    dest.parent.mkdir()
    checks = iter([True, False])
    assert not index._build(epub, stamp, dest, provider, lambda: next(checks))
    assert not dest.exists() and calls == ['A storm arrives.']
    assert index.search(epub, 'edition-1', stamp, 1, 'tempest') is None
    scan()
    assert dest.is_file() and calls == ['A storm arrives.', 'Secret ending.']
    stat = epub.stat()
    os.utime(epub, ns=(stat.st_atime_ns,stat.st_mtime_ns+1000000000))
    scan()
    assert not dest.exists() and len(calls) == 2
    # A removed title leaves no text or vectors in the active on-disk catalogue.
    with sqlite3.connect(epub.parents[1] / 'metadata.db') as cat:
        cat.execute('DELETE FROM data')
    scan()
    assert not list(dest.parent.glob('*.sqlite'))


def test_vectors_obey_reader_and_book_boundaries_and_notes_work_with_disk_only_cache(backend, monkeypatch):
    client, state, epub, calls = backend
    index.save(True, 0)
    scan()
    asked = {'id': 1}
    def infer(_, packet, timeout):
        if not packet['lookups']:
            return dict(tool='passages', arguments={'book_id':asked['id'], 'query':'tempest'})
        passages = [r for r in packet['evidence'] if r['kind'] == 'passage']
        return dict(tool='answer', arguments={'text':'[1]' if passages else 'Choose a section.'})
    monkeypatch.setattr(notebook_semantic, 'gateway_request', infer)
    payload = dict(question='Find the storm', sources=['library'])
    assert not turn(client, '7', payload)['sources']
    state.add(ub.ReadBook(user_id=1, book_id=1, read_status=ub.ReadBook.STATUS_FINISHED))
    state.commit()
    assert turn(client, '8', payload)['sources'][0]['text'] == 'A storm arrives.'
    asked['id'] = 3
    assert not turn(client, '9', dict(payload, book_id=1, uuid='edition-1', through=1,
                                      edition=reader_epub.edition_stamp(epub)))['sources']
    state.get(ub.User, 1).role = 0
    state.commit()
    asked['id'] = 1
    assert not turn(client, 'a', payload)['sources']
    assert calls.count('tempest') == 1
    assert put(client, [annotation(text='A lighthouse')]).status_code == 200
    def notes(_, packet, timeout):
        if not packet['lookups']:
            return dict(tool='notes', arguments={'query':'lighthouse','mode':'words'})
        return dict(tool='answer', arguments={'text':'[1]'})
    monkeypatch.setattr(notebook_semantic, 'gateway_request', notes)
    assert turn(client, 'b', dict(question='Where did I highlight lighthouse?', sources=['notes']))['sources'][0]['text'] == 'A lighthouse'


def test_lru_retains_recent_blocks_and_streams_larger_blocks():
    from contextlib import closing
    cache = index.VectorCache()
    cache.resize(8)
    with closing(sqlite3.connect(':memory:')) as disk:
        disk.execute('CREATE TABLE blocks(first INTEGER PRIMARY KEY, vectors BLOB)')
        disk.executemany('INSERT INTO blocks VALUES (?,?)', [(1,b'1234'),(2,b'abcd'),(3,b'wxyz'),(4,b'0123456789')])
        for edition, first in [('a',1),('b',2),('a',1),('c',3),('d',4)]:
            assert cache.read(disk, edition, first)
        assert list(cache.blocks) == [('a',1),('c',3)] and cache.used == 8
        cache.resize(3)
        assert not cache.blocks and cache.read(disk, 'c', 3) == b'wxyz' and cache.used == 0


def test_catalog_scan_picks_up_completed_imports_and_skips_pending_ones(backend):
    from shutil import copyfile
    client, state, epub, calls = backend
    index.save(True, 16)
    scan()
    copyfile(epub, epub.with_name('Tides.epub'))
    copyfile(epub, epub.with_name('Third.epub'))
    with sqlite3.connect(epub.parents[1] / 'metadata.db') as cat:
        cat.executemany('INSERT INTO data(book, format, uncompressed_size, name) VALUES (?,?,?,?)',
                        [(2, 'EPUB', 400, 'Tides'), (3, 'EPUB', 400, 'Third')])
        cat.execute('INSERT INTO identifiers(book, type, val) VALUES (?,?,?)',
                    (3, constants.ZLIBRARY_PENDING_IDENTIFIER, 'pending'))
    scan()
    assert index.status()['ready'] == 2 and len(calls) == 4
    with sqlite3.connect(epub.parents[1] / 'metadata.db') as cat:
        cat.execute('DELETE FROM identifiers WHERE book=3')
    scan()
    assert index.status()['ready'] == 3 and len(calls) == 6

# SPDX-License-Identifier: GPL-3.0-or-later
"""A resumable, reader-scoped highlight search. Only the latest result per client is retained."""
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
from time import time

from sqlalchemy import or_
from sqlalchemy.dialects.sqlite import insert

from . import logger, notebook_semantic, reading_notebook, ub

log = logger.create()
_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="highlight-search")
_slots = BoundedSemaphore(2)


def _retrieve(db, user_id, question):
    provider = notebook_semantic.configuration()
    query = db.query(ub.ReadingNotebookEntry).filter_by(user_id=user_id)
    entry = ub.ReadingNotebookEntry
    exact = query.filter(entry.search_text.contains(reading_notebook._fold(question), autoescape=True)).order_by(
        entry.modified_at.desc(), entry.id.desc()).limit(5).all()
    ranked, state = notebook_semantic.search(query, user_id, provider, question, wait_for_index=True) if provider else ([], None)
    if state and not exact:
        raise ValueError("Concept search unavailable")
    entries = list({row.id: row for row in [*exact, *ranked]}.values())[:5]
    sources = []
    for row in entries:
        data = row.annotation
        sources.append(dict(document=row.document, key=row.annotation_key, page=data['page'], title=row.title,
                            chapter=data['chapter'], text=data['text'][:1200], note=data['note'][:700]))
    result = dict(sources=sources, mode="concept" if provider and not state else "words")
    if sources and provider and provider[0] == notebook_semantic.GATEWAY + '/embeddings':
        excerpts = ['\n'.join((s['text'], s['note'])).strip() for s in sources]
        try:
            answer = notebook_semantic.gateway_request('/answer', dict(question=question, excerpts=excerpts), 60)['answer']
            if isinstance(answer, str) and answer.strip():
                result['answer'] = answer[:4000]
        except (OSError, ValueError, KeyError, TypeError):
            log.warning('Could not summarize matched highlights')
    return result


def _work(user_id, channel, request_id, lease):
    db = None
    try:
        db = ub.init_db_thread()
        current = db.query(ub.ReadingNotebookQuestion).filter_by(user_id=user_id, channel=channel,
                                                                 request_id=request_id, updated=lease, state='working')
        row = current.first()
        if row is None:
            return
        question = row.question
        db.rollback()
        try:
            data, state = _retrieve(db, user_id, question), 'ready'
        except Exception:
            db.rollback()
            log.warning('Reading notebook search unavailable')
            data, state = None, 'failed'
        current.update(dict(result=data, state=state, updated=int(time())), synchronize_session=False)
        db.commit()
    finally:
        if db is not None:
            db.close()
            db.bind.dispose()
        _slots.release()


def lookup(user_id, channel, request_id, question=None):
    table = ub.ReadingNotebookQuestion
    now = int(time())
    query = ub.session.query(table).filter_by(user_id=user_id, channel=channel)
    row = query.first()
    if row and row.request_id == request_id:
        if question is not None and question != row.question:
            return {'state': 'conflict'}
        if row.state != 'working' or row.updated > now - 600:
            return dict(state=row.state, **(row.result or {}))
        question = row.question  # recover an interrupted server process on the next poll
    elif question is None:
        return {'state': 'missing'}
    if not _slots.acquire(blocking=False):
        return {'state': 'busy'}
    submitted = False
    try:
        stmt = insert(table).values(user_id=user_id, channel=channel, request_id=request_id,
                                    question=question, state='working', updated=now, result=None)
        changed = ub.session.execute(stmt.on_conflict_do_update(index_elements=['user_id', 'channel'],
            set_={k: stmt.excluded[k] for k in ('request_id', 'question', 'state', 'updated', 'result')},
            where=or_((table.request_id != request_id) & (table.state != 'working') & (table.updated <= now-2),
                      (table.state == 'working') & (table.updated <= now-600)))).rowcount
        ub.session.commit()
        if not changed:
            return {'state': 'busy'}
        _workers.submit(_work, user_id, channel, request_id, now)
        submitted = True
        return {'state': 'working'}
    finally:
        if not submitted:
            _slots.release()

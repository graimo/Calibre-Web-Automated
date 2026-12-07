# SPDX-License-Identifier: GPL-3.0-or-later

from array import array
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from math import isfinite, sqrt
import os
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

import requests
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import logger, reader_bedrock, ub
from .reader_errors import ReaderError

log = logger.create()
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="notebook-index")
_lock = Lock()
_job = None
_batch_size = 16
_minimum_similarity = 0.35


GATEWAY = "http://cwa-inference:8080/v1"
TITAN = reader_bedrock.TITAN
# Keep the same Titan index key for existing installations switching transports.
BEDROCK_EMBEDDINGS = (GATEWAY + "/embeddings", TITAN)


def _token_file():
    return os.getenv("CWA_INFERENCE_TOKEN_FILE", "").strip()


def bedrock_configured():
    return bool(_token_file() or (reader_bedrock.has_api_key() and reader_bedrock.region()))


def bedrock_enabled():
    return bool(bedrock_configured() and (_token_file() or reader_bedrock.default_model() or selected_chat_model()))


def chat_settings():
    with Session(ub.session.get_bind()) as db:
        settings = db.get(ub.ReadingAssistantSettings, 1)
        return (settings.chat_model, settings.max_output_tokens) if settings else ("", None)


AGENT_LIMITS = {
    "max_model_calls": ("CWA_AGENT_MAX_MODEL_CALLS", 14),
    "max_tool_calls": ("CWA_AGENT_MAX_TOOL_CALLS", 30),
    "reserve_model_calls": ("CWA_AGENT_RESERVE_MODEL_CALLS", 4),
    "reserve_tool_calls": ("CWA_AGENT_RESERVE_TOOL_CALLS", 6),
}


def saved_agent_limits():
    with Session(ub.session.get_bind()) as db:
        settings = db.get(ub.ReadingAssistantSettings, 1)
        return {name: getattr(settings, "agent_" + name) for name in AGENT_LIMITS} if settings else {}


def save_agent_limits(values):
    table = ub.ReadingAssistantSettings.__table__
    updates = {"agent_" + name: values.get(name) for name in AGENT_LIMITS}
    with Session(ub.session.get_bind()) as db, db.begin():
        db.execute(insert(table).values(id=1, chat_model="", **updates)
                   .on_conflict_do_update(index_elements=["id"], set_=updates))


def selected_chat_model():
    return chat_settings()[0]


def save_chat_model(model, max_output_tokens=None):
    table = ub.ReadingAssistantSettings.__table__
    values = {"chat_model": model, "max_output_tokens": max_output_tokens}
    with Session(ub.session.get_bind()) as db, db.begin():
        db.execute(insert(table).values(id=1, **values).on_conflict_do_update(index_elements=["id"], set_=values))


def gateway_request(operation, payload, timeout):
    token_file = _token_file()
    # Reader requests always use the administrator's saved inference settings.
    if operation in ("/reader/step", "/answer"):
        model, limit = chat_settings()
        payload = {key: value for key, value in payload.items() if key not in ("chat_model", "max_output_tokens")}
        if model:
            payload["chat_model"] = model
        if limit is not None and not token_file:
            payload["max_output_tokens"] = limit
    if not token_file:
        if not bedrock_configured():
            raise ValueError("Bedrock is not configured")
        if operation == "/models":
            return reader_bedrock.discover_models(timeout, selected_chat_model())
        return reader_bedrock.request(operation, payload, timeout)
    if operation == "/reader/step" and "tools" in payload.get("focus", {}):
        # The optional standalone inference service predates the named Bedrock catalog tool.
        focus = payload["focus"]
        names = ["external" if name == "search_zlibrary" else name for name in focus["tools"]]
        lookups = [{**item, "tool": "external"} if item.get("tool") == "search_zlibrary" else item
                   for item in payload.get("lookups", [])]
        payload = {**payload, "focus": {**focus, "tools": names}, "lookups": lookups}
    token = Path(token_file).read_text().strip()
    if len(token) < 32 or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError("Invalid inference service credential")
    with requests.Session() as session:
        session.trust_env = False
        try:
            response = session.post(GATEWAY + operation, json=payload, headers={"Authorization": "Bearer " + token},
                                    allow_redirects=False, timeout=(3, timeout))
        except requests.Timeout:
            raise ReaderError("timeout", "gateway_timeout") from None
        except requests.RequestException:
            raise ReaderError("provider", "gateway_connection") from None
        if response.status_code != 200:
            raise ReaderError("provider", f"gateway_http={response.status_code}")
        return response.json()


def configuration():
    if bedrock_enabled():
        return BEDROCK_EMBEDDINGS
    endpoint = os.getenv("CWA_NOTEBOOK_OLLAMA_URL", "").strip().rstrip("/")
    model = os.getenv("CWA_NOTEBOOK_OLLAMA_MODEL", "bge-m3").strip()
    try:
        url = urlsplit(endpoint)
    except ValueError:
        return None
    if url.scheme in {"http", "https"} and url.hostname and not (url.username or url.query or url.fragment) and model:
        return endpoint + "/api/embed", model


def _digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def rank_texts(user_id, candidates, phrase, limit):
    """Rank an already permission-filtered sequence of (reference, text) using cached unit vectors."""
    if not candidates:
        return []
    provider = configuration()
    if not provider:
        raise ValueError("No embedding provider configured")
    model_key = _digest("\n".join(provider))
    needle, = _embed(provider, [phrase], timeout=15)
    scored = []
    cache = ub.ReaderSearchEmbedding
    with Session(ub.session.get_bind()) as session:
        for start in range(0, len(candidates), 64):
            batch = candidates[start:start + 64]
            keys = [_digest(text) for _, text in batch]
            cached = dict(session.query(cache.content_key, cache.vector).filter(
                cache.user_id == user_id, cache.model_key == model_key, cache.content_key.in_(keys)).all())
            session.rollback()
            missing = {key: text for key, (_, text) in zip(keys, batch) if key not in cached}
            pending = list(missing)
            for i in range(0, len(pending), _batch_size):
                group = pending[i:i + _batch_size]
                vectors = _embed(provider, [missing[k] for k in group], timeout=45)
                records = []
                for key, vector in zip(group, vectors):
                    cached[key] = vector.tobytes()
                    records.append(dict(user_id=user_id, model_key=model_key, content_key=key, vector=cached[key]))
                session.execute(insert(cache).on_conflict_do_nothing(), records)
                session.commit()
            for key, (reference, _) in zip(keys, batch):
                vector = array("f", cached[key])
                if len(vector) != len(needle):
                    raise ValueError("Embedding dimensions changed")
                score = sum(a * b for a, b in zip(vector, needle))
                if score >= _minimum_similarity:
                    scored.append((score, reference))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [ref for _, ref in scored[:limit]]


def _passage(entry):
    return "\n\n".join(entry.annotation[name].strip()[:3200] for name in ("note", "text")).strip()


def _embed(provider, inputs, timeout):
    endpoint, model = provider
    payload = {"model": model, "input": inputs}
    if provider == BEDROCK_EMBEDDINGS:
        result = gateway_request("/embeddings", payload, timeout)
    else:
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(endpoint, json=payload,
                                    allow_redirects=False, timeout=(3, timeout))
            if response.status_code != 200:
                raise ValueError("Embedding service refused the request")
            result = response.json()
    vectors = result.get("embeddings") if isinstance(result, dict) else None
    if not isinstance(vectors, list) or len(vectors) != len(inputs):
        raise ValueError("Invalid embedding response")
    normalized = []
    for vector in vectors:
        if (not isinstance(vector, list) or not 0 < len(vector) <= 4096
                or any(type(value) not in (float, int) or not isfinite(value) for value in vector)):
            raise ValueError("Invalid embedding vector")
        norm = sqrt(sum(value * value for value in vector))
        if not norm or not isfinite(norm):
            raise ValueError("Invalid embedding magnitude")
        normalized.append(array("f", (value / norm for value in vector)))
    return normalized


def _indexed(query):
    return query.add_entity(ub.ReadingNotebookEmbedding).outerjoin(
        ub.ReadingNotebookEmbedding, ub.ReadingNotebookEmbedding.entry_id == ub.ReadingNotebookEntry.id)


def _is_current(cached, model_key, passage_key):
    return cached is not None and cached.model_key == model_key and cached.passage_key == passage_key


def _write_batch(db, provider, model_key, batch):
    vectors = _embed(provider, [passage for _, passage, _ in batch], timeout=60)
    values = [
        dict(entry_id=entry_id, model_key=model_key, passage_key=key, vector=vector.tobytes())
        for (entry_id, _, key), vector in zip(batch, vectors)
    ]
    table = ub.ReadingNotebookEmbedding.__table__
    statement = insert(table)
    db.execute(statement.on_conflict_do_update(
        index_elements=["entry_id"], set_={
            field: statement.excluded[field] for field in ("model_key", "passage_key", "vector")
        },
    ), values)
    db.commit()


def _index(user_id, provider, model_key):
    db = ub.init_db_thread()
    try:
        after = 0
        while True:
            query = db.query(ub.ReadingNotebookEntry).filter_by(user_id=user_id)
            rows = (_indexed(query).filter(ub.ReadingNotebookEntry.id > after)
                    .order_by(ub.ReadingNotebookEntry.id).limit(_batch_size).all())
            if not rows:
                return
            after = rows[-1][0].id
            batch = []
            for entry, cached in rows:
                passage = _passage(entry)
                key = _digest(passage)
                if not _is_current(cached, model_key, key):
                    batch.append((entry.id, passage, key))
            db.rollback()
            if batch:
                _write_batch(db, provider, model_key, batch)
    finally:
        db.close()
        db.bind.dispose()


def _schedule(user_id, provider, model_key):
    global _job
    with _lock:
        if _job:
            owner, key, task = _job
            if not task.done():
                return "indexing" if (owner, key) == (user_id, model_key) else "busy"
            _job = None
            if task.exception():
                log.warning("Could not index reading notebook highlights")
                if (owner, key) == (user_id, model_key):
                    return "unavailable"
        _job = (user_id, model_key, _executor.submit(_index, user_id, provider, model_key))
        return "indexing"


def search(query, user_id, provider, phrase, wait_for_index=False):
    """Return ranked private entries or the state of their background index."""
    if not provider:
        return [], "unavailable"
    model_key = _digest("\n".join(provider))
    if query.with_entities(ub.ReadingNotebookEntry.id).first() is None:
        return [], None
    rows = _indexed(query).yield_per(_batch_size)
    if any(not _is_current(cached, model_key, _digest(_passage(entry))) for entry, cached in rows):
        if not wait_for_index:
            return [], _schedule(user_id, provider, model_key)
        query.session.rollback()
        _index(user_id, provider, model_key)
    try:
        needle, = _embed(provider, [phrase], timeout=15)
        ranked = []
        for entry, cached in rows:
            if not _is_current(cached, model_key, _digest(_passage(entry))):
                continue
            vector = array("f")
            vector.frombytes(cached.vector)
            if len(vector) != len(needle):
                raise ValueError("Embedding model dimensions changed")
            score = sum(a * b for a, b in zip(needle, vector))
            if score >= _minimum_similarity:
                ranked.append((score, entry))
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        return [entry for _, entry in ranked], None
    except (requests.RequestException, SQLAlchemyError, OSError, ValueError, OverflowError):
        log.warning("Could not search reading notebook highlights by concept")
        return [], "unavailable"

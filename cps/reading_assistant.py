# SPDX-License-Identifier: GPL-3.0-or-later
"""CWA authorizes and executes every lookup proposed by the stateless model."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import re
import os
from threading import BoundedSemaphore
from time import monotonic, time

from flask import abort, current_app, g, jsonify, request
from flask_babel import force_locale, gettext as _
from sqlalchemy import case
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from . import calibre_db, db, logger, notebook_semantic, reader_errors, reader_query, reader_tools, ub, zlibrary_catalog
from . import reader_recommendations
from .reader_markup import answer_blocks, source_for_reader
from .reading_notebook import valid_id

log = logger.create()
_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="reading-assistant")
_slots = BoundedSemaphore(3)
TOOLS = {
    "query_data": {"sql"},
    "library": {"query", "concept", "status", "language", "format", "shelf", "shared_by"},
    "similar": {"book_id"},
    "book": {"book_id"},
    "passages": {"query", "book_id"},
    "expand_passage": {"reference", "direction"},
    "notes": {"query", "limit", "mode", "title", "author", "chapter", "favorite", "start_date", "end_date"},
    "activity": {"period"},
    "search_zlibrary": {"query", "title", "author", "format", "language", "strict_format", "strict_language"},
    "search_books": {"query", "provider", "format", "language", "strict_format", "strict_language"},
}
SOURCE_TOOLS = {
    "library": {"library", "book", "similar", "passages", "expand_passage", "activity"},
    "notes": {"notes"},
    "external": {"search_zlibrary", "search_books"},
}


def _allowed_sources(payload):
    if "sources" in payload:
        return set(payload["sources"] or SOURCE_TOOLS)
    if payload.get("scope") == "notes":
        return {"notes", "external"} if payload.get("external") else {"notes"}
    return set(SOURCE_TOOLS) if payload.get("external", True) else {"library", "notes"}


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _text(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip()) and "\x00" not in value


def valid_payload(p):
    return (
        isinstance(p, dict)
        and set(p)
        <= {
            "question",
            "conversation",
            "external",
            "scope",
            "sources",
            "book_id",
            "uuid",
            "book_only",
            "through",
            "edition",
            "selection",
            "selection_chapter",
        }
        and _text(p.get("question"), 500)
        and valid_id(p.get("conversation"))
        and type(p.get("external", False)) is bool
        and p.get("scope", "library") in ("library", "notes")
        and (
            "sources" not in p
            or ("scope" not in p and "external" not in p
                and isinstance(p["sources"], list) and len(p["sources"]) <= len(SOURCE_TOOLS)
                and all(isinstance(s, str) and s in SOURCE_TOOLS for s in p["sources"])
                and len(set(p["sources"])) == len(p["sources"]))
        )
        and ("book_only" not in p or (p["book_only"] is True and "through" in p and p.get("sources") == ["library"]
                                      and "selection" not in p))
        and ("selection" not in p or _text(p["selection"], 2000))
        and ("selection_chapter" not in p or ("selection" in p and _text(p["selection_chapter"], 160)))
        and (
            ("book_id" not in p and "uuid" not in p)
            or (_positive(p.get("book_id")) and _text(p.get("uuid"), 128))
        )
        and (
            ("through" not in p and "edition" not in p)
            or ("book_id" in p and _positive(p.get("through")) and valid_id(p.get("edition")))
        )
    )


def _bibliography(cards):
    return [
        {k: c[k] for k in ("title", "authors", "author") if c.get(k)}
        for c in cards if c.get("kind") in ("book", "external", "bibliography") and c.get("title")
    ]


def _catalog_query(payload, query, bibliography):
    # Never relay model-generated text from a context containing private notes, EPUBs or past answers.
    term = query.casefold().strip()
    if term in payload["question"].casefold():
        return query.strip()
    if "external" in payload:  # Older clients opted in to a literal lookup only.
        raise ValueError("Unknown catalog term")
    for book in bibliography:
        title = book["title"]
        author = book.get("authors") or book.get("author") or ""
        if term in (title.casefold(), author.casefold(), f"{title} {author}".casefold()):
            return query.strip()
    if reader_recommendations.asks_for_books(payload["question"]):
        return None  # Resolve new suggestions together, by title and author.
    # Independently verify a new term without disclosing the proposed text. A
    # different guess is not permission to search for a different book.
    packet = dict(question=payload["question"], focus={"catalog_query": True, "titles": bibliography[-16:]},
                  history=[], evidence=[], lookups=[], external=True, finish=False)
    reply = notebook_semantic.gateway_request("/reader/step", packet, 42)
    args = reply.get("arguments")
    term = args.get("query") if reply.get("tool") in ("external", "search_zlibrary") and isinstance(args, dict) else None
    if (_text(term, 160) and len(term.split()) <= 14 and re.fullmatch(r"[\w\s.,'’&:!?()–—-]+", term)
            and term.casefold().split() == query.casefold().split()):
        return term.strip()
    return None


def _edition_filters(args):
    filters = {}
    for field in ("language", "format"):
        if field in args:
            value = args[field]
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Invalid catalog filter")
            value = value.strip().lower()
            if field == "language":
                value = reader_recommendations.language_name(value)
                if value not in dict(zlibrary_catalog.filter_options()["languages"]):
                    raise ValueError("Unknown catalog language")
            elif value not in zlibrary_catalog.SEARCH_FORMATS:
                raise ValueError("Unknown catalog format")
            filters[field] = value
        strict = args.get("strict_" + field, False)
        if type(strict) is not bool or (strict and field not in filters):
            raise ValueError("Invalid required catalog filter")
        if strict:
            filters["strict_" + field] = True
    return filters


def _search_zlibrary(tools, args, bibliography, lookups, local_first):
    query = args["query"].strip()
    filters = _edition_filters(args)
    if local_first:
        # A previous library lookup may have been broad or filtered.
        matches = tools.exact_title(query)
        if not matches:
            for book in bibliography:
                author = book.get("authors") or book.get("author")
                if author and f"{book['title']} {author}".casefold() == query.casefold():
                    matches = [c for c in tools.exact_title(book["title"]) if c["authors"].casefold() == author.casefold()]
                    if matches:
                        break
        matches = [c for c in matches if reader_recommendations.allowed_local_edition(c, filters)]
        if args.get("title") and args.get("author"):
            matches = [c for c in matches if reader_recommendations.matches(args, c)]
        if matches:
            return matches, dict(tool="library", query=query, found_before_external=True, status="already_in_library")
    term = _catalog_query(tools.payload, query, bibliography)
    if term is None:
        return [], dict(tool="search_zlibrary", status="needs_public_title",
                        next_step="Provide title and author in answer.recommendations, or ask which title the reader means.")
    work = None
    if "title" in args:
        # The shorter search must come from the already authorized public query.
        title = args["title"].strip()
        if not re.search(r"(?<!\w)" + re.escape(title) + r"(?!\w)", term, re.I):
            raise ValueError("Title outside catalog query")
        work = dict(title=title, author=args.get("author", "").strip())
        if local_first:
            owned = [c for c in tools.exact_title(title) if reader_recommendations.matches(work, c)
                     and reader_recommendations.allowed_local_edition(c, filters)]
            if owned:
                return owned, dict(tool="library", query=title, found_before_external=True, status="already_in_library")
    for previous in lookups:
        if (previous.get("tool") == "search_zlibrary" and previous.get("query", "").casefold() == term.casefold()
                and previous.get("work") == work
                and previous.get("language", "") == filters.get("language", "")
                and previous.get("format", "epub") == filters.get("format", "epub")
                and previous.get("strict_language") == filters.get("strict_language")
                and previous.get("strict_format") == filters.get("strict_format")):
            return [], dict(previous)
    hits = tools.external(query=term, work=work, **filters)
    result = dict(tool="search_zlibrary", query=term, status="found" if hits else "no_match", **filters)
    if work:
        result["work"] = work
    return hits, result


def _invoke(tools, name, args, allowed, bibliography, lookups, local_first, anchors):
    if (
        not isinstance(name, str)
        or name not in allowed
        or not isinstance(args, dict)
        or set(args) - TOOLS[name]
    ):
        raise ValueError("Unknown operation")
    for key, value in args.items():
        if name in ("search_zlibrary", "search_books") and key in ("strict_format", "strict_language"):
            if type(value) is not bool:
                raise ValueError("Invalid catalog filter")
            continue
        if key == "favorite" and type(value) is bool:
            continue
        if key == "sql" and name == "query_data" and _text(value, 4000):
            continue
        if name == "notes" and key == "limit":
            if type(value) is not int or not 1 <= value <= 10:
                raise ValueError("Invalid note limit")
            continue
        if name == "notes" and key == "query" and value == "":
            continue
        if not (_positive(value) if key == "book_id" else _text(value, 200)):
            raise ValueError("Invalid argument")
    if (name in ("similar", "book") and "book_id" not in args) or (name in ("search_zlibrary", "search_books") and "query" not in args):
        raise ValueError("Missing argument")
    if args.get("period", "month") not in ("month", "year", "all") or args.get("status", "unread") not in (
        "finished",
        "in_progress",
        "unread",
    ):
        raise ValueError("Invalid filter")
    if name == "expand_passage":
        ref, direction = args.get("reference"), args.get("direction", "around")
        if ref not in anchors or direction not in ("around", "before", "after"):
            raise ValueError("Unknown passage reference or direction")
        hits = tools.expand_passage(anchors[ref], direction)
        return hits, dict(tool=name, status="found" if hits else "boundary_or_unavailable")
    if name == "query_data":
        if not _text(args.get("sql"), 4000):
            raise ValueError("Missing query")
        return reader_query.run(tools, reader_query.tables_for(_allowed_sources(tools.payload), tools.payload), args["sql"])
    if name == "notes":
        if "favorite" in args and type(args["favorite"]) is not bool:
            raise ValueError("Invalid favorite flag")
        if args.get("mode", "hybrid") not in ("words", "concept", "hybrid"):
            raise ValueError("Invalid note search mode")
        hits, outcome = tools.notes(**args)
        return hits, dict(tool=name, **outcome)
    if name == "search_zlibrary":
        return _search_zlibrary(tools, args, bibliography, lookups, local_first)
    if name == "search_books":
        from . import reader_catalogs

        filters = _edition_filters(args)
        term = _catalog_query(tools.payload, args["query"], bibliography)
        if term is None:
            raise ValueError("Book catalog query needs public bibliographic terms")
        provider = args.get("provider", "openlibrary")
        # Avoid repeating both the public lookup and its Z-Library checks.
        if any(item.get("tool") == name and item.get("query") == term
               and item.get("provider") == provider and item.get("filters") == filters for item in lookups):
            return [], dict(tool=name, query=term, provider=provider, filters=filters, status="already_searched")
        hits, status = reader_catalogs.search(tools.user, term, provider)
        books = [dict(title=c["title"], author=c["author"]) for c in hits]
        # Catalog metadata never proves that a downloadable edition exists.
        # Resolve every returned work through the existing authenticated catalog;
        # only its real results can carry import tokens and render Z-Library tiles.
        checked = reader_recommendations.resolve(
            tools, books, hits, check_library=False, trace_ref="book-discovery", extra_editions=[], filters=filters)
        return hits, dict(tool=name, query=term, provider=provider, filters=filters, status=status,
                          books=[dict(title=b["title"], author=b["author"], outcome=b["outcome"]) for b in checked])
    lookup = {"tool": name}
    if name == "library" and args.get("query"):
        lookup["query"] = args["query"]
    return getattr(tools, name)(**args), lookup


def _remember_passage(card, anchors):
    locator = {k: card[k] for k in ("book_id", "uuid", "edition", "section", "offset", "chunk") if k in card}
    if "offset" in locator:
        locator["end"] = locator["offset"] + len(card["text"])
    ref = sha256(json.dumps(locator, sort_keys=True).encode()).hexdigest()[:16]
    anchors[ref] = dict(locator, title=card["title"], chapter=card["chapter"], preview=card["text"][:100])
    card["passage_ref"] = ref


def _evidence(card):
    return {k: v for k, v in card.items() if k not in ("uuid", "import_token", "import_block", "document", "key", "page", "description", "offset", "chunk", "edition")}


def converse(tools, history, trace, renew, include_transcript=False):
    from . import reader_agent
    if reader_agent.enabled():
        return reader_agent.converse(tools, history, trace, renew, include_transcript)
    return _legacy_converse(tools, history, trace, renew, include_transcript)


def _legacy_converse(tools, history, trace, renew, include_transcript=False):
    p = tools.payload
    sources = _allowed_sources(p)
    permitted = set().union(*(SOURCE_TOOLS[source] for source in sources))
    question = p["question"].casefold()
    named_catalog = re.search(r"\bz[ -]?lib(?:rary)?\b", question)
    search_request = re.search(r"\b(?:cerc\w*|trov\w*|scaric\w*|search|find|look up|download)\b", question)
    negated = re.search(r"\b(?:non|senza|not|never|without|don't|avoid)\b", question)
    suggesting = reader_recommendations.asks_for_books(question)
    catalog_requested = ("external" in sources and not suggesting
                         and (sources == {"external"} or bool(named_catalog and search_request and not negated)))
    local_first = not catalog_requested and "library" in sources and "external" in sources and "external" not in p
    focus = {"sources": sorted(sources), "library_first": local_first, "catalog_requested": catalog_requested}
    tables = reader_query.tables_for(sources, p)
    if p.get("book_only"):
        permitted = {"passages", "expand_passage"}
        focus["book_only"] = True
    elif tables:
        permitted.add("query_data")
        focus["query_tables"] = {t: reader_query.SCHEMA[t] for t in sorted(tables)}
    cards = []
    if "book_id" in p:
        found = tools.book(p["book_id"])
        if not found or found[0]["uuid"] != p["uuid"]:
            return {"state": "unavailable_book"}
        if "library" in sources:
            cards.extend(found)
        focus.update(book_id=p["book_id"], title=found[0]["title"], through_section=p.get("through"))
    if "selection" in p and "library" in sources:
        passage, = tools.passages()
        if "book_id" in p:
            passage.update(title=focus["title"], book_id=p["book_id"], uuid=p["uuid"])
        if p.get("selection_chapter"):
            passage["chapter"] = p["selection_chapter"]
        cards.append(passage)
    # An old answer can contain details of a share that has since been revoked.
    editions = {tuple(ref) for turn in history for ref in turn.get("editions", [])}
    scopes = {turn["catalog_scope"] for turn in history if turn.get("catalog_scope")}
    if (len(editions) > 96 or not tools.can_revisit(editions)
            or (scopes and scopes != {reader_query.catalog_scope(tools)})):
        editions.clear()
        history = []
    else:
        tools.query_catalog_scopes.update(scopes)
    if "book_id" in p:
        editions.add((p["book_id"], p["uuid"], False))
    anchors = {ref: anchor for turn in history for ref, anchor in turn.get("anchors", {}).items()} if "library" in sources else {}
    if anchors:
        focus["recent_passages"] = [dict(reference=ref, title=a["title"], chapter=a["chapter"], preview=a["preview"])
                                    for ref, a in anchors.items()]
    transcript = {}
    if include_transcript:
        transcript["previous_turns"] = [dict(question=t["question"], answer=t["answer"], sources=t.get("sources", []),
                                             catalog_results=t.get("catalog_results", []), catalog_groups=t.get("catalog_groups", []))
                                        for t in history]
    # Preserve compact source references so a follow-up can reopen the same passage.
    previous_titles = [book for turn in history for book in turn.get("suggested_books", [])]
    history = [dict(question=t["question"], answer=t["answer"][:1400], sources=[
        {k: c[k] for k in ("number", "kind", "title", "chapter", "authors", "author", "book_id", "passage_ref") if k in c}
        for c in t.get("sources", [])]) for t in history]
    previous_titles += _bibliography(c for turn in history for c in turn.get("sources", []))
    packet = dict(question=p["question"], focus=focus, history=history, lookups=[])
    resolve_suggestions = "external" in sources and "external" not in p
    own_library = re.search(r"\b(?:mia (?:libreria|biblioteca|collezione)|miei (?:libri|scaffali)|my (?:library|shelves|books))\b", question)
    new_only = resolve_suggestions and suggesting and (
        bool((named_catalog or (search_request and not own_library)) and not negated)
        or bool(re.search(r"\b(?:che non (?:ho|possiedo)|not (?:in my library|already owned))\b", question)
                and not re.search(r"\b(?:senza|without|never|avoid|non (?:cercare|usare))\b", question))
    )
    if resolve_suggestions:
        focus["resolve_suggestions"] = True
    # A recommendation made on the final step still gets one synthesis with the verified editions.
    extra_editions = []
    discovery_editions = []
    for step in range(7):
        trace.update(stage="model", step=step + 1, tool="-")
        allowed = permitted.copy()
        focus["tools"] = sorted(allowed)
        packet.update(
            evidence=[dict(number=i, **_evidence(c)) for i, c in enumerate(cards, 1)],
            external="search_zlibrary" in allowed, finish=step >= 5 or "recommendation_results" in focus
        )
        tools.session.rollback()
        if tools.catalogue.session is not None:
            tools.catalogue.session.rollback()
        if not renew():
            return None
        reply = notebook_semantic.gateway_request("/reader/step", packet, 42)
        name, args = reply.get("tool"), reply.get("arguments")
        if name == "external":  # Earlier inference gateways use this name.
            name = "search_zlibrary"
        trace["tool"] = name if isinstance(name, str) and (name == "answer" or name in TOOLS) else "unknown"
        if name == "answer" and isinstance(args, dict) and _text(args.get("text"), 12000):
            if len(tools.query_catalog_scopes) > 1:
                return {"state": "unavailable_book"}
            answer = args["text"].strip()
            if (resolve_suggestions and "recommendation_results" not in focus and (
                args.get("recommendations") or new_only or ("recommendations" not in args and not catalog_requested
                    and reader_recommendations.needs_shortlist(question, answer, cards))
            )):
                try:
                    filters = _edition_filters(args)
                except ValueError:
                    focus["edition_filter_feedback"] = ("Use a supported catalog format and the English name of the "
                                                        "edition language. Only require a filter the reader insists on.")
                    continue
                bibliography = previous_titles + _bibliography(cards)
                books = reader_recommendations.shortlist(p["question"], args.get("recommendations"), bibliography,
                                                         private_context=bool(history or cards or packet["lookups"]))
                options = dict(check_library="library" in sources, trace_ref=trace["ref"], filters=filters,
                               extra_editions=extra_editions, new_only=new_only)
                results = reader_recommendations.resolve(tools, books, cards, **options)
                if books and new_only and not results:
                    # All suggestions were already owned. Give discovery one bounded
                    # chance to fill the list with different verified works.
                    alternatives = reader_recommendations.shortlist(p["question"], [], bibliography + books, private_context=True)
                    results = reader_recommendations.resolve(tools, alternatives, cards, **options)
                focus["recommendation_results"] = results
                continue
            if (catalog_requested and not cards and "recommendation_results" not in focus and packet["lookups"]
                    and all(item.get("problem") for item in packet["lookups"])):
                with force_locale(tools.user.locale or "en"):
                    answer = _(packet["lookups"][-1]["problem"])
            cited = list(dict.fromkeys(int(x) for x in re.findall(r"\[(\d{1,3})\]", answer)))
            if any(i < 1 or i > len(cards) for i in cited):
                if step < 5 and "citation_feedback" not in focus:
                    focus["citation_feedback"] = "Revise the answer using only the supplied evidence numbers."
                    continue
                raise reader_errors.ReaderError("citation")
            editions.update(
                (c["book_id"], c["uuid"], c["kind"] == "passage") for c in cards if c.get("book_id")
            )
            edition_numbers = (i for i, c in enumerate(cards, 1) if c["kind"] == "external")
            if "recommendation_results" in focus:
                edition_numbers = dict.fromkeys(
                    [i for item in focus["recommendation_results"] for i in item["numbers"]
                     if cards[i - 1]["kind"] == "external"] + discovery_editions)
            catalog = [dict(number=i, **cards[i - 1]) for i in edition_numbers]
            included = {card["number"] for card in catalog}
            for extra in extra_editions:
                if extra not in cards:
                    cards.append(extra)
                number = cards.index(extra) + 1
                if number not in included:
                    catalog.append(dict(number=number, **extra))
                    included.add(number)
            groups = reader_recommendations.group_editions(tools.user, catalog, focus.get("recommendation_results", []))
            return dict(
                state="ready",
                anchors={c["passage_ref"]: anchors[c["passage_ref"]] for c in cards if c.get("passage_ref")},
                answer=answer,
                suggested_books=[dict(title=b["title"], author=b["author"]) for b in focus.get("recommendation_results", [])],
                editions=sorted(editions),
                catalog_scope=next(iter(tools.query_catalog_scopes), None),
                sources=[dict(number=i, **cards[i - 1]) for i in cited],
                catalog_results=catalog, catalog_groups=groups,
                **transcript,
            )
        if packet["finish"]:
            break
        trace["stage"] = "tool"
        started = monotonic()
        try:
            hits, result = _invoke(
                tools, name, args, allowed, previous_titles + _bibliography(cards), packet["lookups"], local_first, anchors
            )
            indexes = []
            for card in hits:
                if card.get("kind") == "passage" and card.get("edition"):
                    _remember_passage(card, anchors)
                if card not in cards and len(cards) < 24:
                    cards.append(card)
                if card in cards:
                    indexes.append(cards.index(card) + 1)
                else:
                    result["more"] = True
            result.setdefault("numbers", indexes)
            if name == "search_books":
                discovery_editions.extend(i for i in indexes if cards[i - 1]["kind"] == "external")
            packet["lookups"].append(result)
            log.info("Reading assistant ref=%s step=%d tool=%s status=%s sources=%d elapsed_ms=%d",
                     trace["ref"], step + 1, trace["tool"], result.get("status", "completed"),
                     len(indexes), (monotonic() - started) * 1000)
        except (ValueError, OSError, zlibrary_catalog.CatalogError) as error:
            failure = dict(tool=trace["tool"], unavailable=True)
            if isinstance(error, zlibrary_catalog.CatalogError):
                zlibrary_catalog.log_search_failure(error, trace["ref"])
                failure["problem"] = reader_recommendations.catalog_problem(error)
            else:
                reader_errors.record(error=error, **trace)
            packet["lookups"].append(failure)
    raise reader_errors.ReaderError("lookup_limit")


def _work(app, user_id, channel, rid, lease):
    session = None
    trace = dict(ref=rid[:12], stage="load")
    started = monotonic()
    try:
        session = ub.init_db_thread()
        with app.test_request_context():
            working = session.query(ub.ReadingAssistantSession).filter_by(
                user_id=user_id, channel=channel, request_id=rid, state="working")
            row = working.filter_by(updated=lease).first()
            if not row:
                return
            payload, history = row.payload, row.history

            def renew():
                # A multi-step reasoning model can outlive the stale-job timeout while still working.
                nonlocal lease
                now = int(time())
                if now - lease < 120:
                    return True
                updated = working.filter_by(updated=lease).update(dict(updated=now), synchronize_session=False)
                session.commit()
                if updated:
                    lease = now
                return bool(updated)

            try:
                user = session.get(ub.User, user_id)
                if not user or user.role_anonymous():
                    raise ValueError("Reader unavailable")
                g.flask_httpauth_user = user
                catalogue = db.CalibreDB()
                if db.CalibreDB.session_factory is not None:
                    catalogue.init_session()
                result = converse(reader_tools.ReaderTools(session, catalogue, user, payload), history, trace, renew,
                                  include_transcript=channel in ("web", "kindle"))
                if result is None:
                    return
            except Exception as exc:
                code = reader_errors.record(error=exc, **trace)
                result = {"state": "failed", "error_code": code}
            session.rollback()
            trace["stage"] = "save"
            state = result.pop("state")
            working.filter_by(updated=lease).update(
                dict(state=state, result=result, updated=int(time())), synchronize_session=False
            )
            session.commit()
            log.info("Reading assistant ref=%s channel=%s state=%s elapsed_ms=%d", trace["ref"], channel, state,
                     (monotonic() - started) * 1000)
    except Exception as exc:
        reader_errors.record(error=exc, **trace)
        if session is not None:
            # Keep the original lease guard even when a transient DB error interrupted the worker.
            session.rollback()
            session.query(ub.ReadingAssistantSession).filter_by(
                user_id=user_id, channel=channel, request_id=rid, updated=lease, state="working"
            ).update(dict(state="failed", result={"error_code": "internal"}, updated=int(time())))
            session.commit()
    finally:
        if session is not None:
            session.close()
            session.bind.dispose()
        _slots.release()


def _history(old, payload):
    boundary = ("book_only", "conversation", "book_id", "uuid", "through", "edition", "selection", "selection_chapter")
    if not old or any(old.payload.get(k) != payload.get(k) for k in boundary):
        return []
    if (payload.get("book_id") or payload.get("selection")) and _notes_in_book(old.payload) and not _notes_in_book(payload):
        return []
    history = list(old.history)
    if old.state == "ready":
        history.append(
            dict(
                question=old.payload["question"],
                answer=old.result["answer"],
                sources=old.result.get("sources", []),
                catalog_results=old.result.get("catalog_results", []),
                anchors=old.result.get("anchors", {}),
                catalog_groups=old.result.get("catalog_groups", []),
                suggested_books=old.result.get("suggested_books", []),
                editions=old.result.get("editions", []),
                catalog_scope=old.result.get("catalog_scope"),
                agent_state=old.result.get("_agent_state"),
            )
        )
    return history[-4:]


def _notes_in_book(payload):
    return payload.get("scope") == "notes" or "notes" in (payload.get("sources") or [])


def response(user, channel, rid):
    if user.role_anonymous():
        abort(403)
    if not valid_id(rid):
        abort(400)
    payload = None
    if request.method == "PUT":
        if request.content_length is None or request.content_length > 24000:
            abort(413)
        payload = request.get_json(silent=True)
        if not valid_payload(payload):
            abort(400)
    state = lookup(user.id, channel, rid, payload)
    state.pop("_agent_state", None)
    state.pop("suggested_books", None)
    state.pop("anchors", None)
    editions = state.pop("editions", [])
    scope = state.pop("catalog_scope", None)
    if editions or scope:
        try:
            g.flask_httpauth_user = user._get_current_object() if hasattr(user, "_get_current_object") else user
            calibre_db.ensure_session()
            tools = reader_tools.ReaderTools(ub.session, calibre_db, user, {})
            if not tools.can_revisit(editions) or (scope and scope != reader_query.catalog_scope(tools)):
                state = {"state": "unavailable_book"}
        except Exception as exc:
            state = {"state": "failed", "error_code": reader_errors.record(rid[:12], exc, "verify_sources")}
    rich = channel == "web" or (channel == "kindle" and request.args.get("format") == "rich")
    if channel in ("web", "kindle") and state["state"] == "ready":
        for turn in [state, *(state.get("previous_turns", []) if rich else [])]:
            turn["sources"] = [source_for_reader(card, rich) for card in turn.get("sources", [])]
            if rich:
                turn["blocks"] = answer_blocks(turn["answer"], turn["sources"])
    if not rich and channel == "kindle" and "previous_turns" in state:
        # Older plugins have a smaller response limit and display only the transcript.
        state["previous_turns"] = [dict(question=t["question"], answer=t["answer"]) for t in state["previous_turns"]]
    if not rich:
        state.pop("catalog_results", None)
        state.pop("catalog_groups", None)
    if channel == "connector":
        for card in state.get("sources", []):
            card.pop("import_token", None)
            if card.get("kind") == "analysis" and "rows" in card:
                card["text"] = json.dumps({k: card[k] for k in ("columns", "rows")}, ensure_ascii=False)
    if state["state"] == "failed":
        state.update(reference=rid[:12], message=reader_errors.message(state.get("error_code")))
    result = jsonify(version=1, **state)
    result.headers["Cache-Control"] = "private, no-store"
    return result


def lookup(user_id, channel, rid, payload):
    table = ub.ReadingAssistantSession
    now = int(time())
    with Session(ub.session.get_bind()) as session:
        old = session.get(table, (user_id, channel))
        if (
            channel == "connector"
            and payload
            and old
            and old.payload["conversation"] == payload["conversation"]
            and "book_id" not in payload
        ):
            # SynoAI sends only the new question; keep the explicitly chosen book boundary in CWA.
            payload = {
                **{k: old.payload[k] for k in ("book_id", "uuid", "through", "edition") if k in old.payload},
                **payload,
            }
        if old and old.request_id == rid:
            if payload is not None and old.payload != payload:
                return {"state": "conflict"}
            if old.state != "working" or old.updated > now - 600:
                return dict(state=old.state, **(old.result or {}))
            payload = old.payload
        elif payload is None:
            return {"state": "missing"}
        if not notebook_semantic.bedrock_enabled():
            return {"state": "not_configured"}
        if not _slots.acquire(blocking=False):
            return {"state": "busy"}
        submitted = False
        try:
            data = dict(
                request_id=rid,
                payload=payload,
                history=_history(old, payload),
                updated=now,
                state="working",
                result=None,
            )
            stmt = insert(table).values(user_id=user_id, channel=channel, **data)
            if old:
                if old.state == "working" and old.updated > now - 600:
                    return {"state": "busy"}
                stmt = stmt.on_conflict_do_update(
                    index_elements=["user_id", "channel"],
                    set_=data,
                    where=(table.request_id == old.request_id)
                    & (table.updated == old.updated)
                    & (table.state == old.state),
                )
            else:
                stmt = stmt.on_conflict_do_nothing()
            changed = session.execute(stmt).rowcount
            if changed and (old is None or old.request_id != rid):
                quota = ub.ReadingAssistantQuota
                hour = now // 3600
                try:
                    limit = max(1, int(os.getenv("CWA_READER_QUESTIONS_PER_HOUR", "30")))
                except ValueError:
                    limit = 30
                usage = insert(quota).values(user_id=user_id, hour=hour, count=1)
                allowed = session.execute(
                    usage.on_conflict_do_update(
                        index_elements=["user_id"],
                        set_={"hour": hour, "count": case((quota.hour == hour, quota.count + 1), else_=1)},
                        where=(quota.hour != hour) | (quota.count < limit),
                    )
                ).rowcount
                if not allowed:
                    session.rollback()
                    return {"state": "limited"}
            session.commit()
            if not changed:
                return {"state": "busy"}
            _pool.submit(_work, current_app._get_current_object(), user_id, channel, rid, now)
            submitted = True
            return {"state": "working"}
        finally:
            if not submitted:
                _slots.release()

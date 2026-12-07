# SPDX-License-Identifier: GPL-3.0-or-later

import re
import secrets
from hashlib import sha256
import unicodedata
from itertools import islice

from flask import Blueprint, Response, abort, flash, jsonify, redirect, request, stream_with_context, url_for
from flask_babel import gettext as _
from sqlalchemy import func, or_
from sqlalchemy.dialects.sqlite import insert
from requests import RequestException

from . import csrf, notebook_semantic, reading_activity, ub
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
    if request.args.get("mode") == "concept":
        terms["mode"] = "concept"
    if request.args.get("favorites") == "1":
        terms["favorites"] = "1"
    document = request.args.get("document", "")
    if valid_id(document):
        terms["document"] = document
        if request.args.get("chapter_document", document) == document:
            selected = request.args.get("chapter_scope", "")
            chapter = selected[1:] if selected.startswith(":") else request.args.get("chapter", "")
            if chapter and len(chapter) <= 1024:
                terms["chapter"] = chapter
            elif selected == ":" or request.args.get("untitled") == "1":
                terms["untitled"] = "1"
    return terms


def _results(terms):
    entry = ub.ReadingNotebookEntry
    query = _entries(current_user.id)
    if terms["q"] and terms.get("mode") != "concept":
        query = query.filter(entry.search_text.contains(_fold(terms["q"]), autoescape=True))
    if "favorites" in terms:
        query = query.filter_by(favorite=True)
    if "document" in terms:
        query = query.filter_by(document=terms["document"])
    if "chapter" in terms or "untitled" in terms:
        query = query.filter(entry.annotation["chapter"].as_string() == terms.get("chapter", ""))
    return query.order_by(entry.modified_at.desc(), entry.id.desc())


def _browse_options(terms):
    entry = ub.ReadingNotebookEntry
    own = _entries(current_user.id)
    title = func.max(entry.title).label("title")
    books = own.with_entities(entry.document, title).group_by(entry.document).order_by(func.lower(title)).all()
    chapters = []
    if "document" in terms:
        field = entry.annotation["chapter"].as_string()
        chapters = [name for (name,) in own.filter_by(document=terms["document"]).with_entities(field)
                    .distinct().order_by(func.lower(field)).all()]
    return books, chapters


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
    offset = (page - 1) * PAGE_SIZE
    query = _results(terms)
    provider = notebook_semantic.configuration()
    search_state = None
    if terms.get("mode") == "concept" and terms["q"]:
        matches, search_state = notebook_semantic.search(query, current_user.id, provider, terms["q"])
        entries = matches[offset:offset + PAGE_SIZE + 1]
    else:
        entries = query.offset(offset).limit(PAGE_SIZE + 1).all()
    books, chapters = _browse_options(terms)
    return render_title_template(
        "reading_notebook.html", title=_("Reading Notebook"), page="reading-notebook",
        entries=entries[:PAGE_SIZE], filters=terms, current_page=page, has_next=len(entries) > PAGE_SIZE,
        books=books, chapters=chapters, concept_search=bool(provider), search_state=search_state,
    )


@notebook.route("/reading-assistant/access", methods=["GET", "POST"], defaults={"general": True})
@notebook.route("/reading-notebook/access", methods=["GET", "POST"], defaults={"general": False})
@login_required
def connector_access(general=False):
    if current_user.role_anonymous():
        abort(403)
    table = ub.ReadingAssistantAccess if general else ub.ReadingNotebookAccess
    token = None
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            token = secrets.token_urlsafe(32)
            stmt = insert(table).values(user_id=current_user.id, digest=sha256(token.encode()).hexdigest())
            ub.session.execute(stmt.on_conflict_do_update(index_elements=["user_id"], set_={"digest": stmt.excluded.digest}))
        elif action == "revoke":
            ub.session.query(table).filter_by(user_id=current_user.id).delete()
        else:
            abort(400)
        ub.session.commit()
    return render_title_template("reading_notebook_access.html", title=_("SynoAI access"), page="reading-notebook",
                                 token=token, general=general, enabled=ub.session.get(table, current_user.id) is not None)


def search_response(user_id, channel, request_id):
    from . import notebook_assistant
    if not valid_id(request_id):
        abort(400)
    question = None
    if request.method == "PUT":
        if request.content_length is None or request.content_length > 2048:
            abort(413)
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"question"} or not isinstance(body["question"], str):
            abort(400)
        question = body["question"].strip()
        if not 1 <= len(question) <= 250 or any(ord(c) < 32 for c in question):
            abort(400)
    result = notebook_assistant.lookup(user_id, channel, request_id, question)
    if channel == "kindle" and result.get("answer") and request.args.get("format") == "rich":
        from .reader_markup import answer_blocks
        result["blocks"] = answer_blocks(result["answer"], [dict(number=i) for i in range(1, len(result["sources"]) + 1)])
    response = jsonify(version=1, **result)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@notebook.route("/reading-notebook/connector/search/<request_id>", methods=["GET", "PUT"])
@csrf.exempt
def connector_search(request_id):
    return search_response(_connector_user(ub.ReadingNotebookAccess).id, "connector", request_id)


def _connector_user(grant):
    header = request.headers.get("Authorization", "")
    if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", header):
        abort(401)
    digest = sha256(header[7:].encode()).hexdigest()
    user = (ub.session.query(ub.User).join(grant)
            .filter(grant.digest == digest).first())
    if not user or user.role_anonymous():
        abort(401)
    return user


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
    terms = _filters()
    query = _results(terms)
    if terms.get("mode") == "concept" and terms["q"]:
        rows, search_state = notebook_semantic.search(
            query, current_user.id, notebook_semantic.configuration(), terms["q"])
        if search_state:
            return redirect(url_for("reading_notebook.index", **terms), code=303)
    else:
        rows = query.yield_per(100)

    def stream():
        yield "# " + _("Reading Notebook") + "\n"
        for row in rows:
            heading = " · ".join(part for part in (row.title, row.authors, row.annotation["chapter"]) if part)
            yield "\n## " + _markdown(" ".join(heading.splitlines())) + "\n\n"
            for line in row.annotation["text"].splitlines():
                yield "> " + _markdown(line) + "\n"
            if row.annotation["note"]:
                yield "\n" + "\n".join("> " + _markdown(line) for line in row.annotation["note"].splitlines()) + "\n"

    return Response(stream_with_context(stream()), mimetype="text/markdown", headers={
        "Content-Disposition": 'attachment; filename="reading-notebook.md"',
    })


@notebook.route("/reading-assistant/settings", methods=["GET", "POST"])
@login_required
def assistant_settings():
    if not current_user.role_admin():
        abort(403)
    from . import reader_agent, reader_bedrock, reader_epub_index, reader_errors, zlibrary_catalog
    agent_limits = reader_agent.call_limits()
    budget_error = None
    if request.method == "POST" and request.form.get("action") in ("save_agent_limits", "reset_agent_limits"):
        if request.form["action"] == "reset_agent_limits":
            notebook_semantic.save_agent_limits({})
        else:
            agent_limits = {name: request.form.get(name, "").strip() for name in notebook_semantic.AGENT_LIMITS}
            if any(not re.fullmatch(r"[0-9]{1,10}", value) or int(value) > 2147483647
                   for value in agent_limits.values()):
                budget_error = _("Enter a whole number of zero or greater in every call-limit field. Zero disables that limit or reserve.")
            else:
                notebook_semantic.save_agent_limits({name: int(value) for name, value in agent_limits.items()})
        if budget_error is None:
            flash(_("Agent call limits saved. They apply to the next question."), "success")
            return redirect(url_for(".assistant_settings"), code=303)
    if request.method == "POST" and request.form.get("action") == "save_epub_index":
        mib = request.form.get("cache_mib", type=int)
        if mib is None or not 0 <= mib <= reader_epub_index.MAX_MIB:
            abort(400)
        reader_epub_index.save(request.form.get("index_epubs") == "on", mib)
        flash(_("EPUB search settings saved."), "success")
        return redirect(url_for(".assistant_settings"), code=303)
    index_enabled, cache_mib = reader_epub_index.settings()
    saved, token_limit = notebook_semantic.chat_settings()
    service = None
    tested = None
    error = budget_error
    status = 400 if budget_error else 200
    choice = saved
    if not notebook_semantic.bedrock_configured():
        error = error or _("Set AWS_BEARER_TOKEN_BEDROCK (your Bedrock API key) and CWA_AWS_REGION in the CWA container environment.")
    else:
        try:
            service = notebook_semantic.gateway_request("/models", {}, 4)
        except (OSError, ValueError, RequestException):
            error = error or _("Could not load the model catalog. Check the inference connection and credentials in the CWA container.")
    if service and request.method == "POST" and request.form.get("action") != "save_agent_limits":
        choice = request.form.get("model")
        action = request.form.get("action")
        valid_choices = service["models"] + ([""] if service["default"] else [])
        if choice not in valid_choices or action not in ("save", "test"):
            abort(400)
        sample = {"chat_model": choice or service["default"]}
        if service.get("supports_output_limit"):
            if "max_output_tokens" in request.form:
                value = request.form["max_output_tokens"].strip()
                if value and (not re.fullmatch(r"[0-9]{1,10}", value)
                              or not 1 <= int(value) <= reader_bedrock.MAX_OUTPUT_TOKENS):
                    error = _("Enter a positive whole number for the output token limit, or leave it blank for automatic.")
                    status = 400
                else:
                    token_limit = int(value) if value else None
            if token_limit is not None:
                sample["max_output_tokens"] = token_limit
        if not error:
            try:
                if action == "test" or service.get("region"):
                    reply = notebook_semantic.gateway_request("/test", sample, 40)
                    tested = reply["model"]
                if action == "save":
                    notebook_semantic.save_chat_model(choice, token_limit)
                    flash(_("Reading assistant settings saved."), "success")
                    return redirect(url_for(".assistant_settings"), code=303)
            except (OSError, ValueError, RequestException) as exc:
                reference = secrets.token_hex(6)
                code = reader_errors.record(reference, exc, "model_test")
                if code == "output_limit":
                    error = _("The test reached the output token limit. Try a higher value.")
                elif code == "model_request" and "max_output_tokens" in sample:
                    error = _("Bedrock rejected these settings. Check the maximum output tokens supported by the selected model, or try Automatic.")
                else:
                    error = reader_errors.message(code)
                error = f"{error} ({reference})"
    return render_title_template("reading_assistant_settings.html", title=_("Reading assistant settings"),
                                 page="cwa-settings", service=service, saved=saved, choice=choice,
                                 token_limit=token_limit, max_token_limit=reader_bedrock.MAX_OUTPUT_TOKENS,
                                 agent_runtime="Strands" if reader_agent.enabled() else "Legacy",
                                 agent_limits=agent_limits,
                                 error=error, tested=tested, catalog_configured=zlibrary_catalog.enabled(), index_enabled=index_enabled, cache_mib=cache_mib,
                                 max_cache_mib=reader_epub_index.MAX_MIB, index_status=reader_epub_index.status()), status


@notebook.route("/reading-assistant", methods=["GET", "POST"])
@login_required
def assistant():
    from . import calibre_db
    from .reading_assistant import SOURCE_TOOLS
    if current_user.role_anonymous():
        abort(403)
    book_id = request.args.get("book", type=int)
    book = calibre_db.get_filtered_book(book_id) if book_id else None
    if book_id and book is None:
        abort(404)
    scope = request.args.get("scope")
    sources = [scope] if scope in SOURCE_TOOLS else []
    if request.method == "POST":
        sources = request.form.getlist("source")
    question = request.form.get("query", "").strip()
    if len(question) > 500 or len(sources) > len(SOURCE_TOOLS) or any(s not in SOURCE_TOOLS for s in sources):
        abort(400)
    if request.form.get("catalog_search") == "1":
        return redirect(url_for("search.simple_search", query=question), code=303)
    selection = request.form.get("selection", "").strip()
    chapter = request.form.get("selection_chapter", "").strip()
    if selection and (not book or book.uuid != request.form.get("uuid")):
        abort(404)
    if len(selection) > 2000 or len(chapter) > 160 or (chapter and not selection):
        abort(400)
    selection_key = sha256((chapter + "\0" + selection).encode()).hexdigest()[:24] if selection else ""
    page = render_title_template("reading_assistant.html", title=_("Reading assistant"), page="reading-assistant",
                                 book=book, sources=list(dict.fromkeys(sources)), question=question,
                                 selection=selection, selection_chapter=chapter, selection_key=selection_key)
    return Response(page, headers={"Cache-Control": "private, no-store"}, mimetype="text/html")


@notebook.route("/reading-assistant/turn/<rid>", methods=["GET", "PUT"])
@login_required
def assistant_turn(rid):
    from . import reading_assistant
    return reading_assistant.response(current_user, "web", rid)


@notebook.route("/reading-assistant/connector/<rid>", methods=["GET", "PUT"])
@csrf.exempt
def connector_turn(rid):
    from . import reading_assistant
    return reading_assistant.response(_connector_user(ub.ReadingAssistantAccess), "connector", rid)


def assistant_sections(user, book_id, uuid=None):
    from . import calibre_db, reader_epub, reader_tools
    if user.role_anonymous():
        abort(403)
    payload = dict(book_id=book_id, uuid=uuid or request.args.get('uuid', ''))
    tools = reader_tools.ReaderTools(ub.session, calibre_db, user, payload)
    try:
        edition, sections, checksum = tools.sections(locations=request.args.get("locations") == "1")
    except (OSError, reader_epub.Unavailable):
        abort(404)
    response = jsonify(version=1, uuid=payload['uuid'], edition=edition, sections=sections, checksum=checksum)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@notebook.get("/reading-assistant/book/<int:book_id>/sections")
@login_required
def web_sections(book_id):
    return assistant_sections(current_user, book_id)


@notebook.get('/reading-assistant/source/<int:book_id>')
@login_required
def assistant_source(book_id):
    from . import calibre_db
    book = calibre_db.get_filtered_book(book_id)
    if not book or book.uuid != request.args.get('uuid'):
        abort(404)
    return redirect(url_for('web.show_book', book_id=book_id))


@notebook.get('/reading-assistant/connector/book/<int:book_id>/sections')
@csrf.exempt
def connector_sections(book_id):
    from flask import g
    from . import calibre_db
    user = _connector_user(ub.ReadingAssistantAccess)
    g.flask_httpauth_user = user
    book = calibre_db.get_filtered_book(book_id)
    if not book:
        abort(404)
    return assistant_sections(user, book_id, uuid=book.uuid)

# SPDX-License-Identifier: GPL-3.0-or-later
import json
import re
from time import sleep
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker, Session

from cps import calibre_db, constants, db, notebook_semantic, reader_tools, ub
from .test_reading_notebook import annotation, app_data, device, put

pytestmark = pytest.mark.unit


def test_admin_selects_and_tests_chat_model(app_data, tmp_path, monkeypatch):
    client, state = app_data
    state.get(ub.User, 1).role = constants.ROLE_ADMIN
    state.commit()
    key = tmp_path / "token"
    key.write_text("t" * 40)
    monkeypatch.setenv("CWA_INFERENCE_TOKEN_FILE", str(key))
    calls = []
    def post(session, url, json, **kwargs):
        calls.append((url.removeprefix(notebook_semantic.GATEWAY), json))
        reply = {"default": "first", "models": ["first", "second"]} if url.endswith("/models") else {"model": "second"}
        return SimpleNamespace(status_code=200, json=lambda: reply)
    monkeypatch.setattr(notebook_semantic.requests.Session, "post", post)
    path = "/reading-assistant/settings"
    admin = {"X-Test-User": "1"}
    assert client.get(path, headers={"X-Test-User": "2"}).status_code == 403
    assert calls == []
    page = client.get(path, headers=admin).text
    csrf_key = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
    assert '<option value="second"' in page
    assert 'name="max_output_tokens"' not in page  # The legacy service controls its own budget.
    form = dict(model="second", action="test", csrf_token=csrf_key)
    assert client.post(path, headers=admin, data={**form, "csrf_token": ""}).status_code == 400
    assert "Bedrock responded using second" in client.post(path, headers=admin, data=form).text
    assert calls[-1] == ("/test", {"chat_model": "second"}) and not notebook_semantic.selected_chat_model()
    assert client.post(path, headers=admin, data={**form, "model":"unknown", "action":"save"}).status_code == 400
    assert client.post(path, headers=admin, data={**form, "action":"save"}).status_code == 303
    assert "second</strong>" in client.get(path, headers=admin).text
    for operation in ["/reader/step", "/answer", "/embeddings"]:
        notebook_semantic.gateway_request(operation, {}, 1)
    assert calls[-3:] == [("/reader/step", {"chat_model":"second"}), ("/answer", {"chat_model":"second"}), ("/embeddings", {})]
    assert client.post(path, headers=admin, data={**form, "model":"", "action":"save"}).status_code == 303
    notebook_semantic.gateway_request("/reader/step", {}, 1)
    assert calls[-1] == ("/reader/step", {})


def test_token_limit_migrates_existing_model(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "app.db"))
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE reading_assistant_settings (id INTEGER PRIMARY KEY, chat_model TEXT NOT NULL)")
        conn.exec_driver_sql("INSERT INTO reading_assistant_settings VALUES (1, 'saved-model')")
    ub.migrate_reading_assistant_settings(engine)
    ub.migrate_reading_assistant_settings(engine)
    with Session(engine) as session:
        settings = session.get(ub.ReadingAssistantSettings, 1)
        assert (settings.chat_model, settings.max_output_tokens) == ("saved-model", None)
    engine.dispose()


@pytest.fixture
def library(app_data, tmp_path, monkeypatch):
    monkeypatch.setenv("CWA_AGENT_RUNTIME", "legacy")
    client, state = app_data
    engine = create_engine(
        "sqlite:///" + str(tmp_path / "metadata.db"),
        execution_options={"schema_translate_map": {"calibre": None}},
    )
    db.Base.metadata.create_all(engine)
    factory = scoped_session(sessionmaker(bind=engine))
    settings = SimpleNamespace(config_calibre_dir=str(tmp_path), config_restricted_column=0)
    monkeypatch.setattr(db.CalibreDB, "config", settings)
    monkeypatch.setattr(db.CalibreDB, "session_factory", factory)
    monkeypatch.setattr(calibre_db, "session", factory())
    monkeypatch.setattr(reader_tools, "config", settings)
    monkeypatch.setattr(
        ub, "init_db_thread", lambda: Session(ub._create_app_db_engine(state.bind.url.database))
    )
    monkeypatch.setenv("CWA_INFERENCE_TOKEN_FILE", str(tmp_path / "fixture-only"))
    with Session(engine) as catalog:
        catalog.execute(
            db.Books.__table__.insert(),
            [
                dict(id=i, uuid=f"edition-{i}", title=t, path="books")
                for i, t in enumerate(["Ocean", "Tides", "Other reader only"], 1)
            ],
        )
        for i, tag in enumerate(["sea", "private"], 1):
            catalog.execute(db.Tags.__table__.insert().values(id=i, name=tag))
        catalog.execute(
            db.books_tags_link.insert(), [dict(book=1, tag=1), dict(book=2, tag=1), dict(book=3, tag=2)]
        )
        catalog.add(db.Data(1, "EPUB", 400, "Ocean"))
        catalog.commit()
    reader = state.get(ub.User, 1)
    reader.role = constants.ROLE_DOWNLOAD
    reader.denied_tags = "private"
    reader.default_language = "all"
    shelf = ub.Shelf(id=5, user_id=1, name="For later")
    shelf.books.append(ub.BookShelf(book_id=2))
    state.add(shelf)
    state.commit()
    path = tmp_path / "books" / "Ocean.epub"
    path.parent.mkdir()
    with ZipFile(path, "w") as book:
        book.writestr("META-INF/container.xml", '<container><rootfile full-path="content.opf"/></container>')
        book.writestr(
            "content.opf",
            '<package><manifest><item id="one" media-type="application/xhtml+xml" href="one.xhtml"/><item id="two" media-type="application/xhtml+xml" href="two.xhtml"/></manifest><spine><itemref idref="one"/><itemref idref="two"/></spine></package>',
        )
        book.writestr("one.xhtml", "<html><body><p>A storm arrives.</p></body></html>")
        book.writestr("two.xhtml", "<html><body><p>Secret ending.</p></body></html>")
    yield client, state, path
    factory.remove()
    engine.dispose()


def turn(client, rid, body):
    path = "/kosync/assistant/" + rid * 32 + "?format=rich"
    first = client.put(path, headers=device(1), json=dict(conversation="a" * 32, **body))
    assert first.status_code == 200 and first.json["state"] == "working", first.get_data(as_text=True)
    for _ in range(200):
        result = client.get(path, headers=device(1)).json
        if result["state"] != "working":
            return result
        sleep(0.025)
    pytest.fail("Reading job did not finish")


def test_companion_recommends_compares_and_follows_up(library, monkeypatch):
    client, state, _ = library
    packets = []

    def inference(path, packet, timeout):
        assert path == "/reader/step"
        packets.append(json.loads(json.dumps(packet)))
        assert "Other reader only" not in json.dumps(packet)
        if packet["question"] == "Why the second one?":
            assert packet["history"][-1]["sources"][1]["book_id"] == 2
            assert len(packet["history"][-1]["answer"]) == 1400
            if not packet["lookups"]:
                return dict(tool="book", arguments={"book_id": 2})
            return dict(tool="answer", arguments={"text": "It shares the sea theme [1]."})
        steps = [
            ("library", dict(query="Ocean")),
            ("similar", dict(book_id=1)),
            ("activity", {}),
            ("library", dict(shelf="For later")),
            ("book", dict(book_id=3)),
        ]
        if packet["finish"]:
            assert packet["lookups"][-1]["numbers"] == []
            assert packet["evidence"][2]["kind"] == "activity"
            return dict(tool="answer", arguments={"text": "Ocean [1] and Tides [2]. " + "A maritime story. " * 90})
        name, args = steps[len(packet["lookups"])]
        return dict(tool=name, arguments=args)

    monkeypatch.setattr(notebook_semantic, "gateway_request", inference)
    first = turn(client, "b", {"question": "What should I read?"})
    assert first["state"] == "ready" and [s["title"] for s in first["sources"]] == ["Ocean", "Tides"]
    follow = turn(client, "c", {"question": "Why the second one?"})
    assert follow["sources"][0]["title"] == "Tides"
    earlier, = follow["previous_turns"]
    assert earlier["question"] == "What should I read?" and earlier["answer"] == first["answer"]
    assert earlier["blocks"] == first["blocks"] and [c["title"] for c in earlier["sources"]] == ["Ocean", "Tides"]
    assert {"ref": 1} in follow["blocks"][0]["children"]
    legacy = client.get("/kosync/assistant/" + "c" * 32, headers=device(1)).json
    assert "blocks" not in legacy and legacy["previous_turns"] == [{"question": earlier["question"], "answer": earlier["answer"]}]
    assert client.get("/kosync/assistant/" + "c" * 32, headers=device(2)).json["state"] == "missing"
    assert (
        client.put(
            "/kosync/assistant/" + "c" * 32,
            headers=device(1),
            json={"conversation": "a" * 32, "question": "Change"},
        ).json["state"]
        == "conflict"
    )
    assert len(packets) == 8


def test_spoiler_boundary_edition_and_external_scope(library, monkeypatch):
    client, state, path = library
    sections = client.get("/kosync/assistant/book/1/sections?uuid=edition-1", headers=device(1)).json
    assert len(sections["sections"]) == 2

    def infer(_path, packet, _timeout):
        assert "Secret ending" not in json.dumps(packet)
        if not packet["lookups"]:
            return dict(tool="external", arguments={"query": "private"})
        if len(packet["lookups"]) == 1:
            assert packet["lookups"][0].get("unavailable")
            return dict(tool="passages", arguments={})
        return dict(
            tool="answer",
            arguments={
                "text": "A storm [2]." if len(packet["evidence"]) > 1 else "Please select the section again."
            },
        )

    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    body = dict(
        question="What happened?", book_id=1, uuid="edition-1", through=1, edition=sections["edition"]
    )
    result = turn(client, "1", body)
    assert result["sources"][0]["text"] == "A storm arrives."
    with path.open("ab") as book:
        book.write(b"new edition")
    assert not turn(client, "2", body)["sources"]
    hidden = turn(client, "3", dict(question="This book?", book_id=3, uuid="edition-3"))
    assert hidden["state"] == "unavailable_book"


def test_separate_grants_and_browser_csrf(app_data):
    client, state = app_data
    headers = {"X-Test-User": "1"}
    csrf = re.search(
        rb'name="csrf_token" value="([^"]+)"', client.get("/reading-assistant", headers=headers).data
    )[1].decode()
    body = {"question": "Next book?", "conversation": "1" * 32}
    url = "/reading-assistant/turn/" + "2" * 32
    assert client.put(url, headers=headers, json=body).status_code == 400
    for name, other in [("reading-assistant", "reading-notebook"), ("reading-notebook", "reading-assistant")]:
        key = re.search(
            rb"<pre>([^<]+)</pre>",
            client.post(
                "/" + name + "/access", headers=headers, data={"action": "create", "csrf_token": csrf}
            ).data,
        )[1].decode()
        bearer = {"Authorization": "Bearer " + key}

        def endpoint(kind):
            return "/" + kind + "/connector/" + ("search/" if kind == "reading-notebook" else "") + "3" * 32

        assert client.get(endpoint(name), headers=bearer).json["state"] == "missing"
        assert client.get(endpoint(other), headers=bearer).status_code == 401
        client.post("/" + name + "/access", headers=headers, data={"action": "revoke", "csrf_token": csrf})
        assert client.get(endpoint(name), headers=bearer).status_code == 401


def test_legacy_external_opt_in_and_import_is_a_reader_action(library, monkeypatch):
    from cps import zlibrary_catalog

    client, state, _ = library
    state.get(ub.User, 1).role |= constants.ROLE_UPLOAD
    state.commit()
    queries = []

    def search(query, **kwargs):
        queries.append((query, kwargs["import_user"], kwargs["languages"], kwargs["formats"]))
        return {
            "books": [
                dict(
                    title="Ocean",
                    author="A. Reader",
                    format="EPUB",
                    language="English",
                    year="2024",
                    import_token="reader-only",
                )
            ]
        }

    monkeypatch.setattr(zlibrary_catalog, "search", search)
    monkeypatch.setattr(zlibrary_catalog, "_epub_upload_allowed", lambda: True)

    def infer(_path, packet, _timeout):
        assert "reader-only" not in json.dumps(packet)
        if not packet["lookups"]:
            return dict(
                tool="external", arguments={"query": "Ocean", "language": "italian", "format": "epub"}
            )
        return dict(
            tool="answer",
            arguments={"text": "Ocean [1]." if packet["evidence"] else "Enable external search."},
        )

    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    assert turn(client, "4", {"question": "Find Ocean"})["sources"][0]["kind"] == "book"
    assert turn(client, "5", {"question": "Find something", "external": True})["sources"] == []
    card = turn(client, "6", {"question": "Find Ocean", "external": True})["sources"][0]
    assert queries == [("Ocean", 1, ("italian",), ("epub",)), ("Ocean", 1, ("italian",), ()),
                       ("Ocean", 1, (), ("epub",))]
    assert card["language"] == "English" and card["import_token"] == "reader-only"


def test_catalog_edition_tiles_keep_uncited_editions_and_target_the_reader(library, monkeypatch):
    from cps import zlibrary_catalog

    client, state, _ = library
    state.get(ub.User, 1).role |= constants.ROLE_UPLOAD
    state.commit()
    def search(query, **options):
        assert query == "Ocean" and options["import_user"] == 1
        return {"books": [dict(title="Ocean", format="EPUB", language=lang, import_token="private-" + lang)
                          for lang in ("Italian", "English")]}

    def infer(_, packet, __):
        assert "private-" not in json.dumps(packet)
        if packet["history"]:
            return dict(tool="answer", arguments={"text": "See the editions above."})
        assert packet["focus"]["catalog_requested"]
        if not packet["lookups"]:
            return dict(tool="external", arguments={"query": "Ocean"})
        return dict(tool="answer", arguments={"text": "Ocean [1]"})

    monkeypatch.setattr(zlibrary_catalog, "search", search)
    monkeypatch.setattr(zlibrary_catalog, "_epub_upload_allowed", lambda: True)
    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    answer = turn(client, "1", {"question": "Cerca Ocean su Z-Library"})
    assert [c["number"] for c in answer["sources"]] == [1]
    assert [c["import_token"] for c in answer["catalog_results"]] == ["private-Italian", "private-English"]
    followup = turn(client, "2", {"question": "Which edition?"})
    assert followup["previous_turns"][0]["catalog_results"] == answer["catalog_results"]


def test_discuss_selected_passage_identifies_edition_and_chapter(library, monkeypatch):
    client, _, _ = library
    hdr = {"X-Test-User": "1"}
    csrf = re.search(rb'name="csrf_token" value="([^"]+)"', client.get("/reading-assistant", headers=hdr).data)[1].decode()
    data = dict(selection="Selected <passage>", selection_chapter="Chapter I", uuid="edition-1")
    form = dict(csrf_token=csrf, **data)
    page = client.post("/reading-assistant?book=1", headers=hdr, data=form)
    assert page.status_code == 200 and b'Selected &lt;passage&gt;' in page.data
    assert client.post("/reading-assistant?book=3", headers=hdr, data=form).status_code == 404
    assert client.post("/reading-assistant?book=2", headers=hdr, data=form).status_code == 404
    def infer(_, packet, __):
        card = packet["evidence"][1]
        assert (card["kind"], card["title"], card["chapter"], card["text"]) == ("selection", "Ocean", "Chapter I", data["selection"])
        return dict(tool="answer", arguments={"text": "That passage [2]."})
    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    answer = turn(client, "1", dict(question="What does this mean?", book_id=1, **data))
    assert answer["sources"][0]["uuid"] == "edition-1"


def test_auto_discovers_missing_book_and_followup_can_focus_on_highlights(library, monkeypatch):
    from cps import zlibrary_catalog

    client, _, _ = library
    external = []

    def search(query, **_):
        external.append(query)
        return {"books": [{"title": "Moonrise", "author": "A. Writer", "format": "EPUB"}]}

    def infer(_, packet, timeout):
        calls = packet["lookups"]
        if packet["question"] == "Find Moonrise":
            if not calls:
                assert "search_zlibrary" in packet["focus"]["tools"] and packet["external"]
                return {"tool": "library", "arguments": {"query": "Moonrise"}}
            if len(calls) == 1:
                assert calls[0]["numbers"] == [] and packet["external"]
                return {"tool": "external", "arguments": {"query": "Moonrise"}}
            return {"tool": "answer", "arguments": {"text": "Available on Z-Library [1]."}}
        assert packet["history"][-1]["sources"][0]["title"] == "Moonrise"
        assert packet["focus"]["tools"] == ["notes", "query_data"]
        if not calls:
            return {"tool": "external", "arguments": {"query": "Moonrise"}}
        assert calls[0].get("unavailable") and not packet["evidence"]
        return {"tool": "answer", "arguments": {"text": "Which passage do you remember?"}}

    monkeypatch.setattr(zlibrary_catalog, "search", search)
    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    assert turn(client, "1", {"question": "Find Moonrise", "sources": []})["sources"][0]["kind"] == "external"
    assert turn(client, "2", {"question": "Did I highlight it?", "sources": ["notes"]})["state"] == "ready"
    assert external == ["Moonrise"]


def test_recent_highlights_use_reader_dates_and_work_without_embeddings(library, monkeypatch):
    client, _, _ = library
    lookups = []

    def infer(_, packet, timeout):
        if not packet["lookups"]:
            return {"tool": "notes", "arguments": {"limit": 2}}
        lookups.append(packet["lookups"][-1])
        return {"tool": "answer", "arguments": {"text": "Ecco [1] e [2]." if packet["evidence"] else "Nessuna."}}

    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    monkeypatch.setattr(notebook_semantic, "search", lambda *a, **kw: pytest.fail("Unexpected semantic search"))
    assert put(client, [annotation(text="Private to the other reader")], user=2).status_code == 200
    payload = {"question": "Quali sono le mie ultime due sottolineature?", "sources": ["notes"]}
    assert turn(client, "1", payload)["sources"] == []
    assert lookups[-1]["status"] == "empty_notebook"
    assert put(client, [
        annotation(text="Second", datetime="2026-12-02 08:00:00"),
        annotation("c" * 32, text="First", datetime="2026-12-03 08:00:00"),
        annotation("d" * 32, text="Old, edited today", datetime="2026-11-01 08:00:00",
                   datetime_updated="2026-12-04 08:00:00"),
    ]).status_code == 200
    sources = turn(client, "2", payload)["sources"]
    assert [(s["text"], s["date"]) for s in sources] == [
        ("First", "2026-12-03 08:00:00"), ("Second", "2026-12-02 08:00:00")]
    assert lookups[-1]["status"] == "found" and lookups[-1]["mode"] == "recent"


def test_note_lookup_preserves_matches_when_semantic_indexing_fails(library, monkeypatch):
    client, _, _ = library
    assert put(client, [annotation(text="Il faro")]).status_code == 200
    lookups = []

    def infer(_, packet, timeout):
        if not packet["lookups"]:
            return {"tool": "notes", "arguments": {"query": packet["question"]}}
        lookups.append(packet["lookups"][-1])
        return {"tool": "answer", "arguments": {"text": "Ecco [1]." if packet["evidence"] else "Nessun risultato."}}

    def fail_index(*args, **kwargs):
        raise ValueError("Embedding unavailable")

    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    monkeypatch.setattr(notebook_semantic, "search", fail_index)
    assert turn(client, "1", {"question": "faro"})["sources"][0]["text"] == "Il faro"
    assert lookups[-1]["status"] == "found" and lookups[-1]["mode"] == "words"
    assert turn(client, "2", {"question": "montagna"})["sources"] == []
    assert lookups[-1]["status"] == "no_match" and lookups[-1]["semantic_search"] == "unavailable"


def test_bedrock_highlights_focus_reads_notes_before_offering_answer(monkeypatch):
    from cps import reader_bedrock

    def converse(client, model, system, prompt, max_tokens, toolConfig):
        specs = {s["toolSpec"]["name"]: s["toolSpec"] for s in toolConfig["tools"]}
        if not json.loads(prompt)["lookups"]:
            assert set(specs) == {"notes"}
            assert "required" not in specs["notes"]["inputSchema"]["json"]
            return [{"toolUse": {"name": "notes", "input": {"limit": 3}}}]
        assert "answer" in specs
        return [{"toolUse": {"name": "answer", "input": {"text": "No annotations synced yet."}}}]

    monkeypatch.setattr(reader_bedrock, "_chat", converse)
    packet = dict(question="Le mie ultime tre sottolineature?", focus={"sources": ["notes"], "tools": ["notes"]},
                  lookups=[], history=[], evidence=[], external=False, finish=False)
    assert reader_bedrock._step(None, "test", packet, 800) == {"tool": "notes", "arguments": {"limit": 3}}
    packet["lookups"].append(dict(tool="notes", status="empty_notebook", numbers=[]))
    assert reader_bedrock._step(None, "test", packet, 800)["tool"] == "answer"


def test_focused_discovery_can_propose_new_titles_without_forwarding_private_evidence(library, monkeypatch):
    from cps import zlibrary_catalog

    client, _, _ = library
    queries = []

    def infer(_, packet, timeout):
        if packet["focus"].get("catalog_shortlist"):
            assert packet["history"] == packet["evidence"] == packet["lookups"] == []
            assert "private phrase" not in json.dumps(packet)
            return dict(tool="answer", arguments=dict(recommendations=[dict(title="Moonrise", author="A. Writer")]))
        assert packet["focus"]["tools"] == ["notes", "query_data", "search_books", "search_zlibrary"]
        if not packet["lookups"]:
            return {"tool": "notes", "arguments": {"query": "the sea"}}
        if len(packet["lookups"]) == 1:
            assert packet["evidence"][0]["text"] == "private phrase"
            return {"tool": "external", "arguments": {"query": "private phrase"}}
        assert packet["lookups"][-1]["status"] == "needs_public_title"
        if not packet["finish"]:
            return dict(tool="answer", arguments=dict(text="Try Moonrise.",
                                                      recommendations=[dict(title="Moonrise", author="A. Writer")]))
        return {"tool": "answer", "arguments": {"text": "Try Moonrise [2]."}}

    def search(query, **kwargs):
        queries.append(query)
        return {"books": [{"title": "Moonrise", "author": "A. Writer"}]}

    monkeypatch.setattr(reader_tools.ReaderTools, "notes", lambda self, query: ([
        {"kind": "note", "title": "Private notebook", "text": "private phrase"}
    ], {"status": "found"}))
    monkeypatch.setattr(zlibrary_catalog, "search", search)
    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    answer = turn(client, "1", {"question": "Suggest another sea novel", "sources": ["external", "notes"]})
    assert queries == ["Moonrise A. Writer"] and answer["sources"][0]["title"] == "Moonrise"


def test_new_recommendation_already_owned_is_found_before_external_search(library, monkeypatch):
    client, _, _ = library

    def infer(_, packet, timeout):
        if not packet["lookups"]:
            return {"tool": "library", "arguments": {"query": "sailing"}}
        if len(packet["lookups"]) == 1:
            return {"tool": "external", "arguments": {"query": "Tides"}}
        assert packet["lookups"][-1]["found_before_external"] and packet["evidence"][0]["kind"] == "book"
        return {"tool": "answer", "arguments": {"text": "You already have Tides [1]."}}

    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    monkeypatch.setattr(reader_tools.ReaderTools, "external", lambda *args, **kwargs: pytest.fail("Unexpected external search"))
    assert turn(client, "1", {"question": "Recommend a sailing novel"})["sources"][0]["title"] == "Tides"


def test_kindle_discovery_does_not_search_the_owned_context_book_on_retry(library, monkeypatch):
    from cps import zlibrary_catalog
    client, _, _ = library
    owned = dict(title="Ocean", author="A. Writer")
    suggestions = [dict(title=t, author="A. Writer") for t in ("Starfall", "Daybreak")]
    searches = []

    def infer(_, packet, __):
        if packet["focus"].get("catalog_shortlist"):
            assert [b["title"] for b in packet["focus"]["titles"]] == ["Ocean"]
            return dict(tool="answer", arguments=dict(recommendations=[owned, *suggestions]))
        calls = packet["lookups"]
        if not calls:
            return dict(tool="library", arguments=dict(query="Ocean"))
        if len(calls) <= 2:
            return dict(tool="search_zlibrary", arguments=dict(query="Ocean"))
        assert [r["status"] for r in calls[1:]] == ["already_in_library"] * 2
        assert [r["numbers"] for r in calls] == [[1]] * 3
        if not packet["finish"]:
            return dict(tool="answer", arguments=dict(text="Ho due proposte.", recommendations=[]))
        checked = packet["focus"]["recommendation_results"]
        assert [r["title"] for r in checked] == [b["title"] for b in suggestions]
        return dict(tool="answer", arguments=dict(text="Starfall [2] e Daybreak [3]."))

    def search(query, **kw):
        searches.append(query)
        return {"books": [owned, *suggestions]}

    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    monkeypatch.setattr(zlibrary_catalog, "search", search)
    result = turn(client, "1", dict(question="Cerca su Z-Library dei libri da propormi"))
    assert result["state"] == "ready"
    assert searches == ["Starfall A. Writer", "Daybreak A. Writer"]
    assert result["catalog_groups"] == [dict(title="Starfall", numbers=[2]), dict(title="Daybreak", numbers=[3])]


def test_external_lookup_cannot_substitute_an_unrelated_history_title(library, monkeypatch):
    client, _, _ = library

    def model(_, packet, __):
        if packet["question"] == "Open Ocean":
            if not packet["lookups"]:
                return dict(tool="library", arguments=dict(query="Ocean"))
            return dict(tool="answer", arguments=dict(text="Ocean [1]."))
        if packet["focus"].get("catalog_query"):
            assert packet["focus"]["titles"][0]["title"] == "Ocean"
            return dict(tool="search_zlibrary", arguments=dict(query="Ocean"))
        if not packet["lookups"]:
            return dict(tool="search_zlibrary", arguments=dict(query="Northern Sky"))
        assert packet["lookups"][0]["status"] == "needs_public_title"
        return dict(tool="answer", arguments=dict(text="Quale titolo vuoi cercare?"))

    monkeypatch.setattr(notebook_semantic, "gateway_request", model)
    monkeypatch.setattr(reader_tools.ReaderTools, "external", lambda *a, **kw: pytest.fail("Unrelated search"))
    assert turn(client, "1", dict(question="Open Ocean"))["state"] == "ready"
    reply = turn(client, "2", dict(question="Cerca su Z-Library quel saggio di astronomia."))
    assert reply["state"] == "ready" and reply["catalog_results"] == []


def test_replaces_owned_only_suggestions_for_open_discovery(library, monkeypatch):
    from cps import zlibrary_catalog
    client, _, _ = library
    author = db.Authors("A. Writer", "Writer, A.")
    calibre_db.session.add(author)
    calibre_db.session.flush()
    calibre_db.session.execute(db.books_authors_link.insert().values(book=1, author=author.id))
    calibre_db.session.commit()
    own = dict(title="Ocean", author="A. Writer")
    new = dict(title="Daybreak", author="B. Writer")
    queries = []

    def model(_, packet, __):
        if packet["focus"].get("catalog_shortlist"):
            assert packet["focus"]["titles"] == [own]
            return dict(tool="answer", arguments=dict(recommendations=[own, new]))
        if not packet["finish"]:
            return dict(tool="answer", arguments=dict(text="Ocean.", recommendations=[own]))
        assert [r["title"] for r in packet["focus"]["recommendation_results"]] == ["Daybreak"]
        return dict(tool="answer", arguments=dict(text="Daybreak [1]."))

    def search(query, **kwargs):
        queries.append(query)
        return {"books": [own, new]}

    monkeypatch.setattr(notebook_semantic, "gateway_request", model)
    monkeypatch.setattr(zlibrary_catalog, "search", search)
    answer = turn(client, "2", dict(question="Cerca dei libri da propormi"))
    assert answer["state"] == "ready" and answer["catalog_groups"] == [dict(title="Daybreak", numbers=[1])]
    assert queries == ["Daybreak B. Writer"]


def test_explicit_catalog_lookup_reuses_only_the_same_edition_filters(library, monkeypatch):
    from cps import zlibrary_catalog
    client, _, _ = library
    languages = []

    def model(_, packet, __):
        calls = packet["lookups"]
        if len(calls) < 3:
            language = ("italian", "italian", "english")[len(calls)]
            return dict(tool="search_zlibrary", arguments=dict(query="Ocean", language=language))
        assert [r["numbers"] for r in calls] == [[1], [1], [2]]
        return dict(tool="answer", arguments=dict(text="Ocean [1] [2]."))

    def search(query, **options):
        assert query == "Ocean"
        language, = options["languages"]
        languages.append(language)
        return {"books": [dict(title="Ocean", language=language)]}

    monkeypatch.setattr(notebook_semantic, "gateway_request", model)
    monkeypatch.setattr(zlibrary_catalog, "search", search)
    assert turn(client, "3", dict(question="Cerca le edizioni di Ocean su Z-Library"))["state"] == "ready"
    assert languages == ["italian", "english"]


def test_budget_and_input_validation(library, monkeypatch):
    from time import time

    client, state, _ = library
    url = "/kosync/assistant/" + "1" * 32
    payload = {"question": "A suggestion?", "conversation": "a" * 32}
    for extra in (
        {"user_id": 2},
        {"url": "https://elsewhere.example"},
        {"book_id": True, "uuid": "edition"},
        {"through": 2},
        {"external": "yes"},
        {"sources": "notes"},
        {"sources": [{}]},
        {"sources": ["notes", "unknown"]},
        {"sources": ["notes", "notes"]},
        {"sources": ["external"], "external": False},
    ):
        assert client.put(url, json=dict(payload, **extra), headers=device(1)).status_code == 400
    state.add(ub.ReadingAssistantQuota(user_id=1, hour=int(time()) // 3600, count=30))
    state.commit()
    assert client.put(url, json=payload, headers=device(1)).json["state"] == "limited"
    assert client.get(url, headers=device(1)).json["state"] == "missing"


def test_epub_chapters_sharing_one_file_do_not_leak_later_text(tmp_path):
    from cps import reader_epub

    path = tmp_path / "chapters.epub"

    def write(second_anchor):
        with ZipFile(path, "w") as book:
            book.writestr(
                "META-INF/container.xml", '<container><rootfile full-path="content.opf"/></container>'
            )
            book.writestr(
                "content.opf",
                '<package><manifest><item id="nav" properties="nav" href="nav.xhtml"/><item id="s" media-type="application/xhtml+xml" href="story.xhtml"/></manifest><spine><itemref idref="s"/></spine></package>',
            )
            book.writestr(
                "nav.xhtml",
                '<html xmlns:epub="http://www.idpf.org/2007/ops"><nav epub:type="toc"><a href="story.xhtml#one">Arrival</a><a href="story.xhtml#two">Departure</a></nav></html>',
            )
            book.writestr(
                "story.xhtml",
                f'<html><body><div id="one"><p>A new ship. <span id="{second_anchor}">Secret ending.</span></p></div></body></html>',
            )

    write("two")
    assert reader_epub.read(path) == [{"index": 1, "title": "Arrival"}, {"index": 2, "title": "Departure"}]
    assert [r["text"] for r in reader_epub.read(path, 1)] == ["A new ship."]
    assert reader_epub.expand(path, 1, {"offset": 0, "end": 3}, "around")["text"] == "A new ship."
    assert reader_epub.read(path, 2, ["secret"])[0]["text"] == "Secret ending."
    write("missing")
    with pytest.raises(reader_epub.Unavailable):
        reader_epub.read(path, 1)


def test_book_chat_reopens_the_cited_passage_on_followup(library, monkeypatch):
    from cps import reader_epub
    client, _, path = library
    with ZipFile(path) as source:
        members = {f: source.read(f) for f in source.namelist()}
    with ZipFile(path, 'w') as source:
        members['one.xhtml'] = '<html><body><p>The boat leaves.</p><p>A storm arrives.</p><p>It passes.</p></body></html>'
        for name, data in members.items():
            source.writestr(name, data)
    locations = client.get('/kosync/assistant/book/1/sections?uuid=edition-1&locations=1', headers=device(1)).json
    assert len(locations['checksum']) == 32 and [s['fragment'] for s in locations['sections']] == [0, 1]
    scope = dict(book_id=1, uuid='edition-1', book_only=True, sources=['library'], through=1, edition=locations['edition'])

    def infer(_, packet, timeout):
        assert sorted(packet['focus']['tools']) == ['expand_passage', 'passages']
        assert 'Secret ending' not in json.dumps(packet)
        if not packet['lookups']:
            if packet['question'] == 'Find the storm':
                return dict(tool='passages', arguments={'query':'storm'})
            reference = packet['history'][-1]['sources'][0]['passage_ref']
            return dict(tool='expand_passage', arguments={'reference':reference, 'direction':'around'})
        hit = next(c for c in packet['evidence'] if c['kind'] == 'passage')
        return dict(tool='answer', arguments={'text':f"See [{hit['number']}]."})

    monkeypatch.setattr(notebook_semantic, 'gateway_request', infer)
    assert turn(client, 'c', dict(scope, question='Find the storm'))['sources'][0]['text'] == 'A storm arrives.'
    expanded = turn(client, 'd', dict(scope, question='Show the whole passage'))['sources'][0]
    assert expanded['text'] == "The boat leaves.\nA storm arrives.\nIt passes."
    assert reader_epub.expand(path, 1, dict(chunk=0), 'around')['text'] == expanded['text']
    assert reader_epub.expand(path, 1, dict(offset=0, end=len(expanded['text'])), 'after') is None


def test_catalog_groups_preselect_reader_language_and_keep_other_editions(library, monkeypatch):
    from cps import reader_recommendations, zlibrary_catalog
    _, state, _ = library
    user = state.get(ub.User, 1)
    user.locale, user.default_language = 'en', 'ita'
    rows = [dict(title='A novel', author='Writer', language=lang, format=fmt, number=n, import_token=token)
            for n, lang, fmt, token in [(1, 'English', 'EPUB', 'a'), (2, 'Italian', 'PDF', None),
                                        (3, 'Italian', 'EPUB', 'b')]]
    assert reader_recommendations.group_editions(user, rows, []) == [dict(title='A novel', numbers=[3, 1, 2])]
    calls = []
    def search(_query, **opts):
        calls.append(opts['languages'])
        return {'books':[rows[2]] if opts['languages'] else [rows[0]], 'more':not opts['languages']}
    monkeypatch.setattr(zlibrary_catalog, 'search', search)
    monkeypatch.setattr(zlibrary_catalog, 'import_block_reason', lambda _: None)
    tools = reader_tools.ReaderTools(state, calibre_db, user, {})
    assert [r['import_token'] for r in tools.external('A novel')] == ['b', 'a']
    assert calls == [(), ('italian',)]


@pytest.mark.parametrize("language,strict,expected", [
    ("Italian", False, [("italian", "epub"), ("italian", "")]),
    ("English", False, [("italian", "epub"), ("italian", ""), ("", "epub"), ("", "")]),
    ("English", True, [("italian", "epub"), ("italian", "")]),
])
def test_kindle_agent_broadens_search_for_the_same_work(library, monkeypatch, language, strict, expected):
    from cps import zlibrary_catalog
    client, state, _ = library
    state.get(ub.User, 1).role |= constants.ROLE_UPLOAD
    state.commit()
    calls = []
    query = "North A. Writer 2001"

    def search(term, *, languages, formats, import_user):
        lang, fmt = next(iter(languages), ""), next(iter(formats), "")
        assert import_user == 1
        calls.append((term, lang, fmt))
        rows = [dict(title="North", author="Different Author", format="EPUB", import_token="wrong")]
        if term == "North" and not fmt and lang in (language.lower(), ""):
            rows.append(dict(title="North", author="A. Writer", language=language, format="PDF", import_token="right"))
        return {"books": rows}

    def model(_, packet, __):
        if not packet["lookups"]:
            return dict(tool="search_zlibrary", arguments=dict(query=query, title="North", author="A. Writer",
                        language="italian", format="epub", strict_language=strict))
        assert "right" not in json.dumps(packet)
        return dict(tool="answer", arguments=dict(text="North [1]." if packet["evidence"] else "Nessuna edizione."))

    monkeypatch.setattr(zlibrary_catalog, "search", search)
    monkeypatch.setattr(zlibrary_catalog, "filter_options", lambda: {"languages": [("italian", "Italian")]})
    monkeypatch.setattr(notebook_semantic, "gateway_request", model)
    result = turn(client, "4", dict(question="Cerca North A. Writer 2001 su Z-Library"))
    assert result["state"] == "ready"
    assert calls == [(term, lang, fmt) for lang, fmt in expected for term in (query, "North")]
    assert [c["import_token"] for c in result["catalog_results"]] == ([] if strict else ["right"])


def test_strict_format_and_service_errors_do_not_trigger_unfiltered_retries(library, monkeypatch):
    from cps import zlibrary_catalog
    _, state, _ = library
    tools = reader_tools.ReaderTools(state, calibre_db, state.get(ub.User, 1), {})
    calls = []

    def search(query, **options):
        calls.append(options["formats"])
        if query == "offline":
            raise zlibrary_catalog.CatalogError("provider_sign_in", 502)
        return {"books": []}

    monkeypatch.setattr(zlibrary_catalog, "search", search)
    assert tools.external("unknown work", format="mobi", strict_format=True) == []
    with pytest.raises(zlibrary_catalog.CatalogError):
        tools.external("offline")
    assert calls == [("mobi",), ("epub",)]


def test_suggested_book_widens_format_but_respects_required_language(library, monkeypatch):
    from cps import zlibrary_catalog
    client, state, _ = library
    state.get(ub.User, 1).role |= constants.ROLE_UPLOAD
    state.commit()
    work = dict(title="North", author="A. Writer")
    calls = []

    def search(query, *, languages, formats, import_user):
        assert languages == ("italian",) and import_user == 1
        calls.append((query, formats))
        rows = [dict(**work, format="EPUB", language="English", import_token="en")]
        if not formats:
            rows.append(dict(**work, format="PDF", language="Italian", import_token="it"))
        return dict(books=rows)

    def infer(_, packet, __):
        if not packet["finish"]:
            return dict(tool="answer", arguments=dict(text="Una proposta.", recommendations=[work],
                                                       language="it", strict_language=True))
        assert packet["focus"]["recommendation_results"][0]["numbers"] == [1]
        return dict(tool="answer", arguments=dict(text="North è disponibile in italiano, in PDF [1]."))

    monkeypatch.setattr(zlibrary_catalog, "search", search)
    monkeypatch.setattr(zlibrary_catalog, "filter_options", lambda: {"languages": [("italian", "Italian")]})
    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    result = turn(client, "5", dict(question="Consigliami un libro solo in italiano."))
    assert calls == [("North A. Writer", ("epub",)), ("North", ("epub",)), ("North A. Writer", ())]
    assert [c["import_token"] for c in result["catalog_results"]] == ["it"]


def test_cached_answers_and_followups_respect_revocation(library, monkeypatch):
    client, state, _ = library

    def lookup(_path, packet, _timeout):
        if packet["question"] == "And now?":
            assert not packet["history"]
            return dict(tool="answer", arguments={"text": "Which book?"})
        if not packet["lookups"]:
            return dict(tool="book", arguments={"book_id": 1})
        return dict(tool="answer", arguments={"text": "Ocean [1]."})

    monkeypatch.setattr(notebook_semantic, "gateway_request", lookup)
    assert turn(client, "c", {"question": "Which book?"})["state"] == "ready"
    state.get(ub.User, 1).denied_tags = "private,sea"
    state.commit()
    assert client.get("/kosync/assistant/" + "c" * 32, headers=device(1)).json == {
        "version": 1,
        "state": "unavailable_book",
    }
    assert turn(client, "d", {"question": "And now?"})["answer"] == "Which book?"


@pytest.fixture
def bedrock_env(monkeypatch):
    monkeypatch.delenv('CWA_INFERENCE_TOKEN_FILE', raising=False)
    monkeypatch.setenv('CWA_AWS_REGION', 'eu-central-1')
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', 'fixture-bedrock-api-key')
    for name in ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('CWA_CHAT_MODEL', 'default-model')
    monkeypatch.setenv('CWA_CHAT_MODELS', 'second-model, default-model')


def test_direct_bedrock_sends_only_api_key(bedrock_env, monkeypatch, caplog):
    import logging
    from urllib.parse import urlsplit
    from botocore.session import Session as SDKSession
    from cps import reader_bedrock

    def unexpected_iam_lookup(*args):
        pytest.fail('Looked for ambient AWS credentials')

    monkeypatch.setattr(SDKSession, '_create_credential_resolver', unexpected_iam_lookup)
    monkeypatch.setenv('AWS_ENDPOINT_URL_BEDROCK_RUNTIME', 'https://override.invalid')
    caplog.set_level(logging.DEBUG)

    class RequestChecked(Exception):
        pass

    def inspect_request(request, **kwargs):
        assert urlsplit(request.url).netloc == 'bedrock-runtime.eu-central-1.amazonaws.com'
        assert request.headers['Authorization'] == b'Bearer fixture-bedrock-api-key'
        assert 'X-Amz-Security-Token' not in request.headers
        raise RequestChecked

    client = reader_bedrock._client(5)
    try:
        client.meta.events.register('before-send.bedrock-runtime', inspect_request)
        with pytest.raises(RequestChecked):
            client.converse(modelId='default-model', messages=[{'role': 'user', 'content': [{'text': 'test'}]}])
        with pytest.raises(RequestChecked):
            client.invoke_model(modelId=reader_bedrock.TITAN, body=b'{}')
    finally:
        client.close()
    assert 'fixture-bedrock-api-key' not in caplog.text


def test_missing_bedrock_key_reports_setup_even_with_iam_keys(app_data, bedrock_env, monkeypatch):
    from cps import reader_bedrock

    monkeypatch.delenv('AWS_BEARER_TOKEN_BEDROCK')
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'fixture-access-id')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'fixture-secret')
    assert not notebook_semantic.bedrock_enabled()
    with pytest.raises(ValueError, match='AWS_BEARER_TOKEN_BEDROCK'):
        reader_bedrock._client(5)
    client, state = app_data
    state.get(ub.User, 1).role |= constants.ROLE_ADMIN
    state.commit()
    assert 'AWS_BEARER_TOKEN_BEDROCK' in client.get('/reading-assistant/settings', headers={'X-Test-User': '1'}).text


@pytest.fixture
def direct_bedrock(bedrock_env, monkeypatch):
    monkeypatch.setenv("CWA_AGENT_RUNTIME", "legacy")
    from botocore.stub import Stubber
    from cps import reader_bedrock

    client = reader_bedrock._client(5)
    assert client.meta.endpoint_url == 'https://bedrock-runtime.eu-central-1.amazonaws.com'
    monkeypatch.setattr(reader_bedrock, '_client', lambda timeout: client)
    monkeypatch.setattr(reader_bedrock, 'discover_models', lambda timeout, saved: {
        **reader_bedrock.configured_models(), 'region': 'eu-central-1', 'restricted': True, 'supports_output_limit': True,
    })
    monkeypatch.setattr(notebook_semantic.requests.Session, 'post', lambda *a, **kw: pytest.fail('Unexpected HTTP gateway call'))
    with Stubber(client) as stub:
        yield stub
        stub.assert_no_pending_responses()


def bedrock_reply(block):
    return {'output': {'message': {'role': 'assistant', 'content': [block]}},
            'stopReason': 'tool_use' if 'toolUse' in block else 'end_turn',
            'usage': {'inputTokens': 10, 'outputTokens': 8, 'totalTokens': 18}, 'metrics': {'latencyMs': 1}}


def test_direct_model_for_admin_and_kindle(library, direct_bedrock):
    from botocore.stub import ANY

    client, state, _ = library
    state.get(ub.User, 1).role |= constants.ROLE_ADMIN
    state.commit()
    path, admin = '/reading-assistant/settings', {'X-Test-User': '1'}
    page = client.get(path, headers=admin).text
    csrf_key = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
    assert page.count('value="second-model"') == 1
    assert 'fixture-bedrock-api-key' not in page
    form = dict(csrf_token=csrf_key, model='second-model', max_output_tokens='2048')
    expected = dict(modelId='second-model', messages=ANY, system=ANY, inferenceConfig={'maxTokens': 2048}, toolConfig=ANY)
    def reply(tool, arguments):
        direct_bedrock.add_response('converse', bedrock_reply({'toolUse': {
            'toolUseId': 'test', 'name': tool, 'input': arguments}}), expected)
    reply('library', {'query': 'sample'})
    assert 'Bedrock responded using second-model' in client.post(path, headers=admin, data=dict(form, action='test')).text
    assert notebook_semantic.chat_settings() == ('', None)
    reply('library', {'query': 'sample'})
    assert client.post(path, headers=admin, data=dict(form, action='save')).status_code == 303
    reply('library', {'query': 'Ocean'})
    reply('answer', {'text': 'Ocean [1].'})
    result = turn(client, '7', {'question': 'Which book is Ocean?', 'sources': ['library']})
    assert result['state'] == 'ready' and result['sources'][0]['book_id'] == 1
    assert 'value="2048"' in client.get(path, headers=admin).text
    for invalid in ('-2', '0', '1.5', 'oops', '2147483648'):
        result = client.post(path, headers=admin, data=dict(form, action='save', max_output_tokens=invalid))
        assert result.status_code == 400 and 'positive whole number' in result.text
    assert notebook_semantic.chat_settings() == ('second-model', 2048)
    expected['inferenceConfig'] = {'maxTokens': 800}
    reply('library', {'query': 'sample'})
    assert client.post(path, headers=admin, data=dict(form, action='save', max_output_tokens='')).status_code == 303
    assert notebook_semantic.chat_settings() == ('second-model', None)


@pytest.mark.parametrize('limit', [None, 4096, 16384])
def test_ergo_tool_budget_and_text_answer_after_lookup(library, direct_bedrock, monkeypatch, limit):
    from botocore.stub import ANY
    from cps import reader_bedrock, reading_assistant

    client, _, _ = library
    model = 'global.amazon.ergo-1.0'
    monkeypatch.setenv('CWA_CHAT_MODEL', model)
    notebook_semantic.save_chat_model('', limit)
    expected = dict(modelId=model, messages=ANY, system=ANY, inferenceConfig={'maxTokens': limit or 8192},
                    toolConfig=ANY)
    spec = reader_bedrock._tool_spec('library', reading_assistant.TOOLS['library'])
    assert set(spec['toolSpec']['inputSchema']['json']) == {'type', 'properties'}
    direct_bedrock.add_response('converse', bedrock_reply({'toolUse': {
        'toolUseId': 'one', 'name': 'library', 'input': {'query': 'Ocean'}}}), expected)
    reply = bedrock_reply({'text': 'Ocean [1].'})
    reply['output']['message']['content'].insert(0, {'reasoningContent': {'reasoningText': {'text': 'private trace'}}})
    direct_bedrock.add_response('converse', reply, expected)
    result = turn(client, 'a', {'question': 'Find Ocean.', 'sources': ['library']})
    assert result['answer'] == 'Ocean [1].' and result['sources'][0]['book_id'] == 1


def test_model_test_rejects_plain_answer_instead_of_tool(app_data, direct_bedrock, caplog):
    client, state = app_data
    state.get(ub.User, 1).role |= constants.ROLE_ADMIN
    state.commit()
    url = '/reading-assistant/settings'
    headers = {'X-Test-User': '1'}
    page = client.get(url, headers=headers).text
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
    direct_bedrock.add_response('converse', bedrock_reply({'text': 'OK'}))
    notebook_semantic.save_chat_model('default-model', 1024)
    page = client.post(url, headers=headers, data=dict(action='save', csrf_token=csrf, model='second-model', max_output_tokens='42'))
    assert page.status_code == 200 and 'unusable answer or tool call' in page.text
    assert notebook_semantic.chat_settings() == ('default-model', 1024)
    assert 'stage=model_test' in caplog.text and 'library_tool_test_failed' in caplog.text


def test_slow_lookup_keeps_lease_and_repairs_bad_citation(library, monkeypatch):
    from time import time
    from cps import reading_assistant

    client, _, _ = library
    now = [time()]
    monkeypatch.setattr(reading_assistant, 'time', lambda: now[0])
    def infer(_, packet, timeout):
        if not packet['lookups']:
            now[0] += 180
            return dict(tool='library', arguments={'query': 'Ocean'})
        citation = '[1]' if 'citation_feedback' in packet['focus'] else '[7]'
        return dict(tool='answer', arguments={'text': 'Ocean ' + citation})
    monkeypatch.setattr(notebook_semantic, 'gateway_request', infer)
    result = turn(client, 'f', {'question': 'Find Ocean.'})
    assert result['state'] == 'ready' and result['answer'] == 'Ocean [1]'


@pytest.mark.parametrize('failure,category,detail', [
    ('max_tokens', 'output_limit', 'stop=max_tokens'),
    ('AccessDeniedException', 'access', 'aws_code=AccessDeniedException'),
    ('ValidationException', 'model_request', 'aws_code=ValidationException'),
])
def test_failed_question_reports_safe_reference(library, direct_bedrock, caplog, failure, category, detail):
    client, _, _ = library
    secret = 'sensitive content which must not be logged'
    if failure == 'max_tokens':
        reply = bedrock_reply({'text': secret})
        reply['stopReason'] = failure
        direct_bedrock.add_response('converse', reply)
    else:
        direct_bedrock.add_client_error('converse', failure, secret, response_meta={'RequestId': 'test-request-id'})
    result = turn(client, 'b', {'question': secret})
    assert result['state'] == 'failed' and result['error_code'] == category
    assert result['reference'] == 'b' * 12 and result['message']
    assert secret not in caplog.text and secret not in json.dumps(result)
    assert 'ref=' + result['reference'] in caplog.text and detail in caplog.text
    assert 'stage=model step=1' in caplog.text


def test_worker_logs_unexpected_tool_failure_without_its_arguments(library, monkeypatch, caplog):
    client, _, _ = library
    def fail(*args, **kwargs):
        raise RuntimeError('personal annotation')
    monkeypatch.setattr(reader_tools.ReaderTools, 'notes', fail)
    monkeypatch.setattr(notebook_semantic, 'gateway_request', lambda *args: dict(tool='notes', arguments={}))
    result = turn(client, 'c', {'question': 'personal question', 'sources': ['notes']})
    assert result['error_code'] == 'internal' and result['reference'] == 'c' * 12
    assert 'stage=tool step=1 tool=notes' in caplog.text and 'RuntimeError' in caplog.text
    assert 'personal annotation' not in caplog.text and 'personal question' not in caplog.text


@pytest.mark.parametrize('limit', [None, 1024])
def test_direct_embeddings_and_highlight_answer(app_data, direct_bedrock, limit):
    from io import BytesIO
    from botocore.response import StreamingBody
    from botocore.stub import ANY
    from cps import reader_bedrock

    notebook_semantic.save_chat_model('', limit)
    data = b'{"embedding":[0,5]}'
    direct_bedrock.add_response('invoke_model', {'contentType': 'application/json', 'body': StreamingBody(BytesIO(data), len(data))},
        {'modelId': reader_bedrock.TITAN, 'accept': 'application/json', 'contentType': 'application/json',
         'body': json.dumps({'inputText': 'an excerpt', 'dimensions': 1024})})
    vector, = notebook_semantic._embed(notebook_semantic.configuration(), ['an excerpt'], 4)
    assert list(vector) == [0., 1.]
    direct_bedrock.add_response('converse', bedrock_reply({'text': 'A theme [1].'}),
        dict(modelId='default-model', messages=ANY, system=ANY, inferenceConfig={'maxTokens': limit or 320}))
    assert notebook_semantic.gateway_request('/answer', dict(question='What theme?', excerpts=['an excerpt'],
                                             max_output_tokens=9999), 4) == {'answer': 'A theme [1].'}
    with pytest.raises(ValueError, match='Unconfigured Bedrock chat model'):
        notebook_semantic.gateway_request('/test', {'chat_model': 'outside-allowlist'}, 4)


def test_regional_catalog_and_profile_selection_without_env_model(app_data, bedrock_env, monkeypatch):
    from botocore.stub import Stubber
    from cps import reader_bedrock

    monkeypatch.delenv('CWA_CHAT_MODEL')
    monkeypatch.delenv('CWA_CHAT_MODELS')
    catalog = reader_bedrock._client(5, 'bedrock')
    monkeypatch.setattr(reader_bedrock, '_client', lambda timeout, service: catalog)
    model_id = 'example.reader-v1'
    arn = 'arn:aws:bedrock:eu-central-1::foundation-model/' + model_id
    summary = dict(modelId=model_id, modelArn=arn, modelName='Reader One', inputModalities=['TEXT'],
                   outputModalities=['TEXT'], inferenceTypesSupported=['ON_DEMAND'])
    profile_id = 'eu.' + model_id
    profile = dict(inferenceProfileId=profile_id, inferenceProfileName='Regional Reader',
                   inferenceProfileArn='arn:aws:bedrock:eu-central-1:123456789012:inference-profile/' + profile_id,
                   models=[{'modelArn': arn}], status='ACTIVE', type='SYSTEM_DEFINED')
    assert not notebook_semantic.bedrock_enabled()
    with Stubber(catalog) as stub:
        stub.add_response('list_foundation_models', {'modelSummaries': [
            summary, dict(summary, modelId='retired', modelLifecycle={'status': 'LEGACY'}),
            dict(summary, modelId='image-caption', inputModalities=['IMAGE'])
        ]}, {'byOutputModality': 'TEXT'})
        stub.add_response('list_inference_profiles', {'inferenceProfileSummaries': [], 'nextToken': 'next'}, {})
        stub.add_response('list_inference_profiles', {'inferenceProfileSummaries': [profile]}, {'nextToken': 'next'})
        options = notebook_semantic.gateway_request('/models', {}, 4)
        assert options['labels'] == {model_id: 'Reader One', profile_id: 'Regional Reader'}
        assert not options['unavailable']
        stub.assert_no_pending_responses()
    notebook_semantic.save_chat_model(profile_id)
    assert notebook_semantic.bedrock_enabled()
    with Stubber(catalog) as stub:
        stub.add_client_error('list_foundation_models', 'AccessDeniedException')
        stub.add_response('list_inference_profiles', {'inferenceProfileSummaries': [profile]}, {})
        options = notebook_semantic.gateway_request('/models', {}, 4)
        assert options['labels'] == {profile_id: 'Regional Reader'}
        assert options['unavailable'] == ['bedrock:ListFoundationModels']
    with Stubber(catalog) as stub:
        stub.add_client_error('list_foundation_models', 'AccessDeniedException')
        stub.add_client_error('list_inference_profiles', 'AccessDeniedException')
        options = notebook_semantic.gateway_request('/models', {}, 4)
        assert options['models'] == [profile_id]
        assert options['unavailable'] == ['bedrock:ListFoundationModels', 'bedrock:ListInferenceProfiles']


def test_assistant_relational_search_is_scoped_and_rechecks_catalog(library, monkeypatch):
    client, state, _ = library
    assert put(client, [annotation(text='A lamp over the sea')]).status_code == 200
    assert put(client, [annotation(text='Other notebook')], user=2).status_code == 200
    requests = {
        'Count titles': ("WITH own AS (SELECT id FROM books) SELECT m.value, count(DISTINCT own.id) FROM own "
                         "JOIN metadata m ON m.book_id=own.id WHERE field='tag' GROUP BY m.value", [['sea', 2]]),
        'Read notes': ("SELECT chapter, count(*) FROM highlights WHERE passage LIKE '%lamp%' GROUP BY chapter", [['Capitolo 1', 1]]),
        'Note count': ("SELECT count(*) FROM highlights", [[1]]),
    }
    def infer(_, packet, timeout):
        question = packet['question']
        sql, expected = requests[question]
        if not packet['lookups']:
            return {'tool': 'query_data', 'arguments': {'sql': sql}}
        assert packet['lookups'][0]['status'] == 'found', packet['lookups']
        assert packet['evidence'][0]['rows'] == expected
        return {'tool': 'answer', 'arguments': {'text': 'Result [1]'}}
    monkeypatch.setattr(notebook_semantic, 'gateway_request', infer)
    for rid, question in enumerate(('Read notes', 'Note count', 'Count titles'), 1):
        assert turn(client, str(rid), {'question': question})['state'] == 'ready'
    state.get(ub.User, 1).denied_tags = 'sea,private'
    state.commit()
    assert client.get('/kosync/assistant/'+'3'*32, headers=device(1)).json['state'] == 'unavailable_book'


def test_assistant_relational_queries_respect_focus_and_recover(library, monkeypatch):
    client, _, _ = library
    operations = ['SELECT title FROM books', 'DELETE FROM highlights', 'SELECT count(*) AS n FROM highlights']
    def infer(_, packet, timeout):
        assert set(packet['focus']['query_tables']) == {'highlights'}
        calls = packet['lookups']
        if calls:
            assert calls[-1]['status'] == ('found' if len(calls) == 3 else 'invalid_query')
        if len(calls) < len(operations):
            return dict(tool='query_data', arguments={'sql': operations[len(calls)]})
        assert packet['evidence'][0]['columns'] == ['n'] and packet['evidence'][0]['rows'] == [[0]]
        return dict(tool='answer', arguments={'text': 'Zero [1].'})
    monkeypatch.setattr(notebook_semantic, 'gateway_request', infer)
    assert turn(client, 'f', {'question':'How many?', 'sources':['notes']})['state'] == 'ready'


def test_catalog_vectors_cache_and_filter_candidates_with_reader_permissions(library, monkeypatch):
    from array import array
    client, _, _ = library
    inputs = []
    def embed(provider, texts, timeout):
        inputs.extend(texts)
        return [array('f', [1,0] if 'Ocean' in s or s == 'voyage' else [0,1]) for s in texts]
    monkeypatch.setattr(notebook_semantic, '_embed', embed)
    def infer(_, packet, timeout):
        if not packet['lookups']:
            return dict(tool='library', arguments={'concept':'voyage'})
        assert [c['title'] for c in packet['evidence']] == ['Ocean']
        return dict(tool='answer', arguments={'text':'Ocean [1].'})
    monkeypatch.setattr(notebook_semantic, 'gateway_request', infer)
    assert turn(client, 'a', {'question':'A book about voyages?'})['state'] == 'ready'
    assert all('Other reader only' not in t for t in inputs)
    inputs.clear()
    assert turn(client, 'b', {'question':'Try again.'})['state'] == 'ready'
    assert inputs == ['voyage']


def test_reading_time_joins_only_the_readers_annotated_editions(library, monkeypatch):
    from .test_reading_notebook import DOCUMENT

    client, _, _ = library
    assert put(client, [annotation()]).status_code == 200
    for user, seconds in [(1, 120), (2, 450)]:
        payload = dict(version=1, books={DOCUMENT: ['Different catalog spelling', 'Author']},
                       pages=[[DOCUMENT, 12, 1796328000, seconds, '2026-12-03']])
        assert client.put('/kosync/reading-activity', headers=device(user), json=payload).status_code == 200

    def infer(_, packet, timeout):
        if not packet['lookups']:
            return dict(tool='query_data', arguments={'sql': 'SELECT sum(seconds) FROM reading '
                        'WHERE edition_ref IN (SELECT edition_ref FROM highlights)'})
        assert packet['evidence'][0]['rows'] == [[120]]
        return dict(tool='answer', arguments={'text': 'Two minutes [1].'})

    monkeypatch.setattr(notebook_semantic, 'gateway_request', infer)
    assert turn(client, 'e', {'question': 'Time spent on books with my notes?'})['state'] == 'ready'


def test_chat_markdown_uses_only_semantic_elements_and_known_citations():
    from cps.reader_markup import answer_blocks

    blocks = answer_blocks("## Title\n\n- **Bold** *italic* [2] [8]\n- `code [2]`\n\n> Text <b>literal</b>\n\n"
                           "[Label](https://example.org/private) ![cover](https://example.org/image)", [{"number": 2}])
    def walk(nodes):
        for node in nodes:
            yield node
            if isinstance(node, dict):
                yield from walk(node.get("children", []))
    nodes = list(walk(blocks))
    assert {"h2", "strong", "em", "ul", "li", "code", "blockquote"} <= {n.get("tag") for n in nodes if isinstance(n, dict)}
    assert nodes.count({"ref": 2}) == 1 and not any(n == {"ref": 8} for n in nodes)
    text = "".join(n for n in nodes if isinstance(n, str))
    assert "[8]" in text and "code [2]" in text and "<b>literal</b>" in text
    assert "Label" in text and "cover" in text and "example.org" not in text


def test_named_bedrock_tool_uses_saved_catalog_connection(library, monkeypatch):
    from cryptography.fernet import Fernet
    from cps import reader_bedrock, zlibrary_catalog
    from cps.config_sql import ConfigSQL

    client, state, _ = library
    config = ConfigSQL()
    config._fernet = Fernet(Fernet.generate_key())
    monkeypatch.setattr(zlibrary_catalog, 'config', config)
    origin = 'https://catalog.example.test'
    state.add(ub.ZLibraryConnection(id=1, origin=origin, session_token=config.encrypt_secret(json.dumps(['101', 'fixture-session']))))
    state.get(ub.User, 1).role |= constants.ROLE_UPLOAD
    state.commit()
    monkeypatch.delenv('CWA_INFERENCE_TOKEN_FILE')
    for key, value in [('CWA_CHAT_MODEL', 'test-model'), ('CWA_AWS_REGION', 'eu-central-1'), ('AWS_BEARER_TOKEN_BEDROCK', 'fixture')]:
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(reader_bedrock, '_client', lambda _: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(zlibrary_catalog, '_epub_upload_allowed', lambda: True)
    searches = []

    def catalog(connection, query, page, languages, formats):
        assert connection == (origin, '101', 'fixture-session')
        searches.append((query, formats))
        return {'books': [dict(title='Ocean', author='Example', extension='epub', id=19, hash='fixture-book')]}

    def model(_, model, system, content, max_tokens, toolConfig):
        packet = json.loads(content)
        assert 'fixture-session' not in content and 'import_token' not in content
        names = [item['toolSpec']['name'] for item in toolConfig['tools']]
        if not packet['lookups']:
            assert names == ['search_zlibrary']
            assert toolConfig['tools'][0]['toolSpec']['inputSchema']['json']['required'] == ['query']
            return [{'toolUse': {'name': 'search_zlibrary', 'input': {'query': 'Ocean'}}}]
        assert packet['lookups'] == [dict(tool='search_zlibrary', query='Ocean', numbers=[1], status='found')]
        return [{'toolUse': {'name': 'answer', 'input': {'text': '**Ocean** [1]'}}}]

    monkeypatch.setattr(zlibrary_catalog, '_post_search', catalog)
    monkeypatch.setattr(reader_bedrock, '_chat', model)
    result = turn(client, 'd', dict(question='Cerca Ocean su Z-Library'))
    assert result['state'] == 'ready' and searches == [('Ocean', ('epub',))]
    assert result['sources'][0]['import_token'] and result['catalog_results'] == result['sources']
    assert result['blocks'][0]['children'][0] == {'tag': 'strong', 'children': ['Ocean']}


def test_citations_open_the_individual_excerpt_and_keep_it_on_follow_up(library, monkeypatch):
    client, _, _ = library
    entries = [annotation(key=key * 32, text=text) for key, text in [('b', 'First excerpt'), ('c', 'Second excerpt')]]
    assert put(client, entries).status_code == 200

    def model(_, packet, __):
        if packet['history']:
            assert 'Second excerpt' not in json.dumps(packet['history'])
            return dict(tool='answer', arguments={'text': 'Thank you.'})
        if not packet['lookups']:
            return dict(tool='query_data', arguments={'sql': 'SELECT title, authors, chapter, passage, note FROM highlights ORDER BY passage'})
        assert packet['lookups'][0]['numbers'] == [1, 2]
        return dict(tool='answer', arguments={'text': '```markdown\n**Look here** [2]\n```'})

    monkeypatch.setattr(notebook_semantic, 'gateway_request', model)
    first = turn(client, 'b', dict(question='Show the second excerpt', sources=['notes']))
    assert first['blocks'][0]['children'] == [dict(tag='strong', children=['Look here']), ' ', dict(ref=2)]
    source, = first['sources']
    assert source['number'] == 2 and source['title'] == 'Libro di prova'
    assert {'tag': 'blockquote', 'children': ['Second excerpt']} in source['detail_blocks']
    assert 'Autore · Capitolo 1' in source['text'] and 'La mia nota' in source['text']
    assert 'First excerpt' not in source['text'] and '"columns"' not in source['text']
    assert client.get('/kosync/assistant/' + 'b' * 32, headers=device(1)).json['sources'][0]['text'] == source['text']
    following = turn(client, 'c', dict(question='Thanks', sources=['notes']))
    assert following['previous_turns'][0]['sources'] == [source]


def test_older_query_reference_is_presented_as_reader_content(library):
    from cps.reader_markup import source_for_reader
    with library[0].application.test_request_context():
        source = source_for_reader(dict(number=1, kind='analysis', title='Library search results',
            text=json.dumps({'columns': ['title', 'chapter', 'passage', 'note'], 'rows': [['Sea', 'Two', '<p>literal</p>', 'My note']]})), True)
        assert '"rows"' not in source['text'] and 'Two' in source['text'] and 'My note' in source['text']
        assert {'tag': 'blockquote', 'children': ['<p>literal</p>']} in source['detail_blocks']
        count = source_for_reader(dict(number=2, kind='analysis', columns=['count(*)'], rows=[[0]]), True)
        assert count['text'] == 'Count · 0'


def test_recommendation_turn_resolves_each_new_book_before_reply(library, monkeypatch):
    from cps import reader_bedrock, zlibrary_catalog

    client, state, _ = library
    state.get(ub.User, 1).role |= constants.ROLE_UPLOAD
    state.commit()
    calibre_db.session.add(db.Authors('George Orwell', 'Orwell, George'))
    calibre_db.session.flush()
    author_id = calibre_db.session.query(db.Authors.id).scalar()
    calibre_db.session.query(db.Books).filter_by(id=1).update(dict(title='1984'))
    calibre_db.session.execute(db.books_authors_link.insert().values(book=1, author=author_id))
    calibre_db.session.commit()
    monkeypatch.setattr(zlibrary_catalog, '_epub_upload_allowed', lambda: True)
    monkeypatch.delenv('CWA_INFERENCE_TOKEN_FILE')
    for k, v in [('CWA_CHAT_MODEL', 'model'), ('CWA_AWS_REGION', 'test'), ('AWS_BEARER_TOKEN_BEDROCK', 'fixture')]:
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(reader_bedrock, '_client', lambda _: SimpleNamespace(close=lambda: None))
    books = [dict(title=t, author=a) for t, a in [('Il problema dei tre corpi', 'Liu Cixin'),
             ("Il complotto contro l'America", 'Philip Roth'), ('1984', 'George Orwell')]]
    queries = []

    def search(query, **options):
        assert options['import_user'] == 1 and options['formats'] == ('epub',)
        item = books[len(queries)]
        assert query == item['title'] + ' ' + item['author']
        queries.append(query)
        # Wrong author, correct edition far down the results, accented/case variants, no token vs importable.
        rows = [dict(title=item['title'], author='Different Author', format='EPUB')] * 6
        rows += [dict(**item, format='EPUB'), dict(**item, format='EPUB', import_token='edition-' + str(len(queries)),
                                                   description='A spoiler-free synopsis.')]
        return {'books': rows}

    def model(_, model, system, content, max_tokens, toolConfig):
        packet = json.loads(content)
        spec = next(s['toolSpec'] for s in toolConfig['tools'] if s['toolSpec']['name'] == 'answer')
        if not packet['finish']:
            assert 'recommendations' in spec['inputSchema']['json']['required']
            return [{'toolUse': {'name': 'answer', 'input': {'text': 'Una prima scelta.', 'recommendations': books}}}]
        assert 'search_zlibrary' in packet['focus']['tools']
        assert len(toolConfig['tools']) == 1 and 'import_token' not in content and 'edition-2' not in content
        assert 'spoiler-free synopsis' not in content
        checked = packet['focus']['recommendation_results']
        assert [r['numbers'] for r in checked] == [[1, 2], [3, 4], [5, 6, 7]]
        assert checked[-1]['outcome'] == 'In the CWA library. Matching Z-Library editions.'
        return [{'text': 'Due scoperte [1] [3]. Hai già 1984 [5].'}]

    monkeypatch.setattr(zlibrary_catalog, 'search', search)
    monkeypatch.setattr(reader_bedrock, '_chat', model)
    result = turn(client, 'a', dict(question='Mi consigli tre romanzi?'))
    assert result['state'] == 'ready' and len(queries) == 3
    assert [c.get('import_token') for c in result['catalog_results']] == [
        'edition-1', None, 'edition-2', None, 'edition-3', None]
    assert result['sources'][-1]['kind'] == 'book' and result['catalog_results'][0]['description']
    assert 'suggested_books' not in result


def test_one_failed_suggestion_preserves_other_tiles_and_keeps_codes_out_of_model(library, monkeypatch, caplog):
    from cps import zlibrary_catalog
    client, _, _ = library
    books = [dict(title=t, author='A. Writer') for t in ('North', 'South', 'East')]

    def search(query, **options):
        if query.startswith('North'):
            raise zlibrary_catalog.CatalogError('provider_unavailable', 502, 'http_503')
        return {'books': [dict(**books[1], format='EPUB')] if query.startswith('South') else []}

    def infer(_, packet, __):
        if not packet['finish']:
            return dict(tool='answer', arguments=dict(text='Three novels.', recommendations=books))
        results = packet['focus']['recommendation_results']
        assert results[0]['numbers'] == [] and 'Try again later' in results[0]['outcome']
        assert results[1]['numbers'] == [1] and 'No matching edition' in results[2]['outcome']
        assert 'provider_unavailable' not in json.dumps(packet)
        return dict(tool='answer', arguments=dict(text='South [1].'))

    monkeypatch.setattr(zlibrary_catalog, 'search', search)
    monkeypatch.setattr(notebook_semantic, 'gateway_request', infer)
    result = turn(client, 'b', dict(question='Consigliami tre romanzi'))
    assert result['state'] == 'ready' and [e['title'] for e in result['catalog_results']] == ['South']
    assert 'code=provider_unavailable detail=http_503' in caplog.text


def test_prose_recommendation_after_private_context_uses_clean_shortlist(library, monkeypatch):
    from cps import zlibrary_catalog
    client, _, _ = library
    private = 'private note disguised as a title'
    monkeypatch.setattr(reader_tools.ReaderTools, 'notes', lambda self: ([dict(kind='note', title='Notebook', text=private)], {}))
    queries = []

    def infer(_, packet, __):
        if packet['focus'].get('catalog_shortlist'):
            assert private not in json.dumps(packet) and packet['evidence'] == packet['history'] == []
            return dict(tool='answer', arguments=dict(text='', recommendations=[dict(title='Moonrise', author='A. Writer')]))
        if not packet['lookups']:
            return dict(tool='notes', arguments={})
        if not packet['finish']:
            return dict(tool='answer', arguments=dict(text='Ti consiglio **' + private + '**.'))
        return dict(tool='answer', arguments=dict(text='Moonrise [2].'))

    def search(query, **_):
        queries.append(query)
        return {'books': [dict(title='Moonrise', author='A. Writer', format='EPUB')]}

    monkeypatch.setattr(zlibrary_catalog, 'search', search)
    monkeypatch.setattr(notebook_semantic, 'gateway_request', infer)
    result = turn(client, 'c', dict(question='Consigliami un libro sulla base delle mie sottolineature'))
    assert result['state'] == 'ready' and result['catalog_results'][0]['title'] == 'Moonrise'
    assert queries == ['Moonrise A. Writer']


def test_library_only_never_sends_recommendations_outside_cwa(library, monkeypatch):
    client, _, _ = library
    def model(_, packet, __):
        assert 'resolve_suggestions' not in packet['focus'] and not packet['external']
        return dict(tool='answer', arguments=dict(text='Ocean.', recommendations=[dict(title='Ocean', author='A. Writer')]))
    monkeypatch.setattr(notebook_semantic, 'gateway_request', model)
    monkeypatch.setattr(reader_tools.ReaderTools, 'external', lambda *a, **kw: pytest.fail('External request'))
    assert turn(client, 'f', dict(question='Consigliami un libro', sources=['library']))['catalog_results'] == []


def test_failed_explicit_search_reports_actual_problem_in_reader_language(library, monkeypatch, tmp_path):
    from pathlib import Path
    from babel.messages.mofile import write_mo
    from babel.messages.pofile import read_po
    from flask_babel import Babel
    from cps import zlibrary_catalog
    client, state, _ = library
    translations = tmp_path / 'translations'
    messages = translations / 'it/LC_MESSAGES/messages.mo'
    messages.parent.mkdir(parents=True)
    with Path('cps/translations/it/LC_MESSAGES/messages.po').open() as source, messages.open('wb') as target:
        write_mo(target, read_po(source))
    Babel(client.application, default_translation_directories=str(translations))
    state.get(ub.User, 1).locale = 'it'
    state.commit()
    def fail(*args, **kwargs):
        raise zlibrary_catalog.CatalogError('provider_unavailable', 502, 'invalid_json')
    def model(_, packet, __):
        if not packet['lookups']:
            return dict(tool='search_zlibrary', arguments=dict(query='North'))
        assert 'provider_unavailable' not in json.dumps(packet)
        return dict(tool='answer', arguments=dict(text='provider_unavailable, tool disabled here'))
    monkeypatch.setattr(zlibrary_catalog, 'search', fail)
    monkeypatch.setattr(notebook_semantic, 'gateway_request', model)
    result = turn(client, 'd', dict(question='Cerca North su Z-Library'))
    assert result['answer'] == 'Non sono riuscito a verificare le edizioni su Z-Library. Riprova tra poco.'
    assert result['catalog_results'] == []

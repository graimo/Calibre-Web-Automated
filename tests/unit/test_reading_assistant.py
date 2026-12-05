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
from .test_reading_notebook import app_data, device

pytestmark = pytest.mark.unit


@pytest.fixture
def library(app_data, tmp_path, monkeypatch):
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
    path = "/kosync/assistant/" + rid * 32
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
            return dict(tool="answer", arguments={"text": "Ocean [1] and Tides [2]."})
        name, args = steps[len(packet["lookups"])]
        return dict(tool=name, arguments=args)

    monkeypatch.setattr(notebook_semantic, "gateway_request", inference)
    first = turn(client, "b", {"question": "What should I read?"})
    assert first["state"] == "ready" and [s["title"] for s in first["sources"]] == ["Ocean", "Tides"]
    follow = turn(client, "c", {"question": "Why the second one?"})
    assert follow["sources"][0]["title"] == "Tides"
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
    assert turn(client, "4", {"question": "Find Ocean"})["sources"] == []
    assert turn(client, "5", {"question": "Find something", "external": True})["sources"] == []
    card = turn(client, "6", {"question": "Find Ocean", "external": True})["sources"][0]
    assert queries == [("Ocean", 1, ("italian",), ("epub",))] and card["import_token"] == "reader-only"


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
                assert "external" not in packet["focus"]["tools"] and not packet["external"]
                return {"tool": "library", "arguments": {"query": "Moonrise"}}
            if len(calls) == 1:
                assert calls[0]["numbers"] == [] and packet["external"]
                return {"tool": "external", "arguments": {"query": "Moonrise"}}
            return {"tool": "answer", "arguments": {"text": "Available on Z-Library [1]."}}
        assert packet["history"][-1]["sources"][0]["title"] == "Moonrise"
        assert packet["focus"]["tools"] == ["notes"]
        if not calls:
            return {"tool": "external", "arguments": {"query": "Moonrise"}}
        assert calls[0].get("unavailable") and not packet["evidence"]
        return {"tool": "answer", "arguments": {"text": "Which passage do you remember?"}}

    monkeypatch.setattr(zlibrary_catalog, "search", search)
    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    assert turn(client, "1", {"question": "Find Moonrise", "sources": []})["sources"][0]["kind"] == "external"
    assert turn(client, "2", {"question": "Did I highlight it?", "sources": ["notes"]})["state"] == "ready"
    assert external == ["Moonrise"]


def test_focused_discovery_can_propose_new_titles_without_forwarding_private_evidence(library, monkeypatch):
    from cps import zlibrary_catalog

    client, _, _ = library
    queries = []

    def infer(_, packet, timeout):
        if packet["focus"].get("catalog_query"):
            assert packet["history"] == packet["evidence"] == packet["lookups"] == []
            assert "private phrase" not in json.dumps(packet)
            return {"tool": "external", "arguments": {"query": "Moonrise"}}
        assert packet["focus"]["tools"] == ["external", "notes"]
        if not packet["lookups"]:
            return {"tool": "notes", "arguments": {"query": "the sea"}}
        if len(packet["lookups"]) == 1:
            assert packet["evidence"][0]["text"] == "private phrase"
            return {"tool": "external", "arguments": {"query": "private phrase"}}
        assert packet["lookups"][-1]["query"] == "Moonrise"
        return {"tool": "answer", "arguments": {"text": "Try Moonrise [2]."}}

    def search(query, **kwargs):
        queries.append(query)
        return {"books": [{"title": "Moonrise"}]}

    monkeypatch.setattr(reader_tools.ReaderTools, "notes", lambda self, query: [
        {"kind": "note", "title": "Private notebook", "text": "private phrase"}
    ])
    monkeypatch.setattr(zlibrary_catalog, "search", search)
    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    answer = turn(client, "1", {"question": "Suggest another sea novel", "sources": ["external", "notes"]})
    assert queries == ["Moonrise"] and answer["sources"][0]["title"] == "Moonrise"


def test_new_recommendation_already_owned_is_found_before_external_search(library, monkeypatch):
    client, _, _ = library

    def infer(_, packet, timeout):
        if packet["focus"].get("catalog_query"):
            return {"tool": "external", "arguments": {"query": "Tides"}}
        if not packet["lookups"]:
            return {"tool": "library", "arguments": {"query": "sailing"}}
        if len(packet["lookups"]) == 1:
            return {"tool": "external", "arguments": {"query": "Tides"}}
        assert packet["lookups"][-1]["found_before_external"] and packet["evidence"][0]["kind"] == "book"
        return {"tool": "answer", "arguments": {"text": "You already have Tides [1]."}}

    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    monkeypatch.setattr(reader_tools.ReaderTools, "external", lambda *args, **kwargs: pytest.fail("Unexpected external search"))
    assert turn(client, "1", {"question": "Recommend a sailing novel"})["sources"][0]["title"] == "Tides"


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
    assert reader_epub.read(path, 2, ["secret"])[0]["text"] == "Secret ending."
    write("missing")
    with pytest.raises(reader_epub.Unavailable):
        reader_epub.read(path, 1)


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

# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

from datetime import datetime, timezone, timedelta
from importlib import import_module
from types import SimpleNamespace

import pytest
from flask import Flask, g, request
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from cps import calibre_db, config, db, owner_library, ub
from cps.constants import ROLE_ANONYMOUS, ZLIBRARY_PENDING_IDENTIFIER
from cps.library_feed import group_checksums, iso_utc, serialize_book
from cps.owner_library import diff_owner_ids


pytestmark = pytest.mark.unit


def _book(**overrides):
    base = dict(
        id=7,
        uuid="uuid-7",
        title="Il nome della rosa",
        authors=[SimpleNamespace(name="Eco| Umberto")],
        series=[SimpleNamespace(name="Gialli")],
        series_index="2.0",
        data=[
            SimpleNamespace(format="epub", uncompressed_size=1234),
            SimpleNamespace(format="PDF", uncompressed_size=999),
        ],
        timestamp=datetime(2024, 1, 2, 3, 4, 5),
        last_modified=datetime(2025, 6, 7, 8, 9, 10, tzinfo=timezone.utc),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _ctx(**overrides):
    base = {"checksums": {}, "grants": {}, "user_names": {}, "shelves": {}, "read": {}}
    base.update(overrides)
    return base


def _url(book_id, fmt):
    return f"/opds/download/{book_id}/{fmt.lower()}/"


@pytest.fixture
def catalog_api(monkeypatch):
    protocol = import_module("cps.progress_syncing.protocols.kosync")
    app_engine = create_engine("sqlite://")
    books_engine = create_engine("sqlite://", execution_options={"schema_translate_map": {"calibre": None}})
    ub.Base.metadata.create_all(app_engine)
    db.Base.metadata.create_all(books_engine)
    with Session(app_engine) as state, Session(books_engine) as books:
        books.execute(db.Books.__table__.insert(), [
            {"id": 7, "uuid": "uuid-7", "title": "Shared"},
            {"id": 9, "uuid": "uuid-9", "title": "Private"},
        ])
        books.commit()
        user_one = ub.User(id=1, name="owner", email="owner@example.test", password="unused")
        user_two = ub.User(id=2, name="reader", email="reader@example.test", password="unused")
        state.add_all([user_one, user_two, ub.Shelf(id=12, name="Da leggere", user_id=1),
                       ub.Shelf(id=13, name="Favorites", user_id=2)])
        state.commit()
        app = Flask(__name__)
        app.register_blueprint(protocol.kosync)
        monkeypatch.setattr(ub, "session", state, raising=False)
        monkeypatch.setattr(calibre_db, "session", books)
        monkeypatch.setattr(calibre_db, "ensure_session", lambda: None)
        monkeypatch.setattr(calibre_db, "common_filters", lambda _archived=False: db.Books.id.in_(
            [7, 9] if g.flask_httpauth_user.id == 1 else [7]
        ))
        monkeypatch.setattr(protocol, "_require_kosync_enabled", lambda: None)
        monkeypatch.setattr(protocol, "authenticate_user", lambda: state.get(
            ub.User, request.headers.get("X-Test-Account", type=int)
        ) if "X-Test-Account" in request.headers else None)
        yield app.test_client(), state, protocol
    books_engine.dispose()
    app_engine.dispose()


def test_catalog_includes_empty_shelves_owned_by_the_signed_in_user(catalog_api):
    client, _, _ = catalog_api
    path = "/kosync/library"
    owner = client.get(path, headers={"X-Test-Account": "1"}).json
    recipient = client.get(path, headers={"X-Test-Account": "2"}).json
    assert owner["books"] == recipient["books"] == []
    assert owner["shelves"] == ["Da leggere"]
    assert recipient["shelves"] == ["Favorites"]


def test_book_cover_labels_use_only_the_recipients_sharing_history(catalog_api, monkeypatch):
    _, state, _ = catalog_api
    templates = import_module("cps.render_template")
    visible = calibre_db.session.get(db.Books, 7)
    own_book = calibre_db.session.get(db.Books, 9)
    state.add_all([
        ub.OwnerGrant(book_id=visible.id, user_id=2, granted_by_user_id=1),
        ub.OwnerGrant(book_id=own_book.id, user_id=2),
    ])
    state.commit()
    monkeypatch.setattr(templates, "current_user", state.get(ub.User, 2))
    assert templates._book_sharers("index.html", {
        "entries": [SimpleNamespace(Books=visible), SimpleNamespace(Books=own_book)],
        "random": False,
    }) == {visible.id: "owner"}
    assert templates._book_sharers("detail.html", {"entry": visible}) == {visible.id: "owner"}
    monkeypatch.setattr(templates, "current_user", state.get(ub.User, 1))
    assert templates._book_sharers("detail.html", {"entry": visible}) == {}


def test_browsing_lists_visible_books_in_other_formats_without_changing_epub_sync(catalog_api):
    client, _, _ = catalog_api
    books = calibre_db.session
    books.execute(db.Data.__table__.insert(), [
        {"book": 7, "format": "PDF", "uncompressed_size": 123, "name": "shared"},
        {"book": 9, "format": "EPUB", "uncompressed_size": 456, "name": "private"},
    ])
    books.commit()
    path = "/kosync/library"
    owner = {"X-Test-Account": "1"}
    recipient = {"X-Test-Account": "2"}
    assert [book["id"] for book in client.get(path, headers=owner).json["books"]] == [9]
    assert not client.get(path, headers=recipient).json["books"]
    visible = client.get(path + "?catalog=1", headers=recipient).json["books"]
    assert [book["id"] for book in visible] == [7]
    assert visible[0]["formats"][0]["format"] == "PDF"


def test_browsing_and_sync_wait_for_zlibrary_processing(catalog_api):
    client, _, _ = catalog_api
    books = calibre_db.session
    books.execute(db.Data.__table__.insert(), {
        "book": 9, "format": "EPUB", "uncompressed_size": 456, "name": "pending",
    })
    pending = db.Identifiers("receipt", ZLIBRARY_PENDING_IDENTIFIER, 9)
    books.add(pending)
    books.commit()
    owner = {"X-Test-Account": "1"}
    for path in ("/kosync/library", "/kosync/library?catalog=1"):
        assert 9 not in [book["id"] for book in client.get(path, headers=owner).json["books"]]
    pending.type = "cwa-zlibrary"
    books.commit()
    for path in ("/kosync/library", "/kosync/library?catalog=1"):
        assert 9 in [book["id"] for book in client.get(path, headers=owner).json["books"]]


def test_shared_highlights_need_book_ownership_direct_sharing_and_author_consent(catalog_api, monkeypatch):
    client, state, _ = catalog_api
    books = calibre_db.session
    document = "a" * 32
    books.execute(db.Data.__table__.insert(), {"book": 7, "format": "EPUB", "name": "test", "uncompressed_size": 1})
    books.add(db.BookFormatChecksum(7, "EPUB", document))
    books.commit()
    state.add(ub.User(id=3, name="other", email="other@example.test", password="unused"))
    state.add(ub.OwnerGrant(book_id=7, user_id=2, granted_by_user_id=1, source=ub.OwnerGrant.SOURCE_SHARE))
    state.commit()
    owners = [1, 2, 3]
    monkeypatch.setattr(owner_library, "get_book_owner_ids", lambda _book: owners)
    path = f"/kosync/notebook/shared?document={document}"
    author, reader, other = ({"X-Test-Account": str(uid)} for uid in (1, 2, 3))
    excerpt = {"start": "/body/p[1].1", "end": "/body/p[1].5", "text": "A quote"}
    share = {"action": "publish", "entries": [dict(excerpt, note="A private note")]}

    assert client.get(path).status_code == 401
    assert client.get(path, headers=other).status_code == 404
    assert client.get(path, headers=reader).json["entries"] == []
    assert client.put(path, headers=author, json=share).json["published"] is True
    result = client.get(path, headers=reader)
    assert result.json["entries"] == [dict(excerpt, shared_by="owner")]
    assert result.headers["Cache-Control"] == "private, no-store"
    assert client.get(path, headers=author).json["entries"] == []
    assert client.get(path.replace(document, "b" * 32), headers=reader).status_code == 404

    owners.remove(2)
    assert client.get(path, headers=reader).status_code == 404
    owners.append(2)
    assert client.put(path, headers=author, json={"action": "update", "entries": []}).json["published"] is True
    assert client.get(path, headers=reader).json["entries"] == []
    assert client.put(path, headers=author, json={"action": "revoke"}).json["published"] is False
    assert client.put(path, headers=author, json={"action": "update", "entries": [excerpt]}).json["published"] is False
    assert client.get(path, headers=reader).json["entries"] == []


def test_finished_status_is_private_and_separate_from_position(catalog_api):
    client, state, protocol = catalog_api
    path = "/kosync/library/finished"
    owner, recipient = {"X-Test-Account": "1"}, {"X-Test-Account": "2"}
    finish = {"id": 7, "uuid": "uuid-7", "expected": False, "finished": True}
    assert client.put(path, json={"books": [finish]}).status_code == 401
    assert client.put(path, headers=owner, json={"books": [finish, finish]}).status_code == 400
    assert client.put(path, headers=recipient, json={"books": [
        dict(finish, id=9, uuid="uuid-9"), dict(finish, uuid="old-uuid"),
    ]}).json["books"] == []
    assert client.put(path, headers=owner, json={"books": [finish]}).json["books"][0]["finished"] is True
    assert client.put(path, headers=recipient, json={"books": [
        dict(finish, expected=True, finished=False),
    ]}).json["books"][0]["finished"] is False
    assert client.put(path, headers=owner, json={"books": [
        dict(finish, expected=False, finished=False),
    ]}).json["books"][0]["finished"] is True
    user = state.get(ub.User, 1)
    protocol.update_book_read_status(user, 7, 42, managed=True)
    assert state.query(ub.ReadBook).one().read_status == ub.ReadBook.STATUS_FINISHED
    assert client.put(path, headers=owner, json={"books": [
        dict(finish, expected=True, finished=False),
    ]}).json["books"][0]["finished"] is False
    protocol.update_book_read_status(user, 7, 99, managed=True)
    assert state.query(ub.ReadBook).one().read_status == ub.ReadBook.STATUS_IN_PROGRESS


def test_shelf_edits_are_private_idempotent_and_bound_to_the_book(catalog_api):
    client, state, _ = catalog_api
    owner, recipient = {"X-Test-Account": "1"}, {"X-Test-Account": "2"}
    path = "/kosync/library/7/shelves"
    add = {"id": 12, "uuid": "uuid-7", "included": True}
    assert client.get("/kosync/library/9/shelves", headers=recipient).status_code == 404
    assert client.put(path, headers=recipient, json=add).status_code == 403
    assert client.put(path, headers=owner, json=dict(add, uuid="old-uuid")).status_code == 404
    for _ in range(2):
        response = client.put(path, headers=owner, json=add)
        assert response.json["shelves"] == [{"id": 12, "name": "Da leggere", "included": True, "editable": True}]
    assert state.query(ub.BookShelf).count() == 1
    response = client.put(path, headers=owner, json=dict(add, included=False))
    assert response.json["shelves"][0]["included"] is False
    assert state.query(ub.BookShelf).count() == 0


def test_kindle_sharing_checks_book_access_and_preserves_existing_owners(catalog_api, monkeypatch):
    client, state, _ = catalog_api
    owners = {7: [1, 3], 9: [1]}
    state.add_all([
        ub.User(id=3, name="co-owner", email="co-owner@example.test", password="unused"),
        ub.User(id=4, name="guest", email="guest@example.test", password="unused", role=ROLE_ANONYMOUS),
    ])
    state.commit()
    monkeypatch.setattr(config, "config_restricted_column", 5, raising=False)
    monkeypatch.setattr(owner_library, "get_owner_column", lambda _session=None: SimpleNamespace(id=5))
    monkeypatch.setattr(owner_library, "get_book_owner_ids", lambda book, _col: owners[book.id])

    def add_owners(book, added, _col, *, granted_by, source):
        assert added == [2] and granted_by == 1 and source == ub.OwnerGrant.SOURCE_SHARE
        owners[book.id].extend(added)
        owner_library.record_grants(book.id, added, granted_by=granted_by, source=source)

    monkeypatch.setattr(owner_library, "add_book_owners", add_owners)
    owner, recipient, guest = ({"X-Test-Account": str(uid)} for uid in (1, 2, 4))
    path = "/kosync/library/7/share"
    roster = path + "?uuid=uuid-7"
    share = {"uuid": "uuid-7", "recipient_id": 2}
    assert client.get(roster).status_code == 401
    assert client.get(roster, headers=guest).status_code == 401
    assert client.get("/kosync/library/9/share?uuid=uuid-9", headers=recipient).status_code == 404
    assert client.get(roster, headers=recipient).status_code == 403
    assert client.put(path, headers=recipient, json=dict(share, recipient_id=3)).status_code == 403
    assert client.get("/kosync/library/7", headers=recipient).json["can_share"] is False
    assert client.get("/kosync/library/7", headers=owner).json["can_share"] is True
    response = client.get(roster, headers=owner)
    assert response.json["recipients"] == [{"id": 2, "name": "reader"}]
    assert response.headers["Cache-Control"] == "private, no-store"
    assert client.put(path, headers=owner, json=dict(share, uuid="old-uuid")).status_code == 404
    for account in (1, 4, 99, True):
        assert client.put(path, headers=owner, json=dict(share, recipient_id=account)).status_code == 400

    books = calibre_db.session
    pending = db.Identifiers("receipt", ZLIBRARY_PENDING_IDENTIFIER, 7)
    books.add(pending)
    books.commit()
    assert client.get(roster, headers=owner).status_code == 404
    assert client.put(path, headers=owner, json=share).status_code == 404
    books.delete(pending)
    books.commit()

    for _ in range(2):
        assert client.put(path, headers=owner, json=share).json == {
            "version": 1, "uuid": "uuid-7", "recipient_id": 2,
        }
    assert owners[7] == [1, 3, 2]
    assert client.get(roster, headers=owner).json["recipients"] == []
    assert client.get("/kosync/library/7", headers=recipient).json["can_share"] is True
    assert state.query(ub.OwnerGrant).filter_by(book_id=7, user_id=2).one().granted_by_user_id == 1
    book = next(entry for entry in client.get("/kosync/library?catalog=1", headers=recipient).json["books"]
                if entry["id"] == 7)
    assert book["shared_by"] == "owner"


class TestIsoUtc:
    def test_naive_is_treated_as_utc(self):
        assert iso_utc(datetime(2024, 1, 2, 3, 4, 5)) == "2024-01-02T03:04:05Z"

    def test_aware_is_converted_to_utc(self):
        cet = timezone(timedelta(hours=1))
        assert iso_utc(datetime(2024, 1, 2, 4, 4, 5, tzinfo=cet)) == "2024-01-02T03:04:05Z"

    def test_string_input(self):
        assert iso_utc("2024-01-02 03:04:05") == "2024-01-02T03:04:05Z"

    def test_invalid_and_none(self):
        assert iso_utc(None) is None
        assert iso_utc("not a date") is None
        assert iso_utc(42) is None


class TestGroupChecksums:
    def test_latest_and_previous_newest_first(self):
        rows = [(1, "epub", "c3"), (1, "EPUB", "c2"), (1, "epub", "c1"), (2, "epub", "x1")]
        grouped = group_checksums(rows)
        assert grouped[(1, "EPUB")] == {"latest": "c3", "previous": ["c2", "c1"]}
        assert grouped[(2, "EPUB")] == {"latest": "x1", "previous": []}

    def test_duplicates_are_ignored_and_previous_is_capped(self):
        rows = [(1, "EPUB", "c9"), (1, "EPUB", "c9")] + [(1, "EPUB", f"c{i}") for i in range(8, 0, -1)]
        grouped = group_checksums(rows, max_previous=3)
        assert grouped[(1, "EPUB")] == {"latest": "c9", "previous": ["c8", "c7", "c6"]}


class TestSerializeBook:
    def test_only_requested_formats_with_checksums_and_url(self):
        ctx = _ctx(checksums={(7, "EPUB"): {"latest": "abc", "previous": ["old"]}})
        entry = serialize_book(_book(), ("EPUB",), ctx, _url)
        assert entry["formats"] == [{
            "format": "EPUB",
            "size": 1234,
            "url": "/opds/download/7/epub/",
            "checksum": "abc",
            "previous_checksums": ["old"],
        }]

    def test_shared_by_and_owned_since_from_grant(self):
        grant = SimpleNamespace(granted_by_user_id=4, created_at=datetime(2026, 3, 1, 12, 0, 0))
        ctx = _ctx(grants={7: grant}, user_names={4: "elena"})
        entry = serialize_book(_book(), ("EPUB",), ctx, _url)
        assert entry["shared_by"] == "elena"
        assert entry["owned_since"] == "2026-03-01T12:00:00Z"

    def test_without_grant_falls_back_to_library_timestamp(self):
        entry = serialize_book(_book(), ("EPUB",), _ctx(), _url)
        assert entry["shared_by"] is None
        assert entry["owned_since"] == "2024-01-02T03:04:05Z"

    def test_self_owned_grant_has_no_shared_by(self):
        grant = SimpleNamespace(granted_by_user_id=None, created_at=datetime(2026, 3, 1))
        entry = serialize_book(_book(), ("EPUB",), _ctx(grants={7: grant}), _url)
        assert entry["shared_by"] is None

    def test_metadata_shelves_and_read_status(self):
        ctx = _ctx(shelves={7: ["Zeta", "Da leggere"]}, read={7: 2})
        entry = serialize_book(_book(), ("EPUB",), ctx, _url)
        assert entry["authors"] == ["Eco, Umberto"]
        assert entry["series"] == "Gialli"
        assert entry["series_index"] == 2.0
        assert entry["shelves"] == ["Da leggere", "Zeta"]
        assert entry["read_status"] == "in_progress"
        assert entry["last_modified"] == "2025-06-07T08:09:10Z"

    def test_book_without_series_or_status(self):
        entry = serialize_book(_book(series=[]), ("EPUB",), _ctx(), _url)
        assert entry["series"] is None
        assert entry["series_index"] is None
        assert entry["read_status"] == "unread"

    def test_download_url_can_be_omitted(self):
        entry = serialize_book(_book(), ("EPUB",), _ctx(), lambda _b, _f: None)
        assert entry["formats"][0]["url"] is None


class TestDiffOwnerIds:
    def test_added_and_removed(self):
        added, removed = diff_owner_ids([3, 4], ["4", 5])
        assert added == {5}
        assert removed == {3}

    def test_no_change(self):
        assert diff_owner_ids([3], [3]) == (set(), set())

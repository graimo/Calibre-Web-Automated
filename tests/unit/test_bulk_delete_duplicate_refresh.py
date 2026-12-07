# -*- coding: utf-8 -*-
# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Bulk delete and merge (used by the Duplicate Manager) must refresh the duplicate
index once for the whole batch. Rebuilding the duplicate groups after every single
book blocked the web server for the whole operation (#1095).
"""

import inspect
import json
from types import SimpleNamespace

import pytest
from flask import Flask

import cps.editbooks as editbooks

pytestmark = pytest.mark.unit


@pytest.fixture
def calls(monkeypatch):
    recorded = SimpleNamespace(deletes=[], refreshes=[], remaining=set(), owner_aware=[])

    def fake_delete(book_id, book_format, json_response, location="", owner_aware=True, refresh_duplicates=True):
        recorded.deletes.append((int(book_id), refresh_duplicates))
        recorded.owner_aware.append(owner_aware)

    monkeypatch.setattr(editbooks, "delete_book_from_table", fake_delete)
    monkeypatch.setattr(editbooks, "_refresh_duplicates_after_deletion",
                        lambda ids: recorded.refreshes.append(list(ids)))
    monkeypatch.setattr(editbooks, "_queue_duplicate_scan_after_change", lambda ids=None: None)
    # Books in `remaining` still exist after the delete (e.g. a failed deletion)
    monkeypatch.setattr(editbooks.calibre_db, "get_book",
                        lambda book_id: object() if int(book_id) in recorded.remaining else None)
    return recorded


def _call_route(view, payload):
    app = Flask(__name__)
    with app.test_request_context(method="POST", data=json.dumps(payload), content_type="application/json"):
        return inspect.unwrap(view)()


def test_bulk_delete_refreshes_duplicates_once(calls):
    _call_route(editbooks.delete_selected_books, {"selections": [3, 4, 5, 6]})

    assert calls.deletes == [(3, False), (4, False), (5, False), (6, False)]
    assert calls.refreshes == [[3, 4, 5, 6]]


def test_bulk_delete_only_drops_books_that_were_deleted(calls):
    calls.remaining = {4}

    _call_route(editbooks.delete_selected_books, {"selections": ["3", "4"]})

    assert calls.refreshes == [[3]]


def test_single_delete_still_refreshes_by_default():
    signature = inspect.signature(editbooks.delete_book_from_table)
    assert signature.parameters["refresh_duplicates"].default is True
    assert signature.parameters["owner_aware"].default is True


def test_merge_preserves_owners_and_provenance_before_removing_source(calls, monkeypatch):
    from cps import owner_library, ub

    target = SimpleNamespace(id=3, title="Target", authors=[SimpleNamespace(name="Writer")], data=[])
    source = SimpleNamespace(id=4, data=[])
    books = {3: target, 4: source}
    events = []
    monkeypatch.setattr(editbooks.helper, "get_valid_filename", lambda name, **kw: name)
    monkeypatch.setattr(editbooks.calibre_db, "get_book_for_current_user", lambda book_id: books[book_id])
    monkeypatch.setattr(editbooks.calibre_db, "session", SimpleNamespace(commit=lambda: events.append("commit")))
    monkeypatch.setattr(owner_library, "get_owner_column", lambda: object())
    monkeypatch.setattr(owner_library, "get_book_owner_ids", lambda book, col: [1, 2])
    monkeypatch.setattr(owner_library, "copy_grants", lambda old, new: events.append(("grants", old, new)))
    monkeypatch.setattr(owner_library, "add_book_owners",
                        lambda book, owners, col, **kw: events.append(("owners", book.id, owners, kw)))

    _call_route(editbooks.merge_list_book, {"Merge_books": [3, 4]})

    assert events[:2] == [("grants", 4, 3),
                          ("owners", 3, [1, 2], {"commit": False, "source": ub.OwnerGrant.SOURCE_MERGE})]
    assert calls.deletes == [(4, False)] and calls.owner_aware == [False]
    assert calls.refreshes == [[4]]


def test_shared_delete_relinquishes_only_this_owner_without_deleting_or_reindexing(monkeypatch):
    from cps import owner_library

    book = SimpleNamespace(id=3)
    events = []
    monkeypatch.setattr(editbooks, "current_user",
                        SimpleNamespace(id=1, role_delete_books=lambda: True, role_admin=lambda: False))
    monkeypatch.setattr(editbooks.calibre_db, "get_book_for_current_user", lambda _: book)
    monkeypatch.setattr(owner_library, "is_isolation_active", lambda _: True)
    monkeypatch.setattr(owner_library, "get_book_owner_ids", lambda _: [1, 2])
    monkeypatch.setattr(owner_library, "remove_book_owner", lambda b, owner: events.append(("remove-owner", b.id, owner)))
    monkeypatch.setattr(owner_library, "cleanup_user_book_state",
                        lambda user, book_id: events.append(("clean-state", user, book_id)))
    monkeypatch.setattr(editbooks.helper, "delete_book", lambda *a, **kw: pytest.fail("Shared book must survive"))
    monkeypatch.setattr(editbooks, "_refresh_duplicates_after_deletion",
                        lambda _: pytest.fail("Shared book must remain indexed"))
    monkeypatch.setattr(editbooks, "render_delete_book_result", lambda *args: "relinquished")

    assert editbooks.delete_book_from_table(3, "", True, refresh_duplicates=False) == "relinquished"
    assert events == [("remove-owner", 3, 1), ("clean-state", 1, 3)]

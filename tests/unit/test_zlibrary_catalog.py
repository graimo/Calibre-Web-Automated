# SPDX-License-Identifier: GPL-3.0-or-later

import json
from types import SimpleNamespace

import pytest

from cps import library_feed, zlibrary_catalog


pytestmark = pytest.mark.unit


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("CWA_ZLIBRARY_URL", "https://catalog.example.test")
    monkeypatch.setenv("CWA_ZLIBRARY_USER_ID", "42")
    monkeypatch.setenv("CWA_ZLIBRARY_USER_KEY", "test-session-key")


class RemoteResponse:
    def __init__(self, status, payload):
        self.status_code = status
        self.body = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, size):
        for index in range(0, len(self.body), size):
            yield self.body[index:index + size]


def test_search_uses_configured_origin_and_only_returns_epub_metadata(provider, monkeypatch):
    def search(url, **kwargs):
        assert url == "https://catalog.example.test/eapi/book/search"
        assert kwargs["data"] == {"message": "un título", "page": 2, "limit": 20, "extensions[0]": "epub"}
        assert kwargs["cookies"] == {"remix_userid": "42", "remix_userkey": "test-session-key"}
        assert kwargs["allow_redirects"] is False
        return RemoteResponse(200, {
            "books": [
                {"title": "Un título", "author": "Ada", "extension": "epub", "language": "Italian",
                 "description": "<p>Anteprima</p><script>unused</script>", "download_url": "signed-link"},
                {"title": "A PDF", "extension": "pdf"},
            ],
            "pagination": {"total_items": 50},
        })

    monkeypatch.setattr(zlibrary_catalog.requests, "post", search)
    result = zlibrary_catalog.search(" un título ", 2)
    assert result["more"] is True
    assert result["books"] == [{
        "title": "Un título", "author": "Ada", "language": "Italian", "publisher": "", "year": "",
        "format": "EPUB", "size": "", "description": "Anteprima",
    }]


@pytest.mark.parametrize(("status", "expected"), [
    (302, "provider_unavailable"),
    (401, "provider_sign_in"),
    (429, "provider_limit"),
    (503, "provider_unavailable"),
])
def test_provider_errors_do_not_expose_remote_response(provider, monkeypatch, status, expected):
    monkeypatch.setattr(zlibrary_catalog.requests, "post",
                        lambda *args, **kwargs: RemoteResponse(status, {"token": "must not leak"}))
    with pytest.raises(zlibrary_catalog.CatalogError) as failure:
        zlibrary_catalog.search("test")
    assert failure.value.code == expected


def test_invalid_config_and_query_do_not_contact_provider(provider, monkeypatch):
    monkeypatch.setenv("CWA_ZLIBRARY_URL", "https://catalog.example.test/elsewhere")
    monkeypatch.setattr(zlibrary_catalog.requests, "post", lambda *args, **kwargs: pytest.fail("sent a request"))
    assert not zlibrary_catalog.enabled()
    with pytest.raises(zlibrary_catalog.CatalogError, match="not_configured"):
        zlibrary_catalog.search("test")
    with pytest.raises(zlibrary_catalog.CatalogError, match="invalid_query"):
        zlibrary_catalog.search(" ")


def test_catalog_preview_only_looks_up_visible_metadata(monkeypatch):
    from cps import calibre_db

    def filtered_book(book_id):
        if book_id != 42:
            return None
        return SimpleNamespace(
            uuid="book-42",
            comments=[SimpleNamespace(text="<p>Una sinossi</p><style>.hidden {color: red}</style>")],
            languages=[SimpleNamespace(lang_code="ita")],
            publishers=[SimpleNamespace(name="Editore")],
        )

    monkeypatch.setattr(calibre_db, "get_filtered_book", filtered_book)
    assert library_feed.catalog_details(42) == {
        "version": 1, "uuid": "book-42", "description": "Una sinossi",
        "languages": ["ita"], "publisher": "Editore",
    }
    assert library_feed.catalog_details(999) is None

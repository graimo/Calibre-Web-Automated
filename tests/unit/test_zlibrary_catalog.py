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
        "series": "", "pages": None, "isbn": "",
    }]


def test_cover_and_structured_synopsis_are_rendered_from_safe_fields(provider, monkeypatch):
    def post(*args, **kwargs):
        return RemoteResponse(200, {"books": [{
            "title": "One", "extension": "epub", "pages": "320", "identifier": "978-0140328721",
            "cover": "https://covers.example.test/collections/one.jpg?token=private#ignored",
            "series": "First Series",
            "description": "<p>One <i>complete</i> paragraph.</p><div>Two<br>Three</div><script>ignore</script>",
        }]})

    monkeypatch.setattr(zlibrary_catalog.requests, "post", post)
    device_book = zlibrary_catalog.search("test")["books"][0]
    assert "cover" not in device_book
    book = zlibrary_catalog.search("test", include_covers=True)["books"][0]
    assert book["cover"] == "https://covers.example.test/collections/one.jpg"
    assert (book["series"], book["pages"], book["isbn"]) == ("First Series", 320, "978-0140328721")
    assert book["description"] == "One complete paragraph.\n\nTwo\n\nThree"


@pytest.mark.parametrize("url", [
    "/img/cover-not-exists.png", "https://example.test/img/cover-not-exists.png",
    "https://example.test/collections//a.jpg", "https://example.test;*/cover.jpg",
    "https://user@example.test/cover.jpg", "https://127.0.0.1/cover.jpg",
    "http://example.test/cover.jpg", "https://example.test/cover.svg",
    "https://example.test/path/%2e%2e/cover.jpg",
])
def test_cover_path_rejects_placeholders_and_unsupported_sources(url):
    assert zlibrary_catalog._cover_url(url) is None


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


@pytest.mark.parametrize("origin", [
    "https://catalog.example.test/elsewhere", "https://catalog.example.test?",
    "https://catalog.example.test#", "https://someone@catalog.example.test", "http://catalog.example.test",
])
def test_invalid_config_and_query_do_not_contact_provider(provider, monkeypatch, origin):
    monkeypatch.setenv("CWA_ZLIBRARY_URL", origin)
    monkeypatch.setattr(zlibrary_catalog.requests, "post", lambda *args, **kwargs: pytest.fail("sent a request"))
    assert not zlibrary_catalog.enabled()
    with pytest.raises(zlibrary_catalog.CatalogError, match="not_configured"):
        zlibrary_catalog.search("test")
    with pytest.raises(zlibrary_catalog.CatalogError, match="invalid_query"):
        zlibrary_catalog.search(" ")


@pytest.mark.parametrize(("primary_status", "called_paths"), [
    (200, ["/rpc.php"]),
    (404, ["/rpc.php", "/eapi/user/login"]),
])
def test_sign_in_uses_same_origin_and_reads_session(monkeypatch, primary_status, called_paths):
    origin = "https://catalog.example.test"
    calls = []

    def post(url, **kwargs):
        assert url == origin + called_paths[len(calls)]
        assert kwargs["allow_redirects"] is False
        assert kwargs["cookies"] is None
        assert kwargs["data"]["email"] == "reader@example.test"
        assert kwargs["data"]["password"] == "password with spaces "
        calls.append(url)
        if url.endswith("/rpc.php"):
            assert kwargs["data"]["action"] == "login"
            assert kwargs["data"]["redirectUrl"] == origin + "/"
            return RemoteResponse(primary_status, {"response": {"user_id": 123, "user_key": "web-key"}})
        return RemoteResponse(200, {"success": 1, "user": {"id": 123, "remix_userkey": "web-key"}})

    monkeypatch.setattr(zlibrary_catalog.requests, "post", post)
    assert zlibrary_catalog._sign_in(origin, "reader@example.test", "password with spaces ") == ("123", "web-key")
    assert len(calls) == len(called_paths)


@pytest.mark.parametrize(("status", "expected"), [
    (200, "provider_sign_in"), (302, "provider_unavailable"), (403, "provider_sign_in"), (429, "provider_limit"),
])
def test_sign_in_does_not_retry_login_errors(monkeypatch, status, expected):
    def post(url, **kwargs):
        assert url == "https://catalog.example.test/rpc.php"
        return RemoteResponse(status, {"response": {"validationError": True, "message": "Internal data"}})

    monkeypatch.setattr(zlibrary_catalog.requests, "post", post)
    with pytest.raises(zlibrary_catalog.CatalogError, match=expected):
        zlibrary_catalog._sign_in("https://catalog.example.test", "reader@example.test", "wrong")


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

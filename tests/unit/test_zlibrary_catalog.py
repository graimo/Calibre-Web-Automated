# SPDX-License-Identifier: GPL-3.0-or-later

from contextlib import nullcontext
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace
from zipfile import ZipFile

from flask import Flask
import pytest
from werkzeug.datastructures import MultiDict

from cps import library_control, library_feed, zlibrary_catalog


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
        assert kwargs["headers"]["source"] == "Calibre-Web-Automated"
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


def test_search_passes_combined_filters_and_only_offers_enabled_imports(provider, monkeypatch):
    app = Flask(__name__)
    app.secret_key = "filter-test"

    def post(url, **kwargs):
        assert kwargs["data"] == {"message": "Books", "page": 2, "limit": 20,
                                 "languages[0]": "italian", "languages[1]": "french",
                                 "extensions[0]": "pdf", "extensions[1]": "epub"}
        return RemoteResponse(200, {"books": [
            {"title": "PDF", "id": 1, "hash": "abc123", "extension": "PDF"},
            {"title": "EPUB", "id": 2, "hash": "def456", "extension": "EPUB"},
            {"title": "MOBI", "id": 3, "hash": "abc456", "extension": "MOBI"},
        ], "pagination": {"total_items": 60}})

    monkeypatch.setattr(zlibrary_catalog.requests, "post", post)
    monkeypatch.setattr(zlibrary_catalog, "_convertible_uploads", lambda: set())
    with app.app_context():
        result = zlibrary_catalog.search("Books", 2, import_user=7, languages=("italian", "french"),
                                         formats=("pdf", "epub"))
    assert result["filters"] == {"languages": ("italian", "french"), "formats": ("pdf", "epub")}
    assert result["more"]
    assert [book["format"] for book in result["books"]] == ["PDF", "EPUB"]
    assert "import_token" not in result["books"][0] and result["books"][1]["import_token"]


def test_blank_format_searches_all_and_omitted_filter_keeps_epub_default(provider, monkeypatch):
    assert zlibrary_catalog.requested_filters(MultiDict()) == ((), ("epub",))
    filters = MultiDict([("format", ""), ("language", "Italian"), ("language", "italian"),
                         ("language", "german&order=unsafe")])
    languages, formats = zlibrary_catalog.requested_filters(filters)
    assert (languages, formats) == (("italian",), ())

    def post(url, **kwargs):
        assert set(kwargs["data"]) == {"message", "page", "limit", "languages[0]"}
        return RemoteResponse(200, {"books": [{"title": "PDF", "extension": "pdf"}]})

    monkeypatch.setattr(zlibrary_catalog.requests, "post", post)
    assert zlibrary_catalog.search("Books", languages=languages, formats=formats)["books"][0]["format"] == "PDF"


def test_filter_options_include_provider_languages_and_fallback(provider, monkeypatch):
    def get(url, **kwargs):
        assert url.endswith("/eapi/info/languages")
        return RemoteResponse(200, {"languages": {"kurdish": "Kurdî", "../invalid": "Hidden"}})

    zlibrary_catalog._provider_languages.cache_clear()
    monkeypatch.setattr(zlibrary_catalog.requests, "get", get)
    try:
        options = zlibrary_catalog.filter_options()
        assert dict(options["languages"])["kurdish"] == "Kurdî"
        assert "italian" in dict(options["languages"]) and "../invalid" not in dict(options["languages"])
        assert "epub" in options["formats"] and "pdf" in options["formats"]
    finally:
        zlibrary_catalog._provider_languages.cache_clear()


@pytest.mark.parametrize("book_hash", ["aB12c3", "Zr_8-X", "ABCD0123"])
def test_import_result_is_user_bound_and_only_queues_a_complete_epub(provider, monkeypatch, tmp_path, book_hash):
    app = Flask(__name__)
    app.secret_key = "test-key"
    reader = SimpleNamespace(id=7, name="reader")
    monkeypatch.setattr(library_control, "ensure_user_ingest_dir", lambda user: tmp_path)
    monkeypatch.setattr(zlibrary_catalog, "config", SimpleNamespace(config_upload_formats="epub,pdf"))
    monkeypatch.setattr(zlibrary_catalog, "_import_slot", lambda identifier: nullcontext(True))
    monkeypatch.setattr(zlibrary_catalog.requests, "post", lambda *a, **kw: RemoteResponse(200, {"books": [
        {"title": "A book", "extension": "epub", "id": 42, "hash": book_hash, "download_url": "private"},
        {"title": "Invalid id", "extension": "epub", "id": "../42", "hash": book_hash},
        {"title": "Invalid hash", "extension": "epub", "id": 43, "hash": "../file"},
        {"title": "Escaped hash", "extension": "epub", "id": 44, "hash": "a%2fb"},
        {"title": "Long hash", "extension": "epub", "id": 45, "hash": "a" * 65},
    ]}))
    found = None
    unfinished = False
    monkeypatch.setattr(zlibrary_catalog, "_visible_import", lambda identifier: found)
    monkeypatch.setattr(zlibrary_catalog, "_unfinished_import", lambda identifier: unfinished)
    fetched = []

    def get_link(url, **kwargs):
        assert url == f"https://catalog.example.test/eapi/book/42/{book_hash}/file"
        assert kwargs["cookies"] == {"remix_userid": "42", "remix_userkey": "test-session-key"}
        assert kwargs["headers"]["source"] == "Calibre-Web-Automated"
        fetched.append(url)
        return RemoteResponse(200, {"success": 1, "file": {"downloadLink": "/the-book", "allowDownload": True}})

    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("META-INF/container.xml", "<container/>")

    def download(configuration, link, output):
        assert link == "/the-book"
        assert not list(tmp_path.glob("*.epub"))
        output.write(stream.getvalue())

    monkeypatch.setattr(zlibrary_catalog.requests, "get", get_link)
    monkeypatch.setattr(zlibrary_catalog, "_stream_book", download)
    with app.app_context():
        entries = zlibrary_catalog.search("book", import_user=reader.id)["books"]
        token = entries[0]["import_token"]
        assert all("import_token" not in entry for entry in entries[1:])
        assert "download_url" not in entries[0]
        invalid = zlibrary_catalog._serializer().dumps([reader.id, "https://catalog.example.test", "42", "../file"])
        with pytest.raises(zlibrary_catalog.CatalogError, match="invalid_result"):
            zlibrary_catalog.import_epub(reader, invalid, start=True)
        with pytest.raises(zlibrary_catalog.CatalogError, match="invalid_result"):
            zlibrary_catalog.import_epub(SimpleNamespace(id=8), token, start=True)
        assert not fetched
        assert zlibrary_catalog.import_epub(reader, token, start=False)["state"] == "missing"
        assert zlibrary_catalog.import_epub(reader, token, start=True)["state"] == "queued"
        legacy = zlibrary_catalog._serializer().dumps([reader.id, "https://catalog.example.test", "42", book_hash])
        assert zlibrary_catalog.import_epub(reader, legacy, start=True)["state"] == "queued"
        queued_book, = tmp_path.iterdir()
        assert zlibrary_catalog.IMPORT_FILENAME.fullmatch(queued_book.name)
        assert queued_book.read_bytes() == stream.getvalue()
        unfinished = True
        assert zlibrary_catalog.import_epub(reader, token, start=False)["state"] == "queued"
        queued_book.unlink()
        with pytest.raises(zlibrary_catalog.CatalogError, match="ingest_incomplete"):
            zlibrary_catalog.import_epub(reader, token, start=True)
        unfinished = False
        found = SimpleNamespace(id=10, uuid="book-uuid")
        assert zlibrary_catalog.import_epub(reader, token, start=False) == {
            "version": 1, "state": "ready", "processed": True, "id": 10, "uuid": "book-uuid",
        }
        assert len(fetched) == 1
        found = None
        monkeypatch.setattr(zlibrary_catalog, "_stream_book", lambda config, link, out: out.write(b"<html/>"))
        with pytest.raises(zlibrary_catalog.CatalogError, match="provider_invalid_epub"):
            zlibrary_catalog.import_epub(reader, token, start=True)
        assert list(tmp_path.iterdir()) == []


def test_convertible_import_uses_source_format_and_waits_for_published_epub(provider, monkeypatch, tmp_path):
    app = Flask(__name__)
    app.secret_key = "import-test"
    reader = SimpleNamespace(id=7)
    settings_db = tmp_path / "cwa.db"
    monkeypatch.setenv("CWA_DB_PATH", str(settings_db))
    folder = tmp_path / "ingest"
    folder.mkdir()
    monkeypatch.setattr(library_control, "ensure_user_ingest_dir", lambda _: folder)
    monkeypatch.setattr(zlibrary_catalog, "_import_slot", lambda _: nullcontext(True))
    monkeypatch.setattr(zlibrary_catalog, "config", SimpleNamespace(config_upload_formats="epub,pdf,azw3,rtf"))
    with sqlite3.connect(settings_db) as db:
        db.execute("CREATE TABLE cwa_settings(auto_convert, auto_convert_target_format, auto_convert_ignored_formats, auto_ingest_ignored_formats)")
        db.execute("INSERT INTO cwa_settings VALUES(1, 'epub', 'azw3', 'rtf')")
    assert zlibrary_catalog._convertible_uploads() == {"pdf"}
    found = None
    monkeypatch.setattr(zlibrary_catalog, "_visible_import", lambda _: found)
    monkeypatch.setattr(zlibrary_catalog, "_unfinished_import", lambda _: False)
    monkeypatch.setattr(zlibrary_catalog, "_post_search", lambda *args: {"books": [
        dict(id=42, hash="abc123", extension="pdf", title="Test"),
        dict(id=43, hash="def123", extension="azw3", title="Test")]})
    monkeypatch.setattr(zlibrary_catalog.requests, "get", lambda *a, **kw: RemoteResponse(200, {
        "success": 1, "file": {"extension": "pdf", "downloadLink": "/edition"}}))
    contents = b"%PDF-1.7\nfixture"
    monkeypatch.setattr(zlibrary_catalog, "_stream_book", lambda _c, _l, output: output.write(contents))
    with app.app_context():
        pdf, ignored = zlibrary_catalog.search("Test", import_user=reader.id, formats=())["books"]
        assert "import_token" not in ignored
        token = pdf["import_token"]
        assert zlibrary_catalog.import_epub(reader, token, start=True)["state"] == "queued"
        source, = folder.iterdir()
        assert source.suffix == ".pdf" and source.read_bytes() == contents
        assert zlibrary_catalog.IMPORT_FILENAME.fullmatch(source.name)
        assert zlibrary_catalog.import_epub(reader, token, start=False)["state"] == "queued"
        source.unlink()
        source.with_suffix(".pdf.cwa.failed.json").write_text('{"error":"conversion_failed"}')
        with pytest.raises(zlibrary_catalog.CatalogError, match="conversion_failed"):
            zlibrary_catalog.import_epub(reader, token, start=False)
        contents = b"<html>provider sign-in page</html>"
        with pytest.raises(zlibrary_catalog.CatalogError, match="provider_invalid_source"):
            zlibrary_catalog.import_epub(reader, token, start=True)
        assert not source.exists()
        with sqlite3.connect(settings_db) as db:
            db.execute("UPDATE cwa_settings SET auto_convert=0")
        with pytest.raises(zlibrary_catalog.CatalogError, match="conversion_disabled"):
            zlibrary_catalog.import_epub(reader, token, start=True)
        found = SimpleNamespace(id=21, uuid="processed")
        assert zlibrary_catalog.import_epub(reader, token, start=False)["uuid"] == "processed"


def test_epub_redirect_drops_provider_credentials(monkeypatch):
    calls = []

    class FileResponse(RemoteResponse):
        def __init__(self, status, redirect=None):
            super().__init__(status, {})
            self.is_redirect = redirect is not None
            self.headers = {"Location": redirect}

    class ProviderSession:
        cookies = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            calls.append((url, kwargs["cookies"]))
            return FileResponse(302, "https://files.example.test/book") if len(calls) == 1 else FileResponse(200)

    monkeypatch.setattr(zlibrary_catalog.cw_advocate, "Session", ProviderSession)
    zlibrary_catalog._stream_book(("https://catalog.example.test", "42", "key"), "/redirect", BytesIO())
    assert calls == [
        ("https://catalog.example.test/redirect", {"remix_userid": "42", "remix_userkey": "key"}),
        ("https://files.example.test/book", None),
    ]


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
    from cps import calibre_db, owner_library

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
    monkeypatch.setattr(owner_library, "can_manage_sharing", lambda _book, _user: False)
    user = SimpleNamespace(id=1)
    assert library_feed.catalog_details(42, user) == {
        "version": 1, "uuid": "book-42", "description": "Una sinossi",
        "languages": ["ita"], "publisher": "Editore", "can_share": False,
    }
    assert library_feed.catalog_details(999, user) is None


def test_search_retries_one_transient_response_and_reads_alternate_exact_results(provider, monkeypatch):
    book = dict(id=11, title='An edition', extension='epub')
    replies = iter([RemoteResponse(503, {}), RemoteResponse(200, {'books': {}, 'exactMatch': {'books': book}}),
                    RemoteResponse(200, {'books': {}})])
    monkeypatch.setattr(zlibrary_catalog.requests, 'post', lambda *a, **kw: next(replies))
    assert [b['title'] for b in zlibrary_catalog.search('Title')['books']] == ['An edition']
    assert zlibrary_catalog.search('Missing')['books'] == []
    assert list(replies) == []

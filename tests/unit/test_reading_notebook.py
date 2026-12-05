# SPDX-License-Identifier: GPL-3.0-or-later

import base64
from array import array
from datetime import date, datetime, timezone
from importlib import import_module
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from flask import Flask, g, render_template, request
from flask_babel import Babel
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
from sqlalchemy.orm import Session
from werkzeug.security import generate_password_hash

from cps import constants, csrf, notebook_semantic, reading_activity, reading_notebook, ub, zlibrary_catalog
from cps.config_sql import ConfigSQL
from cps.cw_login import LoginManager


pytestmark = pytest.mark.unit
DOCUMENT = "a" * 32
protocol = import_module("cps.progress_syncing.protocols.kosync")


@pytest.fixture
def app_data(tmp_path, monkeypatch):
    engine = ub._create_app_db_engine(tmp_path / "app.db")
    ub.Base.metadata.create_all(engine)
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test-notebook")
    Babel(app)
    csrf.init_app(app)
    app.register_blueprint(reading_notebook.notebook)
    app.register_blueprint(protocol.kosync)
    app.register_blueprint(zlibrary_catalog.catalog_web)
    app.jinja_loader = ChoiceLoader([
        DictLoader({"layout.html": "{% block body %}{% endblock %}{% block js %}{% endblock %}"}),
        FileSystemLoader(Path(reading_notebook.__file__).parent / "templates"),
    ])
    app.jinja_env.globals["_"] = lambda value, **variables: value % variables if variables else value
    app.jinja_env.globals["ngettext"] = lambda one, many, num: (one if num == 1 else many) % {"num": num}

    manager = LoginManager()
    manager.init_app(app)

    @manager.request_loader
    def login(req):
        return db.get(ub.User, req.headers.get("X-Test-User", type=int))

    @app.before_request
    def load_user():
        if request.headers.get("X-Test-User"):
            g._login_user = login(request)

    with Session(engine) as db:
        hashed_password = generate_password_hash("test", method="pbkdf2:sha256:1000")
        db.add_all([ub.User(id=user, name=f"reader-{user}", email=f"{user}@example.test", password=hashed_password)
                    for user in (1, 2)])
        db.commit()
        monkeypatch.setattr(ub, "session", db, raising=False)
        monkeypatch.setattr(protocol, "_require_kosync_enabled", lambda: None)
        monkeypatch.setattr(protocol, "config", SimpleNamespace(
            config_allow_reverse_proxy_header_login=False, config_login_type=0,
        ))
        monkeypatch.setattr(reading_notebook, "render_title_template", lambda template, **data: render_template(template, **data))
        monkeypatch.setattr(reading_notebook, "_", lambda value: value)
        monkeypatch.setattr(zlibrary_catalog, "render_title_template", lambda template, **data: render_template(template, **data))
        monkeypatch.setattr(zlibrary_catalog, "_", lambda value: value)
        yield app.test_client(), db
    engine.dispose()


def device(user, password="test"):
    token = base64.b64encode(f"reader-{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def annotation(key="b" * 32, **overrides):
    return {
        "key": key, "text": "Perché questo passaggio?", "note": "La mia nota",
        "chapter": "Capitolo 1", "page": "/body/p[1].0", "pos1": "/body/p[1].12",
        "drawer": "lighten", "datetime": "2026-12-04 15:00:00", **overrides,
    }


def put(client, entries, user=1):
    return client.put("/kosync/notebook", headers=device(user), json={
        "version": 1, "document": DOCUMENT, "title": "Libro di prova", "authors": "Autore",
        "entries": entries,
    })


def test_notebook_browses_private_chapters_and_searches_by_concept(app_data, monkeypatch):
    client, db = app_data
    first = annotation(text="Luce del giorno sul balcone", note="", chapter="Mattina")
    second = annotation("c" * 32, text="Un paese in lontananza", note="", chapter="Viaggio")
    other = annotation(text="Nota privata di un altro lettore", chapter="Privato")
    assert put(client, [first, second]).status_code == 200
    assert put(client, [other], user=2).status_code == 200
    own = {"X-Test-User": "1"}
    path = "/reading-notebook"
    filtered = client.get(path, headers=own, query_string={"document": DOCUMENT, "chapter": "Mattina"}).text
    assert first["text"] in filtered
    assert second["text"] not in filtered and other["chapter"] not in filtered
    assert 'id="notebook-mode"' not in filtered

    monkeypatch.setenv("CWA_NOTEBOOK_OLLAMA_URL", "http://ollama.example.test")
    monkeypatch.setattr(notebook_semantic, "_job", None)
    monkeypatch.setattr(ub, "init_db_thread", lambda: Session(ub._create_app_db_engine(db.bind.url.database)))
    seen = []
    phrase = "svegliarsi all’alba"

    def embed(provider, inputs, timeout):
        assert provider == ("http://ollama.example.test/api/embed", "bge-m3")
        seen.extend(inputs)
        return [array("f", [1, 0] if value in {first["text"], phrase} else [0, 1]) for value in inputs]

    monkeypatch.setattr(notebook_semantic, "_embed", embed)
    filters = {"mode": "concept", "q": phrase, "document": DOCUMENT, "chapter": "Mattina"}
    assert "CWA is indexing your highlights" in client.get(path, headers=own, query_string=filters).text
    notebook_semantic._job[2].result(timeout=5)
    assert db.query(ub.ReadingNotebookEmbedding).count() == 2
    results = client.get(path, headers=own, query_string=filters).text
    assert first["text"] in results and second["text"] not in results
    assert phrase in seen and other["text"] not in seen

    edited = dict(first, text="Nuovo testo", datetime_updated="2026-12-05 09:00:00")
    assert put(client, [edited]).status_code == 200
    assert "CWA is indexing your highlights" in client.get(path, headers=own, query_string=filters).text
    notebook_semantic._job[2].result(timeout=5)
    results = client.get(path, headers=own, query_string=filters).text
    assert "No annotations match" in results and edited["text"] in seen


def test_reading_activity_deduplicates_imports_and_keeps_accounts_private(app_data):
    client, db = app_data
    path = "/kosync/reading-activity"
    start = int(datetime(2026, 12, 3, 20, tzinfo=timezone.utc).timestamp())
    first = [DOCUMENT, 12, start, 40, "2026-12-03"]
    second = [DOCUMENT, 12, start + 180, 60, "2026-12-03"]
    next_day = [DOCUMENT, 12, start + 24 * 60 * 60, 30, "2026-12-04"]
    payload = {"version": 1, "books": {DOCUMENT: ["Il libro di prova", "Autrice"]}, "pages": [first, second, next_day]}
    assert client.put(path, json=payload).status_code == 401
    assert client.put(path, headers=device(1, "wrong"), json=payload).status_code == 401
    for _attempt in range(2):
        response = client.put(path, headers=device(1), json=payload)
        assert response.json == {"accepted": 3, "version": 1}
        assert response.headers["Cache-Control"] == "private, no-store"
    assert db.query(ub.ReadingActivityPage).count() == 3
    revised = dict(payload, pages=[[DOCUMENT, 12, start, 50, "2026-12-03"]])
    assert client.put(path, headers=device(1), json=revised).status_code == 200
    assert client.put(path, headers=device(1), json=dict(payload, pages=[first])).status_code == 200

    ours = reading_activity.activity(1, "all", 1, 1, today=date(2026, 12, 4))
    assert (ours["seconds"], ours["pages"], ours["sessions"], ours["streak"]) == (140, 2, 2, 2)
    assert [(row.day, row.pages) for row in ours["days"]] == [("2026-12-04", 1), ("2026-12-03", 1)]
    assert ours["books"][0].title == "Il libro di prova"
    assert reading_activity.activity(2, "all", 1, 1)["seconds"] == 0
    page = client.get("/reading-activity?period=all", headers={"X-Test-User": "1"})
    assert page.status_code == 200 and "Il libro di prova" in page.get_data(as_text=True)
    assert "Il libro di prova" not in client.get("/reading-activity?period=all", headers={
        "X-Test-User": "2",
    }).get_data(as_text=True)
    assert client.put(path, headers=device(2), json=payload).status_code == 200
    assert db.query(ub.ReadingActivityPage).count() == 6


def test_invalid_reading_activity_batch_does_not_import_any_rows(app_data):
    client, db = app_data
    start = int(datetime(2026, 12, 4, 20, tzinfo=timezone.utc).timestamp())
    payload = {
        "version": 1,
        "books": {DOCUMENT: ["Book", "Author"]},
        "pages": [[DOCUMENT, 1, start, 30, "2026-12-04"], [DOCUMENT, True, start, 900, "2026-12-04"]],
    }
    assert client.put("/kosync/reading-activity", headers=device(1), json=payload).status_code == 400
    assert db.query(ub.ReadingActivityBook).count() == db.query(ub.ReadingActivityPage).count() == 0


def test_annotations_are_private_and_upserts_keep_favorites(app_data):
    client, db = app_data
    assert client.get(f"/kosync/notebook?document={DOCUMENT}").status_code == 401
    assert client.get(f"/kosync/notebook?document={DOCUMENT}", headers=device(1, "wrong")).status_code == 401
    assert put(client, [annotation()]).json["accepted"] == 1
    stored = db.query(ub.ReadingNotebookEntry).one()
    stored.favorite = True
    db.commit()

    assert put(client, [annotation(note="Nota aggiornata", datetime_updated="2026-12-04 15:01:00")]).status_code == 200
    assert put(client, [annotation()]).status_code == 200
    assert db.query(ub.ReadingNotebookEntry).one().favorite

    owner = client.get(f"/kosync/notebook?document={DOCUMENT}", headers=device(1))
    assert owner.json["entries"][0]["note"] == "Nota aggiornata"
    assert owner.headers["Cache-Control"] == "private, no-store"
    other = client.get(f"/kosync/notebook?document={DOCUMENT}", headers=device(2))
    assert other.json["entries"] == []
    assert put(client, [annotation(note="Nota di un secondo lettore")], user=2).status_code == 200
    assert db.query(ub.ReadingNotebookEntry).count() == 2


def test_invalid_batch_is_atomic_and_device_pagination_is_stable(app_data, monkeypatch):
    client, db = app_data
    another = annotation(key="c" * 32)
    assert put(client, [annotation(), dict(another, page={"pos": 1})]).status_code == 400
    assert db.query(ub.ReadingNotebookEntry).count() == 0
    assert put(client, [annotation(), another]).status_code == 200
    monkeypatch.setattr(reading_notebook, "DEVICE_PAGE_SIZE", 1)
    first = client.get(f"/kosync/notebook?document={DOCUMENT}", headers=device(1)).json
    second = client.get(f"/kosync/notebook?document={DOCUMENT}&after={first['next']}", headers=device(1)).json
    assert [first["entries"][0]["key"], second["entries"][0]["key"]] == ["b" * 32, "c" * 32]
    assert second["next"] is None


def test_web_search_export_and_favorite_use_the_current_owner(app_data):
    client, db = app_data
    assert put(client, [annotation(note="<img src=example>")]).status_code == 200
    entry_id = db.query(ub.ReadingNotebookEntry).one().id
    mine, other = {"X-Test-User": "1"}, {"X-Test-User": "2"}
    page = client.get("/reading-notebook?q=PERCHÉ", headers=mine)
    assert page.status_code == 200
    assert "&lt;img" in page.get_data(as_text=True)
    assert "passaggio" not in client.get("/reading-notebook", headers=other).get_data(as_text=True)
    assert "passaggio" not in client.get("/reading-notebook?q=%25", headers=mine).get_data(as_text=True)

    action = f"/reading-notebook/{entry_id}/favorite"
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True))[1]
    assert client.post(action, headers=mine, data={"favorite": "1"}).status_code == 400
    assert client.post(action, headers=other, data={"favorite": "1", "csrf_token": token}).status_code == 404
    assert client.post(action, headers=mine, data={"favorite": "1", "csrf_token": token}).status_code == 303
    markdown = client.get("/reading-notebook/export.md?favorites=1", headers=mine)
    assert r"\<img src\=example\>" in markdown.get_data(as_text=True)
    assert client.get("/reading-notebook/export.md", headers=other).get_data(as_text=True) == "# Reading Notebook\n"


def test_catalog_routes_require_sign_in_and_use_the_same_search(app_data, monkeypatch):
    client, db = app_data
    db.get(ub.User, 1).role = constants.ROLE_UPLOAD
    db.commit()
    web = import_module("cps.web")
    monkeypatch.setattr(web, "config", SimpleNamespace(config_trustedhosts="", config_use_google_drive=False))
    client.application.after_request(web.add_security_headers)
    seen = []

    def search(query, page, *, include_covers=False, import_user=None, languages=(), formats=()):
        seen.append((query, page, include_covers, import_user, languages, formats))
        book = {"title": "Found & read", "author": "Ada", "pages": 1, "format": "EPUB",
                "description": "First paragraph.\n\nSecond paragraph with <unsafe> markup."}
        if include_covers:
            book["cover"] = "https://covers.example.test/one.jpg"
        if import_user:
            book["import_token"] = "signed-result"
        return {"version": 1, "books": [book], "more": True}

    monkeypatch.setattr(zlibrary_catalog, "search", search)
    monkeypatch.setattr(zlibrary_catalog, "filter_options", lambda *_: {
        "languages": [("italian", "Italian")], "formats": ["epub", "pdf"],
    })
    assert client.get("/kosync/catalog/zlibrary?q=read").status_code == 401
    assert client.get("/kosync/catalog/zlibrary/filters").status_code == 401
    options = client.get("/kosync/catalog/zlibrary/filters", headers=device(1))
    assert options.json == {"version": 1, "languages": [["italian", "Italian"]], "formats": ["epub", "pdf"]}
    assert options.headers["Cache-Control"] == "private, no-store"
    assert not seen
    device_response = client.get("/kosync/catalog/zlibrary?q=read&page=2", headers=device(1))
    assert device_response.status_code == 200
    assert device_response.json["books"][0]["title"] == "Found & read"
    assert "cover" not in device_response.json["books"][0]
    assert device_response.json["import_enabled"] is True
    illustrated = client.get("/kosync/catalog/zlibrary?q=read&page=2&covers=1&language=italian&format=epub&format=pdf",
                             headers=device(1))
    assert illustrated.json["books"][0]["cover"] == "https://covers.example.test/one.jpg"
    web_response = client.get("/zlibrary?q=read&page=2&language=italian&format=epub&format=pdf",
                              headers={"X-Test-User": "1"})
    assert web_response.status_code == 200
    assert "Found &amp; read" in web_response.get_data(as_text=True)
    assert b"https://covers.example.test/one.jpg" in web_response.data
    assert b"1 page" in web_response.data and b"Read synopsis" in web_response.data
    assert b"Download into CWA" in web_response.data and b'value="signed-result"' in web_response.data
    assert b"<p dir=\"auto\">Second paragraph with &lt;unsafe&gt; markup.</p>" in web_response.data
    assert web_response.headers["Cache-Control"] == "private, no-store"
    assert "img-src 'self' https://covers.example.test data:" in web_response.headers["Content-Security-Policy"]
    assert "covers.example.test" not in device_response.headers["Content-Security-Policy"]
    assert seen == [("read", 2, False, 1, (), ("epub",)),
                    ("read", 2, True, 1, ("italian",), ("epub", "pdf")),
                    ("read", 2, True, 1, ("italian",), ("epub", "pdf"))]


def test_browser_zlibrary_import_checks_csrf_and_reports_the_book_when_ready(app_data, monkeypatch):
    client, db = app_data
    client.application.add_url_rule("/book/<int:book_id>", "web.show_book", lambda book_id: str(book_id))
    db.get(ub.User, 1).role = constants.ROLE_UPLOAD
    db.commit()
    headers = {"X-Test-User": "1", "Accept": "application/json"}
    endpoint = "/zlibrary/import"
    calls = []

    def import_epub(user, token, *, start):
        calls.append((user.id, token, start))
        return {"version": 1, "state": "queued"} if start else {"version": 1, "state": "ready", "id": 42}

    monkeypatch.setattr(zlibrary_catalog, "import_epub", import_epub)
    page = client.get("/zlibrary", headers=headers)
    assert page.status_code == 200
    assert client.post(endpoint, headers=headers, data={"token": "edition", "start": "1"}).status_code == 400
    assert not calls
    with client.session_transaction() as session:
        session["csrf_token"] = "browser-session-token"
    serializer = zlibrary_catalog.URLSafeTimedSerializer(client.application.secret_key, salt="wtf-csrf-token")
    body = {"token": "edition", "start": "1", "csrf_token": serializer.dumps("browser-session-token")}
    assert client.post(endpoint, headers={**headers, "X-Test-User": "2"}, data=body).status_code == 403
    queued = client.post(endpoint, headers=headers, data=body)
    assert queued.json["state"] == "queued"
    assert queued.headers["Cache-Control"] == "private, no-store"
    ready = client.post(endpoint, headers=headers, data={**body, "start": "0"})
    assert ready.json["book_url"] == "/book/42"
    assert calls == [(1, "edition", True), (1, "edition", False)]


def test_zlibrary_import_requires_upload_permission(app_data, monkeypatch):
    client, db = app_data
    db.get(ub.User, 1).role = constants.ROLE_UPLOAD | constants.ROLE_DOWNLOAD
    db.commit()
    path = "/kosync/catalog/zlibrary/import"
    body = {"token": "signed-result", "start": True}
    results = []

    def import_epub(user, token, *, start):
        assert g.flask_httpauth_user is user
        results.append((user.id, token, start))
        return {"version": 1, "state": "queued"}

    monkeypatch.setattr(zlibrary_catalog, "import_epub", import_epub)
    assert client.put(path, json=body).status_code == 401
    assert client.put(path, headers=device(2), json=body).status_code == 403
    assert client.put(path, headers=device(1), json={**body, "start": "yes"}).status_code == 400
    response = client.put(path, headers=device(1), json=body)
    assert response.json == {"version": 1, "state": "queued", "can_download": True}
    assert response.headers["Cache-Control"] == "private, no-store"
    assert results == [(1, "signed-result", True)]


def test_zlibrary_settings_admin_csrf_and_encrypted_session(app_data, monkeypatch):
    client, db = app_data
    db.get(ub.User, 1).role = constants.ROLE_ADMIN
    db.commit()
    settings_config = ConfigSQL()
    settings_config._fernet = Fernet(Fernet.generate_key())
    monkeypatch.setattr(zlibrary_catalog, "config", settings_config)
    monkeypatch.setenv("CWA_ZLIBRARY_URL", "https://environment.example.test")
    monkeypatch.setenv("CWA_ZLIBRARY_USER_ID", "99")
    monkeypatch.setenv("CWA_ZLIBRARY_USER_KEY", "environment-key")

    origin = "https://web.example.test"
    path = "https://cwa.example.test/zlibrary/settings"
    admin = {"X-Test-User": "1", "Referer": path}
    reader = {"X-Test-User": "2", "Referer": path}
    login = {"action": "connect", "origin": origin, "email": "external@example.test", "password": "external-password"}
    sign_ins = []

    def sign_in(address, email, password):
        sign_ins.append(address)
        assert (address, email) == (origin, login["email"])
        if password != login["password"]:
            raise zlibrary_catalog.CatalogError("provider_sign_in", 502)
        return "123", "saved-session-key"

    monkeypatch.setattr(zlibrary_catalog, "_sign_in", sign_in)
    page = client.get(path, headers=admin)
    assert page.headers["Cache-Control"] == "private, no-store"
    assert page.headers["Referrer-Policy"] == "same-origin"
    assert b"https://environment.example.test" in page.data
    token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)[1].decode()
    assert client.get(path, headers=reader).status_code == 403
    assert client.post(path, headers=reader, data={**login, "csrf_token": token}).status_code == 403
    assert client.post(path, headers=admin, data=login).status_code == 400
    assert client.post(path, headers={**admin, "Referer": "https://other.example.test/"},
                       data={**login, "csrf_token": token}).status_code == 400
    assert not sign_ins

    assert client.post(path, headers=admin, data={**login, "csrf_token": token}).status_code == 303
    record = db.get(ub.ZLibraryConnection, 1)
    assert record.origin == origin and b"saved-session-key" not in record.session_token
    decrypted = settings_config.decrypt_secret(record.session_token)
    assert "saved-session-key" in decrypted and login["password"] not in decrypted and login["email"] not in decrypted
    confirmed = client.get(path, headers=admin)
    assert b"Account connected" in confirmed.data and b"saved-session-key" not in confirmed.data

    def search(connection, query, page, languages, formats):
        assert connection == (origin, "123", "saved-session-key")
        assert (languages, formats) == ((), ("epub",))
        return {"books": []}

    monkeypatch.setattr(zlibrary_catalog, "_post_search", search)
    assert client.get("/kosync/catalog/zlibrary?q=test", headers=device(2)).status_code == 200
    failed = client.post(path, headers=admin, data={**login, "password": "invalid", "csrf_token": token})
    assert b"refused" in failed.data and b'value="invalid"' not in failed.data
    assert client.get("/kosync/catalog/zlibrary?q=test", headers=device(2)).status_code == 200

    assert client.post(path, headers=admin, data={"action": "disconnect", "csrf_token": token}).status_code == 303
    db.expire_all()
    assert db.get(ub.ZLibraryConnection, 1) is None
    assert b"configured in the server environment" in client.get(path, headers=admin).data


def test_kindle_and_connector_use_same_private_resumable_search(app_data, monkeypatch, tmp_path):
    from time import monotonic, sleep
    from cps import notebook_assistant

    client, db = app_data
    token_file = tmp_path / 'inference-key'
    token_file.write_text('test-key-' * 8)
    monkeypatch.setenv('CWA_INFERENCE_TOKEN_FILE', str(token_file))
    monkeypatch.setattr(ub, 'init_db_thread', lambda: Session(ub._create_app_db_engine(db.bind.url.database)))
    calls = []

    def gateway(operation, payload, timeout):
        calls.append((operation, payload))
        if operation == '/embeddings':
            return {'embeddings': [[1., 0.] for text in payload['input']]}
        return {'answer': 'A private example [1].'}

    monkeypatch.setattr(notebook_semantic, 'gateway_request', gateway)
    def wait(path, headers):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            db.expire_all()
            result = client.get(path, headers=headers).json
            if result['state'] == 'ready':
                return result
            assert result['state'] == 'working', result
            sleep(.02)
        pytest.fail('Search did not finish')

    needle = 'a paraphrase'
    assert put(client, [annotation(text='First reader only')]).status_code == 200
    assert put(client, [annotation(text='Second reader secret')], user=2).status_code == 200
    path = '/kosync/notebook/search/' + 'a' * 32
    assert client.put(path, json={'question': needle}).status_code == 401
    assert client.put(path, headers=device(1), json={'question': needle, 'user_id': 2}).status_code == 400
    assert client.put(path, headers=device(1), json={'question': needle}).json['state'] == 'working'
    result = wait(path, device(1))
    assert result['sources'][0]['text'] == 'First reader only' and result['answer'].endswith('[1].')
    assert client.get(path, headers=device(2)).json['state'] == 'missing'
    assert client.put(path, headers=device(1), json={'question': needle}).json == result
    assert client.put(path, headers=device(1), json={'question': 'different'}).json['state'] == 'conflict'
    assert [name for name, _ in calls].count('/answer') == 1

    access = '/reading-notebook/access'
    browser = {'X-Test-User': '1'}
    csrf_key = re.search(rb'name="csrf_token" value="([^"]+)"', client.get(access, headers=browser).data)[1].decode()
    assert client.post(access, headers=browser, data={'action': 'create'}).status_code == 400
    created = client.post(access, headers=browser, data={'action': 'create', 'csrf_token': csrf_key})
    token = re.search(rb'<pre>([A-Za-z0-9_-]{43})</pre>', created.data)[1].decode()
    assert token not in client.get(access, headers=browser).text
    bearer = {'Authorization': 'Bearer ' + token}
    connector = '/reading-notebook/connector/search/' + 'b' * 32
    assert client.put(connector, headers=browser, json={'question': needle}).status_code == 401
    assert client.get(path, headers=bearer).status_code == 401
    assert client.put(connector, headers=bearer, json={'question': needle}).json['state'] == 'working'
    assert wait(connector, bearer) == result
    assert 'Second reader secret' not in repr(calls)
    assert client.post(access, headers=browser, data={'action': 'revoke', 'csrf_token': csrf_key}).status_code == 200
    assert client.get(connector, headers=bearer).status_code == 401


def test_gateway_uses_only_dedicated_credentials(monkeypatch, tmp_path):
    token = tmp_path / 'secret'
    token.write_text('x' * 40)
    monkeypatch.setenv('CWA_INFERENCE_TOKEN_FILE', str(token))
    monkeypatch.setenv('CWA_NOTEBOOK_OLLAMA_URL', 'http://ignored.invalid')
    captured = []

    def post(self, address, **kwargs):
        assert self.trust_env is False
        captured.append((address, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: {'embeddings': [[0., 3.]]})

    monkeypatch.setattr(notebook_semantic.requests.Session, 'post', post)
    vector, = notebook_semantic._embed(notebook_semantic.configuration(), ['query'], 2)
    assert list(vector) == [0., 1.]
    address, kwargs = captured[0]
    assert address == 'http://cwa-inference:8080/v1/embeddings' and kwargs['allow_redirects'] is False
    assert kwargs['headers'] == {'Authorization': 'Bearer ' + 'x' * 40}

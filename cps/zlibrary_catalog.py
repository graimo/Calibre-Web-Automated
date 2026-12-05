# SPDX-License-Identifier: GPL-3.0-or-later

"""Optional server-side connector for Z-Library search and imports into CWA."""

from contextlib import closing, contextmanager
import fcntl
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import tempfile
from time import monotonic
from urllib.parse import urljoin, urlsplit
from zipfile import BadZipFile, ZipFile
from zlib import error as CompressionError

from bs4 import BeautifulSoup
from cryptography.fernet import InvalidToken
from itsdangerous import BadData, URLSafeTimedSerializer
import requests
from flask import Blueprint, abort, current_app, flash, g, has_app_context, jsonify, make_response, redirect, request, url_for
from flask_babel import gettext as _
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import config, cw_advocate, logger, ub
from .constants import ZLIBRARY_PENDING_IDENTIFIER
from .cw_advocate.exceptions import UnacceptableAddressException
from .cw_login import current_user, login_required
from .render_template import render_title_template


PAGE_SIZE = 20
MAX_PAGE = 1000
MAX_RESPONSE = 2 * 1024 * 1024
MAX_EPUB = 100 * 1024 * 1024
MAX_UNPACKED_EPUB = 512 * 1024 * 1024
CONNECTION_ID = 1
SESSION_VALUE = re.compile(r"[A-Za-z0-9._%=+/-]{1,512}\Z")
BOOK_ID = re.compile(r"[1-9][0-9]{0,17}\Z")
BOOK_HASH = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
LEGACY_BOOK_HASH = re.compile(r"[a-fA-F0-9]{8,64}\Z")
PROVIDER_CLIENT = "Calibre-Web-Automated"
LANGUAGE_KEY = re.compile(r"[a-z][a-z0-9_]{0,39}\Z")
FORMAT_KEY = re.compile(r"[a-z0-9]{1,12}\Z")
SEARCH_FORMATS = ("epub", "pdf", "mobi", "azw3", "azw", "fb2", "cbz", "djvu", "djv", "lit", "rtf", "txt")
DEFAULT_FORMATS = ("epub",)
# Source types verified before handing the file to the ingest converter.
CONVERTIBLE_FORMATS = frozenset(("pdf", "mobi", "azw", "azw3", "rtf"))
FALLBACK_LANGUAGES = {
    "arabic": "Arabic", "brazilian": "Brazilian Portuguese", "chinese": "Chinese", "dutch": "Dutch",
    "english": "English", "french": "French", "german": "German", "hindi": "Hindi", "italian": "Italian",
    "japanese": "Japanese", "korean": "Korean", "polish": "Polish", "portuguese": "Portuguese",
    "russian": "Russian", "spanish": "Spanish", "swedish": "Swedish", "turkish": "Turkish",
    "ukrainian": "Ukrainian",
}
IMPORT_IDENTIFIER = "cwa-zlibrary"
IMPORT_FILENAME = re.compile(r"cwa-zlibrary-([a-f0-9]{64})\.(" + "|".join(sorted(CONVERTIBLE_FORMATS | {"epub"})) + r")\Z")
TOKEN_AGE = 24 * 60 * 60
COVER_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}\Z")
COVER_PATH = re.compile(r"/[a-zA-Z0-9/%_.-]+\.(?:jpe?g|png|webp|avif)\Z", re.IGNORECASE)
catalog_web = Blueprint("zlibrary_catalog", __name__)


log = logger.create()


class CatalogError(Exception):
    def __init__(self, code, status, detail=""):
        self.detail = detail
        self.code = code
        self.status = status


def log_search_failure(error, ref="-"):
    # Log only fixed categories and HTTP status. Provider bodies can contain session data.
    log.warning("Z-Library search ref=%s code=%s detail=%s", ref, error.code, error.detail or "-")


def _https_origin(value):
    origin = value.strip().rstrip("/")
    if len(origin) > 1024 or any(char.isspace() or ord(char) < 32 or char in "\\?#" for char in origin):
        return None
    try:
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
                or url.path or url.query or url.fragment):
            return None
        if url.port == 0:
            return None
    except ValueError:
        return None
    return origin


def _session_values(user, key):
    return (isinstance(user, (str, int)) and not isinstance(user, bool)
            and SESSION_VALUE.fullmatch(str(user)) and isinstance(key, str) and SESSION_VALUE.fullmatch(key))


def _environment_connection():
    origin = _https_origin(os.getenv("CWA_ZLIBRARY_URL", ""))
    user = os.getenv("CWA_ZLIBRARY_USER_ID", "").strip()
    key = os.getenv("CWA_ZLIBRARY_USER_KEY", "").strip()
    if not origin or not _session_values(user, key):
        return None
    return origin, user, key


def _saved_connection():
    if not has_app_context() or ub.session is None:
        return None
    with Session(ub.session.get_bind()) as database:
        return database.get(ub.ZLibraryConnection, CONNECTION_ID)


def _decode_connection(saved):
    if saved is None:
        return None
    try:
        user, key = json.loads(config.decrypt_secret(saved.session_token))
    except (InvalidToken, ValueError, TypeError):
        return None
    origin = _https_origin(saved.origin)
    if origin and _session_values(user, key):
        return origin, user, key
    return None


def _configuration():
    return _decode_connection(_saved_connection()) or _environment_connection()


def enabled():
    return _configuration() is not None


def _provider_json(send, url, headers=None, cookies=None, *, timeout=(4, 12), time_budget=25, **kwargs):
    deadline = monotonic() + time_budget
    request_headers = {"Accept": "application/json", "User-Agent": PROVIDER_CLIENT}
    if urlsplit(url).path.startswith("/eapi/"):
        request_headers["source"] = PROVIDER_CLIENT
    request_headers.update(headers or {})
    try:
        with send(
            url, cookies=cookies,
            headers=request_headers,
            timeout=timeout, stream=True, allow_redirects=False, **kwargs,
        ) as response:
            if response.status_code == 429:
                raise CatalogError("provider_limit", 429)
            if response.status_code != 200:
                return response.status_code, None
            body = bytearray()
            for chunk in response.iter_content(16384):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE or monotonic() > deadline:
                    raise CatalogError("provider_unavailable", 502, "response_limit")
            document = json.loads(body)
    except requests.RequestException as error:
        raise CatalogError("provider_unavailable", 502, type(error).__name__) from None
    except (ValueError, RecursionError):
        raise CatalogError("provider_unavailable", 502, "invalid_json") from None
    if not isinstance(document, dict):
        raise CatalogError("provider_unavailable", 502, "invalid_document")
    return 200, document


def _post_json(url, data, headers=None, cookies=None):
    return _provider_json(requests.post, url, headers, cookies, data=data)


def _post_search(configuration, query, page, languages, formats):
    origin, user, key = configuration
    data = {"message": query, "page": page, "limit": PAGE_SIZE}
    for parameter, values in (("languages", languages), ("extensions", formats)):
        data.update((f"{parameter}[{index}]", value) for index, value in enumerate(values))
    for attempt in range(2):
        status, document = _post_json(
            origin + "/eapi/book/search", data=data,
            cookies={"remix_userid": user, "remix_userkey": key},
        )
        if attempt or status not in (502, 503, 504):
            break
    if status in (400, 401, 403):
        raise CatalogError("provider_sign_in", 502)
    if document is None or document.get("error") or document.get("success") == 0:
        raise CatalogError("provider_unavailable", 502, f"http_{status}" if status != 200 else "search_rejected")
    return document


def _sign_in(origin, email, password):
    status, document = _post_json(
        origin + "/rpc.php",
        data={"isModal": "true", "email": email, "password": password, "site_mode": "books",
              "action": "login", "gg_json_mode": "1", "redirectUrl": origin + "/"},
        headers={"X-Requested-With": "XMLHttpRequest", "Origin": origin, "Referer": origin + "/"},
    )
    if status in (404, 405):
        status, document = _post_json(origin + "/eapi/user/login", data={"email": email, "password": password})
    if status in (400, 401, 403):
        raise CatalogError("provider_sign_in", 502)
    if document is None:
        raise CatalogError("provider_unavailable", 502)
    account = document.get("response") or document.get("user")
    if isinstance(account, dict):
        user = account.get("user_id") or account.get("id")
        key = account.get("user_key") or account.get("remix_userkey")
        if _session_values(user, key):
            return str(user), key
    raise CatalogError("provider_sign_in", 502)


def _private_response(template, referrer_policy="no-referrer", **context):
    response = make_response(render_title_template(template, **context))
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = referrer_policy
    return response


@catalog_web.route("/zlibrary/settings", methods=["GET", "POST"])
@login_required
def settings():
    if not current_user.role_admin():
        abort(403)
    failure = None
    submitted_origin = None
    if request.method == "POST":
        try:
            action = request.form.get("action")
            if action == "connect":
                submitted_origin = _https_origin(request.form.get("origin", ""))
                email = request.form.get("email", "").strip()
                password = request.form.get("password", "")
                if not submitted_origin or not 1 <= len(email) <= 320 or not 1 <= len(password) <= 1024:
                    raise CatalogError("invalid_login", 400)
                user, key = _sign_in(submitted_origin, email, password)
                values = {"origin": submitted_origin, "session_token": config.encrypt_secret(json.dumps([user, key]))}
                with Session(ub.session.get_bind()) as database, database.begin():
                    statement = insert(ub.ZLibraryConnection).values(id=CONNECTION_ID, **values)
                    database.execute(statement.on_conflict_do_update(index_elements=["id"], set_=values))
            elif action == "disconnect":
                with Session(ub.session.get_bind()) as database, database.begin():
                    saved = database.get(ub.ZLibraryConnection, CONNECTION_ID)
                    if saved is not None:
                        database.delete(saved)
            else:
                abort(400)
            return redirect(url_for(".settings"), code=303)
        except SQLAlchemyError:
            failure = _("Could not save the Z-Library account. Try again.")
        except CatalogError as error:
            messages = {
                "invalid_login": _("Enter the HTTPS address, email and password for your Z-Library account."),
                "provider_sign_in": _("Z-Library refused the sign-in. Check your account details and try again."),
                "provider_limit": _("Z-Library is limiting sign-ins. Try again later."),
            }
            failure = messages.get(error.code, _("Could not connect to Z-Library. Check the address and try again."))

    saved = _saved_connection()
    environment = _environment_connection()
    origin = (submitted_origin or (saved.origin if saved else None)
              or _https_origin(os.getenv("CWA_ZLIBRARY_URL", "")) or "")
    return _private_response(
        "zlibrary_settings.html", title=_("Z-Library account"), page="zlibrary-settings",
        referrer_policy="same-origin",
        origin=origin, connected=bool(_decode_connection(saved)), has_saved_account=saved is not None,
        environment_configured=bool(environment), failure=failure,
    )


def _plain(value, limit):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    return str(value).strip()[:limit]


def _filter_values(values, pattern, limit):
    keys = (_plain(value, 80).lower() for value in values)
    return tuple(dict.fromkeys(key for key in keys if pattern.fullmatch(key)))[:limit]


def requested_filters(parameters):
    languages = _filter_values(parameters.getlist("language"), LANGUAGE_KEY, 192)
    formats = _filter_values(parameters.getlist("format"), FORMAT_KEY, 16) if "format" in parameters else DEFAULT_FORMATS
    return languages, formats


@lru_cache(maxsize=8)
def _provider_languages(origin, _interval):
    configuration = _configuration()
    if not configuration or configuration[0] != origin:
        return {}
    _, user, key = configuration
    try:
        _, document = _provider_json(requests.get, origin + "/eapi/info/languages",
                                     cookies={"remix_userid": user, "remix_userkey": key},
                                     timeout=(2, 3), time_budget=5)
    except CatalogError:
        return {}
    languages = document.get("languages") if document else None
    return {key: _plain(name, 80) for key, name in languages.items()
            if LANGUAGE_KEY.fullmatch(key) and _plain(name, 80)} if isinstance(languages, dict) else {}


def filter_options(languages=(), formats=()):
    configuration = _configuration()
    name_by_language = {key: key.replace("_", " ").title() for key in languages}
    name_by_language.update(FALLBACK_LANGUAGES)
    if configuration:
        name_by_language.update(_provider_languages(configuration[0], int(monotonic() // 900)))
    return {
        "languages": sorted(name_by_language.items(), key=lambda item: item[1].casefold()),
        "formats": tuple(dict.fromkeys((*SEARCH_FORMATS, *formats))),
    }


def _cover_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    value = value.strip()
    if value.startswith("//"):
        value = "https:" + value
    try:
        cover = urlsplit(value)
    except ValueError:
        return None
    host = cover.netloc.lower()
    if (cover.scheme != "https" or not COVER_HOST.fullmatch(host) or host.endswith((".localhost", ".local"))
            or not COVER_PATH.fullmatch(cover.path) or "//" in cover.path
            or any(segment in (".", "..") for segment in cover.path.lower().replace("%2e", ".").split("/"))
            or cover.path.lower().endswith("/cover-not-exists.png")):
        return None
    return f"https://{host}{cover.path}"


def _synopsis(value):
    source = _plain(value, 12000)
    description = BeautifulSoup(source, "html.parser")
    for node in description(["script", "style", "iframe", "template"]):
        if node.parent is not None:
            node.decompose()
    for node in description(["p", "div", "br", "li", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"]):
        node.insert_before("\n")
        node.insert_after("\n")
    lines = (" ".join(line.split()) for line in description.get_text().splitlines())
    return "\n\n".join(line for line in lines if line)[:8000].rstrip()


def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="cwa-zlibrary-import-v1")


def _safe_entry(row, include_covers, import_user, origin, formats, import_formats):
    if not isinstance(row, dict):
        return None
    extension = _plain(row.get("extension"), 16).lower()
    if not FORMAT_KEY.fullmatch(extension) or (formats and extension not in formats):
        return None
    title = _plain(row.get("title"), 512)
    if not title:
        return None
    pages = _plain(row.get("pages"), 8)
    identifier = _plain(row.get("isbn") or row.get("identifier"), 48)
    isbn = re.sub(r"[\s-]", "", identifier)
    entry = {
        "title": title,
        "author": _plain(row.get("author"), 512),
        "language": _plain(row.get("language"), 48),
        "publisher": _plain(row.get("publisher"), 180),
        "series": _plain(row.get("series"), 180),
        "pages": int(pages) if re.fullmatch(r"[1-9][0-9]{0,6}", pages) else None,
        "isbn": identifier if re.fullmatch(r"[0-9]{13}|[0-9]{9}[0-9Xx]", isbn) else "",
        "year": _plain(row.get("year"), 12),
        "format": extension.upper(),
        "size": _plain(row.get("filesizeString") or row.get("filesize"), 32),
        "description": _synopsis(row.get("description")),
    }
    if include_covers:
        entry["cover"] = _cover_url(row.get("cover"))
    if extension in import_formats and import_user is not None:
        book_id, book_hash = str(row.get("id")), row.get("hash")
        if BOOK_ID.fullmatch(book_id) and isinstance(book_hash, str) and BOOK_HASH.fullmatch(book_hash):
            entry["import_token"] = _serializer().dumps([import_user, origin, book_id, book_hash, extension])
    return entry


def search(query, page=1, *, include_covers=False, import_user=None, languages=(), formats=DEFAULT_FORMATS):
    query = query.strip()
    if not 1 <= len(query) <= 200 or not 1 <= page <= MAX_PAGE:
        raise CatalogError("invalid_query", 400)
    configuration = _configuration()
    if configuration is None:
        raise CatalogError("not_configured", 503)
    document = _post_search(configuration, query, page, languages, formats)
    exact = document.get("exactMatch")
    books = document.get("books")
    if books is None or books == {} or books == []:
        books = exact.get("books") if isinstance(exact, dict) else []
    if books is None or books == {}:
        books = []
    if isinstance(books, dict) and "id" in books:
        books = [books]
    if not isinstance(books, list):
        raise CatalogError("provider_unavailable", 502, "invalid_books")
    import_formats = {"epub"}
    if import_user is not None and (not formats or CONVERTIBLE_FORMATS.intersection(formats)):
        import_formats.update(_convertible_uploads())
    entries = [item for row in books[:PAGE_SIZE]
               if (item := _safe_entry(row, include_covers, import_user, configuration[0], formats, import_formats))]
    pagination = document.get("pagination")
    try:
        total = int(pagination["total_items"])
    except (KeyError, TypeError, ValueError, OverflowError):
        total = None
    return {"version": 1, "books": entries, "page": page, "filters": {"languages": languages, "formats": formats},
            "more": page < MAX_PAGE and (total > page * PAGE_SIZE if total is not None else len(books) >= PAGE_SIZE)}


def _download_link(configuration, book_id, book_hash, extension):
    origin, user, key = configuration
    status, document = _provider_json(requests.get, f"{origin}/eapi/book/{book_id}/{book_hash}/file",
                                      cookies={"remix_userid": user, "remix_userkey": key})
    if status in (401, 403):
        raise CatalogError("provider_sign_in", 502)
    record = document.get("file") if document and document.get("success") == 1 else None
    if isinstance(record, dict):
        if record.get("allowDownload") is False:
            raise CatalogError("provider_limit", 429)
        if (str(record.get("extension", extension)).lower() == extension
                and isinstance(link := record.get("downloadLink"), str) and link):
            return link
    if status in (404, 410):
        raise CatalogError("provider_book_unavailable", 410)
    raise CatalogError("provider_unavailable", 502)


def _download_address(base, link):
    if not link or len(link) > 4096 or any(char.isspace() or ord(char) < 32 or char == "\\" for char in link):
        raise CatalogError("provider_unavailable", 502)
    try:
        parsed = urlsplit(urljoin(base, link))
        if (parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.password is None
                and not parsed.fragment and parsed.port != 0):
            return parsed
    except ValueError:
        pass
    raise CatalogError("provider_unavailable", 502)


def _stream_book(configuration, link, output):
    origin, user, key = configuration
    address = _download_address(origin + "/", link)
    origin_address = urlsplit(origin)
    deadline = monotonic() + 45
    try:
        with cw_advocate.Session() as session:
            session.trust_env = False
            for _ in range(5):
                same_origin = (address.hostname, address.port or 443) == (origin_address.hostname, origin_address.port or 443)
                cookies = {"remix_userid": user, "remix_userkey": key} if same_origin else None
                session.cookies.clear()
                with session.get(address.geturl(), cookies=cookies, stream=True, allow_redirects=False,
                                 headers={"Accept": "*/*",
                                          "Accept-Encoding": "identity", "User-Agent": "Calibre-Web-Automated"},
                                 timeout=(4, 12)) as response:
                    if monotonic() > deadline:
                        break
                    if response.is_redirect:
                        address = _download_address(address.geturl(), response.headers["Location"])
                        continue
                    if response.status_code == 429:
                        raise CatalogError("provider_limit", 429)
                    if response.status_code != 200:
                        break
                    size = 0
                    for chunk in response.iter_content(64 * 1024):
                        size += len(chunk)
                        if size > MAX_EPUB or monotonic() > deadline:
                            raise CatalogError("provider_unavailable", 502)
                        output.write(chunk)
                    if size:
                        return
                    break
    except (requests.RequestException, UnacceptableAddressException):
        pass
    raise CatalogError("provider_unavailable", 502)


def _validate_epub(file):
    try:
        with ZipFile(file) as archive:
            members = archive.infolist()
            if (len(members) <= 10000 and sum(item.file_size for item in members) <= MAX_UNPACKED_EPUB
                    and all(not item.flag_bits & 1 and "\\" not in item.filename
                            and not item.filename.startswith("/") and ".." not in PurePosixPath(item.filename).parts
                            for item in members)
                    and archive.getinfo("mimetype").file_size == 20
                    and archive.read("mimetype") == b"application/epub+zip"
                    and archive.getinfo("META-INF/container.xml").file_size > 0):
                return
    except (BadZipFile, CompressionError, KeyError, NotImplementedError, RuntimeError, ValueError):
        pass
    raise CatalogError("provider_invalid_epub", 502)


def _validate_source(file, extension):
    if extension == "epub":
        return _validate_epub(file)
    file.seek(0)
    header = file.read(80)
    if extension == "pdf" and header.startswith(b"%PDF-"):
        return
    if extension == "rtf" and header.startswith(b"{\\rtf"):
        return
    if extension in ("azw", "mobi", "azw3") and header[60:68] == b"BOOKMOBI":
        return
    raise CatalogError("provider_invalid_source", 502)


def _visible_import(identifier):
    from . import calibre_db, db

    calibre_db.ensure_session()
    return (calibre_db.session.query(db.Books.id, db.Books.uuid)
            .filter(calibre_db.common_filters(),
                    db.Books.identifiers.any((db.Identifiers.type == IMPORT_IDENTIFIER)
                                             & (db.Identifiers.val == identifier)),
                    ~db.Books.identifiers.any(db.Identifiers.type == ZLIBRARY_PENDING_IDENTIFIER),
                    db.Books.data.any(db.Data.format == "EPUB"))
            .order_by(db.Books.id.desc()).first())


def _unfinished_import(identifier):
    from . import calibre_db, db

    calibre_db.ensure_session()
    return calibre_db.session.query(db.Identifiers.id).filter_by(
        type=ZLIBRARY_PENDING_IDENTIFIER, val=identifier).first() is not None


@contextmanager
def _import_slot(identifier):
    # Fixed number of lock files shared by this server's web workers.
    path = Path(tempfile.gettempdir()) / f"cwa-zlibrary-{identifier[:2]}.lock"
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def _epub_upload_allowed():
    formats = {item.strip().lower() for item in (getattr(config, "config_upload_formats", "") or "").split(",")}
    return bool({"", "epub"} & formats)


def _convertible_uploads():
    """Check the existing ingest policy without initializing or migrating its database."""
    from cwa_db import CWA_DB
    path = Path(CWA_DB.configured_database_path()).as_uri()
    try:
        with closing(sqlite3.connect(f"{path}?mode=ro", uri=True, timeout=1)) as database:
            settings = database.execute("SELECT auto_convert, auto_convert_target_format, auto_convert_ignored_formats,"
                                        " auto_ingest_ignored_formats FROM cwa_settings LIMIT 1").fetchone()
    except sqlite3.Error:
        return set()
    if not settings or not settings[0] or settings[1].strip().lower() != "epub":
        return set()
    allowed = {s.strip().lower() for s in (getattr(config, "config_upload_formats", "") or "").split(",") if s.strip()}
    ignored = {s.strip().lower().lstrip(".") for value in settings[2:] for s in (value or "").split(",")}
    return (CONVERTIBLE_FORMATS & (allowed or CONVERTIBLE_FORMATS)) - ignored


def import_block_reason(user):
    if not user.role_upload():
        return "upload_forbidden"
    if not _epub_upload_allowed():
        return "epub_upload_disabled"


def _import_message(code):
    messages = {
        "upload_forbidden": _("Your CWA account needs upload permission to import books."),
        "epub_upload_disabled": _("EPUB uploads are disabled in CWA."),
        "invalid_result": _("Search again to refresh this Z-Library result."),
        "not_configured": _("Z-Library is not configured on this CWA server."),
        "provider_sign_in": _("Reconnect the Z-Library account in CWA."),
        "provider_limit": _("The Z-Library download limit has been reached. Try again later."),
        "provider_book_unavailable": _("This edition is no longer available from Z-Library."),
        "provider_invalid_epub": _("Z-Library did not return a valid EPUB."),
        "provider_invalid_source": _("The file does not match the format of the selected edition."),
        "conversion_disabled": _("CWA is not configured to convert this format to EPUB."),
        "conversion_failed": _("CWA could not convert this edition to EPUB. Try another edition."),
        "ingest_unavailable": _("CWA could not write to its import folder."),
        "ingest_incomplete": _("CWA did not finish processing this book."),
    }
    return messages.get(code, _("Could not add this book to CWA."))


def import_epub(user, token, *, start):
    from .library_control import ensure_user_ingest_dir

    try:
        fields = _serializer().loads(token, max_age=TOKEN_AGE)
        if len(fields) == 4:  # Existing tokens identify EPUB editions.
            fields = [*fields, "epub"]
        owner, origin, book_id, book_hash, extension = fields
        if (owner != user.id or not isinstance(book_id, str) or not BOOK_ID.fullmatch(book_id)
                or not isinstance(book_hash, str) or not BOOK_HASH.fullmatch(book_hash)
                or extension not in CONVERTIBLE_FORMATS | {"epub"}):
            raise ValueError
    except (BadData, ValueError, TypeError):
        raise CatalogError("invalid_result", 400) from None
    configuration = _configuration()
    if configuration is None:
        raise CatalogError("not_configured", 503)
    if origin != configuration[0]:
        raise CatalogError("invalid_result", 400)

    # Preserve the identifiers written by earlier CWA releases.
    identity_hash = book_hash.lower() if LEGACY_BOOK_HASH.fullmatch(book_hash) else book_hash
    identifier = sha256(f"{owner}\n{origin}\n{book_id}\n{identity_hash}".encode()).hexdigest()
    try:
        folder = ensure_user_ingest_dir(user)
        if folder is None:
            raise CatalogError("ingest_unavailable", 503)
        destination = Path(folder) / f"{IMPORT_IDENTIFIER}-{identifier}.{extension}"
        with _import_slot(identifier) as acquired:
            if not acquired:
                return {"version": 1, "state": "waiting"}
            # While the source still exists, the ingest worker may be assigning ownership and metadata.
            if destination.is_file():
                return {"version": 1, "state": "queued"}
            book = _visible_import(identifier)
            if book is not None:
                return {"version": 1, "state": "ready", "processed": True, "id": book.id, "uuid": book.uuid}
            if _unfinished_import(identifier):
                raise CatalogError("ingest_incomplete", 409)
            failure = Path(str(destination) + ".cwa.failed.json")
            if failure.is_file() and not start:
                with failure.open("rb") as saved:
                    marker = saved.read(128)
                code = {b'{"error":"conversion_disabled"}': "conversion_disabled",
                        b'{"error":"ingest_incomplete"}': "ingest_incomplete"}.get(marker, "conversion_failed")
                raise CatalogError(code, 422)
            if not start:
                return {"version": 1, "state": "missing"}
            if not _epub_upload_allowed():
                raise CatalogError("epub_upload_disabled", 403)
            if extension != "epub" and extension not in _convertible_uploads():
                raise CatalogError("conversion_disabled", 403)
            link = _download_link(configuration, book_id, book_hash, extension)
            staged = tempfile.NamedTemporaryFile(dir=folder, suffix=".uploading", delete=False)
            try:
                with staged:
                    _stream_book(configuration, link, staged)
                    staged.flush()
                    _validate_source(staged, extension)
                failure.unlink(missing_ok=True)
                os.replace(staged.name, destination)
            finally:
                Path(staged.name).unlink(missing_ok=True)
            return {"version": 1, "state": "queued"}
    except OSError:
        raise CatalogError("ingest_unavailable", 503) from None


@catalog_web.get("/zlibrary")
@login_required
def browse():
    query = request.args.get("q", "").strip()[:200]
    page = max(1, min(request.args.get("page", 1, type=int), MAX_PAGE))
    results, failure = None, None
    blocked = import_block_reason(current_user)
    languages, formats = requested_filters(request.args)
    if query:
        try:
            results = search(query, page, include_covers=True, import_user=current_user.id if not blocked else None,
                             languages=languages, formats=formats)
            g.zlibrary_cover_origins = sorted({
                f"https://{urlsplit(book['cover']).netloc}" for book in results["books"] if book.get("cover")
            })
        except CatalogError as error:
            messages = {
                "not_configured": _("Z-Library is not configured on this CWA server."),
                "provider_sign_in": _("Z-Library refused the account configured in CWA."),
                "provider_limit": _("Z-Library is limiting searches. Try again later."),
            }
            failure = messages.get(error.code, _("Could not search Z-Library."))
    return _private_response(
        "zlibrary_catalog.html", title=_("Search Z-Library"), page="zlibrary",
        query=query, results=results, failure=failure, current_page=page,
        languages=languages, formats=formats, options=filter_options(languages, formats),
        search_params={"q": query, "language": languages, "format": formats or [""]},
        import_block=_import_message(blocked) if blocked else None,
    )


@catalog_web.post("/zlibrary/import")
@login_required
def import_from_browser():
    wants_json = request.accept_mimetypes.best == "application/json"
    states = {
        "queued": _("Book received. CWA is processing it for your library."),
        "waiting": _("CWA is receiving this book…"),
        "missing": _("The import has not appeared in CWA yet."),
        "ready": _("Added to your CWA library."),
    }
    try:
        if not current_user.role_upload():
            raise CatalogError("upload_forbidden", 403)
        token, start = request.form.get("token", ""), request.form.get("start", "")
        if not 1 <= len(token) <= 1536 or start not in ("0", "1"):
            raise CatalogError("invalid_result", 400)
        result = import_epub(current_user, token, start=start == "1")
        result["message"] = states[result["state"]]
        if result["state"] == "ready":
            result["book_url"] = url_for("web.show_book", book_id=result["id"])
    except CatalogError as error:
        result = {"error": error.code, "message": _import_message(error.code)}
        status = error.status
    except SQLAlchemyError:
        result = {"error": "import_failed", "message": _import_message(None)}
        status = 500
    else:
        status = 200
    if wants_json:
        response = jsonify(result)
        response.headers["Cache-Control"] = "private, no-store"
        return response, status
    if result.get("book_url"):
        return redirect(result["book_url"], code=303)
    flash(result["message"], "success" if status == 200 else "error")
    query = request.form.get("q", "")[:200]
    page = max(1, min(request.form.get("page", 1, type=int), MAX_PAGE))
    languages, formats = requested_filters(request.form)
    return redirect(url_for("zlibrary_catalog.browse", q=query, page=page, language=languages,
                            format=formats or [""]), code=303)

# SPDX-License-Identifier: GPL-3.0-or-later

"""Optional server-side connector for Z-Library catalog search."""

import json
import os
import re
from time import monotonic
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from cryptography.fernet import InvalidToken
import requests
from flask import Blueprint, abort, g, has_app_context, make_response, redirect, request, url_for
from flask_babel import gettext as _
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import config, ub
from .cw_login import current_user, login_required
from .render_template import render_title_template


PAGE_SIZE = 20
MAX_PAGE = 1000
MAX_RESPONSE = 2 * 1024 * 1024
CONNECTION_ID = 1
SESSION_VALUE = re.compile(r"[A-Za-z0-9._%=+/-]{1,512}\Z")
COVER_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}\Z")
COVER_PATH = re.compile(r"/[a-zA-Z0-9/%_.-]+\.(?:jpe?g|png|webp|avif)\Z", re.IGNORECASE)
catalog_web = Blueprint("zlibrary_catalog", __name__)


class CatalogError(Exception):
    def __init__(self, code, status):
        self.code = code
        self.status = status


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


def _post_json(url, data, headers=None, cookies=None):
    deadline = monotonic() + 25
    try:
        with requests.post(
            url, data=data, cookies=cookies,
            headers={"Accept": "application/json", "User-Agent": "Calibre-Web-Automated", **(headers or {})},
            timeout=(4, 12), stream=True, allow_redirects=False,
        ) as response:
            if response.status_code == 429:
                raise CatalogError("provider_limit", 429)
            if response.status_code != 200:
                return response.status_code, None
            body = bytearray()
            for chunk in response.iter_content(16384):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE or monotonic() > deadline:
                    raise CatalogError("provider_unavailable", 502)
            document = json.loads(body)
    except (requests.RequestException, ValueError, RecursionError):
        raise CatalogError("provider_unavailable", 502) from None
    if not isinstance(document, dict):
        raise CatalogError("provider_unavailable", 502)
    return 200, document


def _post_search(configuration, query, page):
    origin, user, key = configuration
    status, document = _post_json(
        origin + "/eapi/book/search",
        data={"message": query, "page": page, "limit": PAGE_SIZE, "extensions[0]": "epub"},
        cookies={"remix_userid": user, "remix_userkey": key},
    )
    if status in (400, 401, 403):
        raise CatalogError("provider_sign_in", 502)
    if document is None or document.get("error") or document.get("success") == 0:
        raise CatalogError("provider_unavailable", 502)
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


def _safe_entry(row, include_covers):
    if not isinstance(row, dict) or _plain(row.get("extension"), 12).lower() != "epub":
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
        "format": "EPUB",
        "size": _plain(row.get("filesizeString") or row.get("filesize"), 32),
        "description": _synopsis(row.get("description")),
    }
    if include_covers:
        entry["cover"] = _cover_url(row.get("cover"))
    return entry


def search(query, page=1, *, include_covers=False):
    query = query.strip()
    if not 1 <= len(query) <= 200 or not 1 <= page <= MAX_PAGE:
        raise CatalogError("invalid_query", 400)
    configuration = _configuration()
    if configuration is None:
        raise CatalogError("not_configured", 503)
    document = _post_search(configuration, query, page)
    exact = document.get("exactMatch")
    books = document.get("books", exact.get("books", []) if isinstance(exact, dict) else [])
    if isinstance(books, dict) and "id" in books:
        books = [books]
    if not isinstance(books, list):
        raise CatalogError("provider_unavailable", 502)
    entries = [item for row in books[:PAGE_SIZE] if (item := _safe_entry(row, include_covers))]
    pagination = document.get("pagination")
    try:
        total = int(pagination["total_items"])
    except (KeyError, TypeError, ValueError, OverflowError):
        total = None
    return {"version": 1, "books": entries, "page": page,
            "more": page < MAX_PAGE and (total > page * PAGE_SIZE if total is not None else len(books) >= PAGE_SIZE)}


@catalog_web.get("/zlibrary")
@login_required
def browse():
    query = request.args.get("q", "").strip()[:200]
    page = max(1, min(request.args.get("page", 1, type=int), MAX_PAGE))
    results, failure = None, None
    if query:
        try:
            results = search(query, page, include_covers=True)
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
    )

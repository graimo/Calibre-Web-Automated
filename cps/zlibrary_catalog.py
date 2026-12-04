# SPDX-License-Identifier: GPL-3.0-or-later

"""Optional server-side connector for Z-Library catalog search."""

import json
import os
import re
from time import monotonic
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
import requests
from flask import Blueprint, make_response, request
from flask_babel import gettext as _

from .cw_login import login_required
from .render_template import render_title_template


PAGE_SIZE = 20
MAX_PAGE = 1000
MAX_RESPONSE = 2 * 1024 * 1024
SESSION_VALUE = re.compile(r"[A-Za-z0-9._%=+/-]{1,512}\Z")
catalog_web = Blueprint("zlibrary_catalog", __name__)


class CatalogError(Exception):
    def __init__(self, code, status):
        self.code = code
        self.status = status


def _configuration():
    origin = os.getenv("CWA_ZLIBRARY_URL", "").strip().rstrip("/")
    user = os.getenv("CWA_ZLIBRARY_USER_ID", "").strip()
    key = os.getenv("CWA_ZLIBRARY_USER_KEY", "").strip()
    if not origin or not SESSION_VALUE.fullmatch(user) or not SESSION_VALUE.fullmatch(key):
        return None
    try:
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.path or url.query or url.fragment):
            return None
        if url.port == 0:
            return None
    except ValueError:
        return None
    if any(char.isspace() or ord(char) < 32 or char == "\\" for char in origin):
        return None
    return origin, user, key


def enabled():
    return _configuration() is not None


def _post_search(configuration, query, page):
    origin, user, key = configuration
    deadline = monotonic() + 25
    try:
        with requests.post(
            origin + "/eapi/book/search",
            data={"message": query, "page": page, "limit": PAGE_SIZE, "extensions[0]": "epub"},
            cookies={"remix_userid": user, "remix_userkey": key},
            headers={"Accept": "application/json", "User-Agent": "Calibre-Web-Automated"},
            timeout=(4, 12), stream=True, allow_redirects=False,
        ) as response:
            if response.status_code in (400, 401, 403):
                raise CatalogError("provider_sign_in", 502)
            if response.status_code == 429:
                raise CatalogError("provider_limit", 429)
            if response.status_code != 200:
                raise CatalogError("provider_unavailable", 502)
            body = bytearray()
            for chunk in response.iter_content(16384):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE or monotonic() > deadline:
                    raise CatalogError("provider_unavailable", 502)
            document = json.loads(body)
    except (requests.RequestException, ValueError, RecursionError):
        raise CatalogError("provider_unavailable", 502) from None
    if not isinstance(document, dict) or document.get("error") or document.get("success") == 0:
        raise CatalogError("provider_unavailable", 502)
    return document


def _plain(value, limit):
    if value is None or not isinstance(value, (str, int)):
        return ""
    return str(value).strip()[:limit]


def _safe_entry(row):
    if not isinstance(row, dict) or _plain(row.get("extension"), 12).lower() != "epub":
        return None
    title = _plain(row.get("title"), 512)
    if not title:
        return None
    description = BeautifulSoup(_plain(row.get("description"), 12000), "html.parser")
    for node in description(["script", "style"]):
        node.decompose()
    return {
        "title": title,
        "author": _plain(row.get("author"), 512),
        "language": _plain(row.get("language"), 48),
        "publisher": _plain(row.get("publisher"), 180),
        "year": _plain(row.get("year"), 12),
        "format": "EPUB",
        "size": _plain(row.get("filesizeString") or row.get("filesize"), 32),
        "description": description.get_text(" ", strip=True)[:8000],
    }


def search(query, page=1):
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
    entries = [item for row in books[:PAGE_SIZE] if (item := _safe_entry(row))]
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
            results = search(query, page)
        except CatalogError as error:
            messages = {
                "not_configured": _("Z-Library is not configured on this CWA server."),
                "provider_sign_in": _("Z-Library refused the account configured in CWA."),
                "provider_limit": _("Z-Library is limiting searches. Try again later."),
            }
            failure = messages.get(error.code, _("Could not search Z-Library."))
    response = make_response(render_title_template(
        "zlibrary_catalog.html", title=_("Search Z-Library"), page="zlibrary",
        query=query, results=results, failure=failure, current_page=page,
    ))
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response

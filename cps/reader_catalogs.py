# SPDX-License-Identifier: GPL-3.0-or-later
"""Public catalog discovery using CWA's existing metadata providers."""
from importlib import import_module
from os import getenv
import re
import requests

from . import config, logger

log = logger.create()
PROVIDERS = {"openlibrary": "OpenLibrary", "google": "Google", "hardcover": "Hardcover"}


def search(user, query, provider="openlibrary", *, page=1, limit=3, field="any", language="", order="relevance",
           browse=False):
    from .search_metadata import _get_global_provider_enabled_map, _provider_is_globally_enabled

    if provider not in PROVIDERS:
        raise ValueError("Unknown book catalog")
    enabled = _get_global_provider_enabled_map()
    preferences = (user.view_settings or {}).get("metadata", {})
    if not _provider_is_globally_enabled(enabled, provider) or not preferences.get(provider, True):
        return [], "disabled"
    instance = getattr(import_module("cps.metadata_provider." + provider), PROVIDERS[provider])()
    options = {}
    if browse:
        if not 1 <= page <= 20 or not 1 <= limit <= 10 or field not in ("any", "title", "author", "subject", "isbn"):
            raise ValueError("Invalid book catalog page or field")
        if provider == "hardcover" and language:
            return [], "unsupported_language_filter"
        if provider == "hardcover" and order != "relevance":
            return [], "unsupported_sort"
        options.update(page=page, limit=limit, field=field, language=language, order=order)
    if provider == "hardcover":
        token = (user.hardcover_token or getattr(config, "config_hardcover_token", None)
                 or getenv("HARDCOVER_TOKEN"))
        if not token:
            return [], "not_configured"
        # Assistant tools run in a worker without Flask's current_user proxy.
        options["token"] = token
    try:
        records = instance.search(query, locale=user.locale or "en", **options) or []
    except Exception:
        log.warning("Reading assistant book catalog %s unavailable", provider)
        return [], "unavailable"
    cards, seen = [], set()
    for record in records:
        title = (record.title or "").strip()
        author = ", ".join(record.authors or [])
        key = (title.casefold(), author.casefold())
        if not title or not author or key in seen or len(title) > 150 or len(author) > 90 or len(title) + len(author) >= 200:
            continue
        seen.add(key)
        cards.append(dict(kind="bibliography", title=title, author=author, provider=provider,
                          catalog_id=str(record.id) if getattr(record, "id", None) else "",
                          text=(record.description or "")[:1000], tags=(record.tags or [])[:8],
                          languages=record.languages or [], date=record.publishedDate or "",
                          identifiers=record.identifiers or {}))
        if len(cards) == limit:
            break
    return cards, "found" if cards else "empty_or_unavailable"


def details(user, card):
    """Fetch only fixed provider endpoints for an already retrieved public record."""
    from .search_metadata import _get_global_provider_enabled_map, _provider_is_globally_enabled
    provider = card.get("provider")
    if card.get("kind") != "bibliography" or provider not in PROVIDERS:
        raise ValueError("Not a public catalog reference")
    if (not _provider_is_globally_enabled(_get_global_provider_enabled_map(), provider)
            or not (user.view_settings or {}).get("metadata", {}).get(provider, True)):
        return [], "disabled"
    identifier = card.get("catalog_id", "")
    try:
        if provider == "google" and re.fullmatch(r"[\w-]{1,100}", identifier, re.ASCII):
            response = requests.get("https://www.googleapis.com/books/v1/volumes/" + identifier, timeout=15)
            response.raise_for_status()
            data = response.json().get("volumeInfo", {})
            description = data.get("description", "")
        elif provider == "openlibrary" and re.fullmatch(r"(?:works/)?OL\d+W", identifier):
            work = identifier.rsplit("/", 1)[-1]
            response = requests.get("https://openlibrary.org/works/" + work + ".json", timeout=15,
                                    headers={"User-Agent": "Calibre-Web-Automated/metadata"})
            response.raise_for_status()
            description = response.json().get("description", "")
            if isinstance(description, dict):
                description = description.get("value", "")
        elif provider == "hardcover" and identifier.isdigit():
            from .reader_recommendations import matches
            found, status = search(user, "hardcover-id:" + identifier, provider, limit=10)
            matching = next((c for c in found if matches(card, c)), None)
            return ([matching] if matching else []), status
        else:
            return [], "details_unavailable"
        return [dict(card, text=str(description or card.get("text", ""))[:4000])], "found"
    except requests.RequestException:
        return [], "unavailable"
    except (ValueError, TypeError, AttributeError):
        return [], "unavailable"

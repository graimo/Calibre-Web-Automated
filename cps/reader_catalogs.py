# SPDX-License-Identifier: GPL-3.0-or-later
"""Public catalog discovery using CWA's existing metadata providers."""
from importlib import import_module
from os import getenv

from . import config, logger

log = logger.create()
PROVIDERS = {"openlibrary": "OpenLibrary", "google": "Google", "hardcover": "Hardcover"}


def search(user, query, provider="openlibrary"):
    from .search_metadata import _get_global_provider_enabled_map, _provider_is_globally_enabled

    if provider not in PROVIDERS:
        raise ValueError("Unknown book catalog")
    enabled = _get_global_provider_enabled_map()
    preferences = (user.view_settings or {}).get("metadata", {})
    if not _provider_is_globally_enabled(enabled, provider) or not preferences.get(provider, True):
        return [], "disabled"
    instance = getattr(import_module("cps.metadata_provider." + provider), PROVIDERS[provider])()
    options = {}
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
                          text=(record.description or "")[:1000], tags=(record.tags or [])[:8],
                          languages=record.languages or [], date=record.publishedDate or "",
                          identifiers=record.identifiers or {}))
        if len(cards) == 3:
            break
    return cards, "found" if cards else "empty_or_unavailable"

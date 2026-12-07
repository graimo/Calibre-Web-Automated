# SPDX-License-Identifier: GPL-3.0-or-later
from types import SimpleNamespace

import pytest

from cps.metadata_provider.google import Google
from cps.metadata_provider.openlibrary import OpenLibrary
from cps.metadata_provider.hardcover import Hardcover

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("provider", [Google, OpenLibrary])
def test_catalog_pagination_and_filters_reach_existing_http_provider(monkeypatch, provider):
    calls = []
    def get(url, **options):
        calls.append(options)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"items": [], "docs": []})
    module = __import__(provider.__module__, fromlist=["requests"])
    monkeypatch.setattr(module.requests, "get", get)
    if provider is Google:
        monkeypatch.setattr(Google, "_api_key", staticmethod(lambda: "fixture-key"))
    assert provider().search("history", page=3, limit=6, field="subject", language="it", order="newest") == []
    params = calls[0]["params"]
    if provider is Google:
        assert params["q"] == "subject:history"
        assert params["startIndex"] == 12 and params["maxResults"] == 6
        assert params["langRestrict"] == "it" and params["orderBy"] == "newest"
    else:
        assert params["subject"] == "history" and params["q"] == "language:ita"
        assert params["page"] == 3 and params["limit"] == 6 and params["sort"] == "new"


def test_hardcover_browsing_passes_page_and_search_fields(monkeypatch):
    from cps.metadata_provider import hardcover
    calls = []
    def post(url, **options):
        calls.append(options)
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"data": {"search": {"results": {"hits": []}}}})
    monkeypatch.setattr(hardcover.requests, "post", post)
    assert Hardcover().search("space", token="fixture-token", page=2, limit=6, field="subject") == []
    variables = calls[0]["json"]["variables"]
    assert variables["page"] == 2 and variables["limit"] == 6
    assert variables["fields"] == "genres,moods,tags,description"
    assert "fixture-token" not in str(calls[0]["json"])


def test_catalog_details_uses_fixed_provider_endpoint_and_respects_disablement(monkeypatch):
    from cps import reader_catalogs, search_metadata
    calls = []
    user = SimpleNamespace(view_settings={})
    monkeypatch.setattr(search_metadata, "_get_global_provider_enabled_map", lambda: {})
    def get(url, **options):
        calls.append(url)
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"description": {"value": "A longer public description."}})
    monkeypatch.setattr(reader_catalogs.requests, "get", get)
    card = dict(kind="bibliography", title="Book", author="Author", provider="openlibrary", catalog_id="works/OL123W")
    found, status = reader_catalogs.details(user, card)
    assert status == "found" and found[0]["text"] == "A longer public description."
    assert calls == ["https://openlibrary.org/works/OL123W.json"]
    user.view_settings = {"metadata": {"openlibrary": False}}
    assert reader_catalogs.details(user, card) == ([], "disabled")
    assert len(calls) == 1

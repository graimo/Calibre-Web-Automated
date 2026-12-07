# SPDX-License-Identifier: GPL-3.0-or-later
from types import SimpleNamespace

import pytest

from cps import reader_catalogs, reader_tools, reading_assistant, search_metadata, zlibrary_catalog
from .test_reading_assistant import library, turn
from .test_reading_notebook import app_data

pytestmark = pytest.mark.unit


def record(title):
    return SimpleNamespace(title=title, authors=["A. Writer"], description="A synopsis.",
                           tags=["fiction"], languages=["English"], publishedDate="2026",
                           identifiers={"isbn": "example"})


@pytest.mark.parametrize("provider", reader_catalogs.PROVIDERS)
def test_reuses_configured_providers_without_request_context(monkeypatch, provider):
    calls = []
    user = SimpleNamespace(view_settings={}, locale="it", hardcover_token="private-token")
    monkeypatch.setattr(search_metadata, "_get_global_provider_enabled_map", lambda: {})

    def search(query, **options):
        calls.append((query, options))
        return [record("North"), record("North"), record("South"), record("East"), record("West")]

    fake = SimpleNamespace(**{reader_catalogs.PROVIDERS[provider]: lambda: SimpleNamespace(search=search)})
    monkeypatch.setattr(reader_catalogs, "import_module", lambda _: fake)
    cards, status = reader_catalogs.search(user, "fiction", provider)
    assert status == "found"
    assert [c["title"] for c in cards] == ["North", "South", "East"]
    assert all(c["kind"] == "bibliography" and "import_token" not in c for c in cards)
    assert "private-token" not in str(cards)
    assert calls == [("fiction", dict(locale="it", **({"token": "private-token"} if provider == "hardcover" else {})))]


@pytest.mark.parametrize("global_enabled,personal_enabled", [(False, True), (True, False)])
def test_disabled_catalog_is_not_called(monkeypatch, global_enabled, personal_enabled):
    user = SimpleNamespace(view_settings={"metadata": {"google": personal_enabled}})
    monkeypatch.setattr(search_metadata, "_get_global_provider_enabled_map", lambda: {"google": global_enabled})
    monkeypatch.setattr(reader_catalogs, "import_module", lambda _: pytest.fail("Disabled provider called"))
    assert reader_catalogs.search(user, "fiction", "google") == ([], "disabled")


def test_hardcover_worker_uses_explicit_token_without_mutating_shared_headers(monkeypatch):
    from cps.metadata_provider import hardcover

    headers = dict(hardcover.Hardcover.HEADERS)
    calls = []

    def post(*args, **options):
        calls.append(options["headers"])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": {"search": {"results": {}}}})

    monkeypatch.setattr(hardcover.requests, "post", post)
    provider = hardcover.Hardcover()
    assert provider.search("fiction", token="first-reader") == []
    assert provider.search("fiction", token="second-reader") == []
    assert [h["Authorization"] for h in calls] == ["Bearer first-reader", "Bearer second-reader"]
    assert hardcover.Hardcover.HEADERS == headers


def test_owned_suggestion_keeps_local_source_when_zlibrary_fails():
    from cps import reader_recommendations

    book = dict(title="North", author="A. Writer")
    local = dict(kind="book", title="North", authors="A. Writer")

    def unavailable(*args, **options):
        raise zlibrary_catalog.CatalogError("provider_unavailable", 502, "fixture")

    tools = SimpleNamespace(exact_title=lambda _: [local], external=unavailable)
    cards = []
    results = reader_recommendations.resolve(tools, [book], cards, True, "fixture", [])
    assert cards == [local] and results[0]["numbers"] == [1]
    assert results[0]["outcome"].startswith("In the CWA library.")
    assert "Try again later" in results[0]["outcome"]


def test_discovery_checks_every_work_on_zlibrary_even_when_owned(monkeypatch):
    books = [dict(kind="bibliography", title=t, author="A. Writer") for t in ("North", "South", "East")]
    monkeypatch.setattr(reader_catalogs, "search", lambda *args: ([dict(b) for b in books], "found"))
    calls = []

    def external(query, **options):
        calls.append((query, options))
        if query.startswith("North"):
            raise zlibrary_catalog.CatalogError("provider_unavailable", 502, "fixture")
        if query.startswith("South"):
            return [dict(kind="external", title="South", author="A. Writer", import_token="real-edition")]
        return []

    tools = SimpleNamespace(payload={"question": "fiction"}, user=SimpleNamespace(locale="en", default_language="all"),
                            external=external, exact_title=lambda _: pytest.fail("Must still search Z-Library"))
    hits, result = reading_assistant._invoke(
        tools, "search_books", {"query": "fiction", "provider": "google"}, {"search_books"}, [], [], True, {})
    assert [query for query, _ in calls] == ["North A. Writer", "South A. Writer", "East A. Writer"]
    assert hits[-1]["import_token"] == "real-edition"
    assert "Try again later" in result["books"][0]["outcome"]
    assert result["books"][1]["outcome"] == "Matching Z-Library editions."
    assert result["books"][2]["outcome"] == "No matching edition found."


def test_catalog_tool_cannot_send_private_terms_or_run_without_external_permission(monkeypatch):
    tools = SimpleNamespace(payload={"question": "Consigliami libri"})
    monkeypatch.setattr(reader_catalogs, "search", lambda *args: pytest.fail("Unapproved network call"))
    with pytest.raises(ValueError):
        reading_assistant._invoke(tools, "search_books", {"query": "private note"}, {"search_books"}, [], [], False, {})
    with pytest.raises(ValueError):
        reading_assistant._invoke(tools, "search_books", {"query": "libri"}, {"library"}, [], [], False, {})


def test_bedrock_offers_catalog_schema_only_when_external_sources_allowed(monkeypatch):
    from cps import reader_bedrock

    calls = []

    def model(*args, toolConfig):
        calls.append({s["toolSpec"]["name"]: s["toolSpec"] for s in toolConfig["tools"]})
        return [{"toolUse": {"name": "answer", "input": {"text": "Ready."}}}]

    monkeypatch.setattr(reader_bedrock, "_chat", model)
    packet = dict(question="fiction", focus={"tools": ["search_books"]}, history=[], evidence=[], lookups=[],
                  external=True, finish=False)
    reader_bedrock._step(None, "test", packet, 500)
    schema = calls[-1]["search_books"]["inputSchema"]["json"]
    assert schema["required"] == ["query"]
    assert schema["properties"]["provider"]["enum"] == ["openlibrary", "google", "hardcover"]
    packet["external"] = False
    reader_bedrock._step(None, "test", packet, 500)
    assert set(calls[-1]) == {"answer"}


def test_discovered_editions_reach_existing_tiles_without_recommendation_output(library, monkeypatch):
    from cps import notebook_semantic

    client, _, _ = library
    monkeypatch.setattr(reader_catalogs, "search", lambda *args: (
        [dict(kind="bibliography", title="North", author="A. Writer", provider="google")], "found"))
    queries = []

    def external(self, query, **options):
        queries.append(query)
        return [dict(kind="external", title="North", author="A. Writer", format="EPUB",
                     language="English", import_token="verified-token")]

    def infer(_, packet, __):
        if not packet["lookups"]:
            assert "search_books" in packet["focus"]["tools"]
            return dict(tool="search_books", arguments=dict(query="fiction", provider="google"))
        assert packet["lookups"][-1]["books"][0]["outcome"] == "Matching Z-Library editions."
        return dict(tool="answer", arguments=dict(text="North [1] [2].", recommendations=[]))

    monkeypatch.setattr(reader_tools.ReaderTools, "external", external)
    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    result = turn(client, "c", dict(question="Cerca libri fiction"))
    assert result["state"] == "ready"
    assert queries == ["North A. Writer"]
    assert result["catalog_results"][0]["import_token"] == "verified-token"
    assert result["sources"][0]["kind"] == "bibliography"


def test_shortlist_does_not_hide_other_verified_discovery_tiles(library, monkeypatch):
    from cps import notebook_semantic

    client, _, _ = library
    books = [dict(title=t, author="A. Writer") for t in ("North", "South")]
    monkeypatch.setattr(reader_catalogs, "search", lambda *args: (
        [dict(kind="bibliography", **b) for b in books], "found"))

    def external(self, query, *, work, **options):
        return [dict(kind="external", **work, format="EPUB", import_token="verified-" + work["title"])]

    def infer(_, packet, __):
        if not packet["lookups"]:
            return dict(tool="search_books", arguments=dict(query="fiction"))
        if "recommendation_results" not in packet["focus"]:
            return dict(tool="answer", arguments=dict(text="North.", recommendations=[books[0]]))
        return dict(tool="answer", arguments=dict(text="North [3].", recommendations=[]))

    monkeypatch.setattr(reader_tools.ReaderTools, "external", external)
    monkeypatch.setattr(notebook_semantic, "gateway_request", infer)
    result = turn(client, "d", dict(question="Consigliami libri fiction"))
    assert result["state"] == "ready"
    assert {c["title"] for c in result["catalog_results"]} == {"North", "South"}


def test_model_explores_three_catalogs_and_proposes_verified_zlibrary_edition(library, monkeypatch):
    """Exercise model tool schemas, provider adapters, edition checks and the final tile payload together."""
    import json
    from importlib import import_module
    from cps import reader_bedrock, ub

    client, state, _ = library
    state.get(ub.User, 1).hardcover_token = "reader-catalog-token"
    state.commit()
    monkeypatch.delenv("CWA_INFERENCE_TOKEN_FILE")
    monkeypatch.setenv("CWA_CHAT_MODEL", "fixture-model")
    monkeypatch.setenv("CWA_AWS_REGION", "fixture-region")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "fixture-inference-token")
    monkeypatch.setattr(reader_bedrock, "_client", lambda _: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(search_metadata, "_get_global_provider_enabled_map", lambda: {})
    catalog_calls, edition_queries, model_steps = [], [], []

    def provider_search(provider):
        def search(self, query, **options):
            catalog_calls.append((provider, query))
            if provider == "hardcover":
                assert options["token"] == "reader-catalog-token"
            return [] if provider == "google" else [record("North" if provider == "openlibrary" else "South")]
        return search

    for provider, name in reader_catalogs.PROVIDERS.items():
        cls = getattr(import_module("cps.metadata_provider." + provider), name)
        monkeypatch.setattr(cls, "search", provider_search(provider))

    def editions(query, **options):
        edition_queries.append(query)
        return {"books": [dict(title="South", author="A. Writer", format="EPUB", language="English")]
                if query.startswith("South") else []}

    def model(_, model, system, content, max_tokens, toolConfig):
        packet = json.loads(content)
        model_steps.append(packet)
        assert "reader-catalog-token" not in content
        assert "explore further" in system
        specs = {item["toolSpec"]["name"] for item in toolConfig["tools"]}
        count = len(packet["lookups"])
        if count < 3:
            assert "search_books" in specs and not packet["finish"]
            if count == 1:
                assert packet["lookups"][-1]["status"] == "empty_or_unavailable"
            if count == 2:
                assert packet["lookups"][-1]["books"][0]["outcome"] == "No matching edition found."
            provider = ("google", "openlibrary", "hardcover")[count]
            return [{"toolUse": {"name": "search_books", "input": {"query": "fiction", "provider": provider}}}]
        if "recommendation_results" not in packet["focus"]:
            assert packet["lookups"][-1]["books"][0]["outcome"] == "Matching Z-Library editions."
            return [{"toolUse": {"name": "answer", "input": {
                "text": "South è pertinente.", "recommendations": [dict(title="South", author="A. Writer")]}}}]
        assert packet["finish"] and specs == {"answer"}
        checked = packet["focus"]["recommendation_results"]
        assert len(checked) == 1 and checked[0]["title"] == "South" and checked[0]["numbers"] == [3]
        return [{"toolUse": {"name": "answer", "input": {"text": "Ti propongo South [3]."}}}]

    monkeypatch.setattr(zlibrary_catalog, "search", editions)
    monkeypatch.setattr(reader_bedrock, "_chat", model)
    result = turn(client, "e", dict(question="Consigliami libri fiction"))
    assert result["state"] == "ready"
    assert catalog_calls == [("google", "fiction"), ("openlibrary", "fiction"), ("hardcover", "fiction")]
    assert any(q.startswith("North") for q in edition_queries)
    assert any(q.startswith("South") for q in edition_queries)
    assert len(model_steps) == 5
    assert [c["title"] for c in result["catalog_results"]] == ["South"]
    assert result["catalog_groups"] == [dict(title="South", numbers=[3])]

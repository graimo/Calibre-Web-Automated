# SPDX-License-Identifier: GPL-3.0-or-later
# ruff: noqa: F811
"""Exercise the real Strands/Converse loop with scripted Bedrock responses, never live credentials."""
from copy import deepcopy
import json
import re
from types import SimpleNamespace

import pytest
from strands.models import BedrockModel

from cps import constants, ub, reader_agent, reader_catalogs, reader_tools, notebook_semantic
from .test_reading_assistant import library, turn  # noqa: F401
from .test_reading_notebook import app_data  # noqa: F401

pytestmark = pytest.mark.unit


def configure(monkeypatch, callback):
    monkeypatch.setenv("CWA_AGENT_RUNTIME", "strands")
    monkeypatch.delenv("CWA_INFERENCE_TOKEN_FILE", raising=False)
    monkeypatch.setenv("CWA_CHAT_MODEL", "fixture-model")
    monkeypatch.setenv("CWA_AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "fixture-only")
    requests = []

    def factory(*args):
        provider = BedrockModel(model_id="fixture-model", api_key="fixture-only", region_name="us-east-1",
                                streaming=False, max_tokens=8192)
        original = provider.client

        def converse(**request):
            requests.append(deepcopy(request))
            content = callback(request, len(requests))
            return dict(output={"message": {"role": "assistant", "content": content}},
                        stopReason="tool_use" if any("toolUse" in b for b in content) else "end_turn",
                        usage={"inputTokens": 20, "outputTokens": 10, "totalTokens": 30},
                        metrics={"latencyMs": 1})

        provider.client = SimpleNamespace(converse=converse, meta=original.meta, close=original.close)
        return provider

    monkeypatch.setattr(reader_agent, "model", factory)
    return requests


def call(name, args, number):
    return [{"toolUse": {"toolUseId": "call-" + str(number), "name": name, "input": args}}]


def last_result(request):
    return next(b["toolResult"] for b in reversed(request["messages"][-1]["content"]) if "toolResult" in b)


def test_native_exploration_pages_before_resolving_and_preserves_signed_messages(library, monkeypatch):
    client, _, _ = library
    searches, editions = [], []
    opaque = {"reasoningContent": {"reasoningText": {"text": "Internal reasoning", "signature": "unchanged-signature"}}}

    def catalog(user, query, provider, **options):
        searches.append((query, provider, options))
        name = "North" if options["page"] == 1 else "South"
        return [dict(kind="bibliography", title=name, author="A. Writer", provider=provider)], "found"

    def external(self, query, **options):
        editions.append(query)
        return [dict(kind="external", title="South", author="A. Writer", format="EPUB",
                     language="English", import_token="private-import-token")]

    def script(request, number):
        assert "private-import-token" not in json.dumps(reader_agent._encode(request))
        if number == 1:
            return [opaque, *call("load_skill", {"name": "discovery"}, number)]
        assert request["messages"][1]["content"][0] == opaque
        if number == 2:
            assert last_result(request)["toolUseId"] == "call-1"
            return call("search_books", dict(query="fiction", provider="openlibrary", page=1), number)
        if number == 3:
            assert editions == []
            return call("search_books", dict(query="fiction", provider="openlibrary", page=2), number)
        if number == 4:
            assert editions == []
            return call("prepare_recommendations", {"references": [2]}, number)
        assert editions == ["South A. Writer"]
        assert last_result(request)["toolUseId"] == "call-4"
        return call("submit_answer", {"text": "Ti propongo South [3].", "recommendations": [2]}, number)

    configure(monkeypatch, script)
    monkeypatch.setattr(reader_catalogs, "search", catalog)
    monkeypatch.setattr(reader_tools.ReaderTools, "external", external)
    result = turn(client, "1", {"question": "Consigliami libri fiction"})
    assert result["state"] == "ready", result
    assert [s[2]["page"] for s in searches] == [1, 2]
    assert result["catalog_results"][0]["import_token"] == "private-import-token"
    assert result["catalog_groups"] == [{"title": "South", "numbers": [3]}]
    assert "_agent_state" not in result and "Internal reasoning" not in json.dumps(result)


def test_unprepared_final_answer_gets_server_verification_and_revision(library, monkeypatch):
    client, _, _ = library
    events = []
    monkeypatch.setattr(reader_catalogs, "search", lambda *a, **kw: (
        [dict(kind="bibliography", title="North", author="A. Writer")], "found"))

    def external(self, *args, **kwargs):
        events.append("verified")
        return []

    def script(request, number):
        if number == 1:
            return call("load_skill", {"name": "discovery"}, number)
        if number == 2:
            return call("search_books", {"query": "fiction"}, number)
        if number == 3:
            return call("submit_answer", {"text": "Disponibile!", "recommendations": [1]}, number)
        assert events == ["verified"]
        data = last_result(request)["content"][0]["json"]
        assert data["revision_required"] and data["results"][0]["outcome"] == "No matching edition found."
        return call("submit_answer", {"text": "North esiste [1], ma non ho trovato l'edizione.", "recommendations": [1]}, number)

    configure(monkeypatch, script)
    monkeypatch.setattr(reader_tools.ReaderTools, "external", external)
    result = turn(client, "2", {"question": "Consigliami libri fiction"})
    assert result["state"] == "ready" and "Disponibile!" not in result["answer"]
    assert result["catalog_results"] == []


def test_followup_restores_native_tool_messages_without_exposing_them(library, monkeypatch):
    client, _, _ = library

    def script(request, number):
        if number == 1:
            return call("load_skill", {"name": "discussion"}, number)
        if number == 2:
            return call("book", {"book_id": 1}, number)
        if number == 3:
            return call("submit_answer", {"text": "Ocean [1].", "recommendations": []}, number)
        assert any(b.get("toolUse", {}).get("name") == "book" for m in request["messages"] for b in m["content"])
        assert any(b.get("toolResult", {}).get("toolUseId") == "call-2" for m in request["messages"] for b in m["content"])
        return call("submit_answer", {"text": "È Ocean [1].", "recommendations": []}, number)

    requests = configure(monkeypatch, script)
    result = turn(client, "3", {"question": "Descrivi Ocean", "sources": ["library"]})
    assert result["state"] == "ready", result
    result = turn(client, "4", {"question": "Come si intitola?", "sources": ["library"]})
    assert result["state"] == "ready", result
    assert len(requests) == 4
    assert "_agent_state" not in json.dumps(result) and "call-2" not in json.dumps(result)


def test_invalid_citation_is_repairable_native_tool_error(library, monkeypatch):
    client, _, _ = library

    def script(request, number):
        if number == 1:
            return call("submit_answer", {"text": "Citazione [99].", "recommendations": []}, number)
        assert "error" in last_result(request)["content"][0]["json"]
        return call("submit_answer", {"text": "Ciao.", "recommendations": []}, number)

    configure(monkeypatch, script)
    result = turn(client, "5", {"question": "Ciao"})
    assert result["state"] == "ready" and result["answer"] == "Ciao."


def test_disallowed_tools_and_raw_prose_cannot_bypass_final_validation(library, monkeypatch):
    client, _, _ = library

    def script(request, number):
        names = {t["toolSpec"]["name"] for t in request["toolConfig"]["tools"]}
        assert "search_books" not in names and "prepare_recommendations" not in names
        if number == 1:
            return [{"text": "An unchecked model reply."}]
        return call("submit_answer", {"text": "Risposta verificata.", "recommendations": []}, number)

    configure(monkeypatch, script)
    result = turn(client, "6", {"question": "Ciao", "sources": ["library"]})
    assert result["state"] == "ready" and result["answer"] == "Risposta verificata."


def test_clean_query_planning_never_receives_private_context(library, monkeypatch):
    client, _, _ = library
    queries = []
    monkeypatch.setattr(reader_tools.ReaderTools, "notes", lambda *a, **kw: (
        [dict(kind="note", title="Notebook", text="secret phrase")], {"status": "found"}))
    monkeypatch.setattr(reader_catalogs, "search", lambda user, query, *a, **kw: (queries.append(query) or [], "empty"))

    def script(request, number):
        names = {t["toolSpec"]["name"] for t in request["toolConfig"]["tools"]}
        if names == {"public_query"}:
            assert "secret phrase" not in json.dumps(request)
            return call("public_query", {"query": "fiction"}, number)
        if number == 1:
            return call("load_skill", {"name": "notes"}, number)
        if number == 2:
            return call("notes", {}, number)
        if number == 3:
            return call("load_skill", {"name": "discovery"}, number)
        if number == 4:
            return call("search_books", {"query": "secret phrase"}, number)
        return call("submit_answer", {"text": "Nessun risultato.", "recommendations": []}, number)

    configure(monkeypatch, script)
    result = turn(client, "7", {"question": "Cerca libri fiction e consulta le mie note", "sources": ["notes", "external"]})
    assert result["state"] == "ready", result
    assert queries == ["fiction"]


def test_native_state_byte_roundtrip():
    original = [{"role": "assistant", "content": [{"reasoningContent": {"redactedContent": b"\x00\xffopaque"}}]}]
    packed = json.loads(json.dumps(reader_agent._encode(original)))
    assert reader_agent._decode(packed) == original


def test_common_model_configuration_has_no_model_specific_tuning(monkeypatch):
    configs = []
    monkeypatch.setattr(reader_agent, "BedrockModel", lambda **kw: configs.append(kw) or object())
    monkeypatch.setattr(reader_bedrock := reader_agent.reader_bedrock, "has_api_key", lambda: True)
    monkeypatch.setattr(reader_bedrock, "region", lambda: "us-east-1")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "fixture")
    monkeypatch.delenv("CWA_CHAT_MODELS", raising=False)
    for name in ("amazon.ergo-1.0", "some-other-model"):
        monkeypatch.setattr(notebook_semantic, "chat_settings", lambda n=name: (n, 12345))
        reader_agent.model()
    first, second = configs
    assert first.pop("model_id") != second.pop("model_id")
    assert first.keys() == second.keys()
    assert first["max_tokens"] == second["max_tokens"] == 12345
    assert "additional_request_fields" not in first and "temperature" not in first


def test_default_and_rollback_runtime(monkeypatch):
    monkeypatch.delenv("CWA_INFERENCE_TOKEN_FILE", raising=False)
    monkeypatch.delenv("CWA_AGENT_RUNTIME", raising=False)
    assert reader_agent.enabled()
    monkeypatch.setenv("CWA_AGENT_RUNTIME", "legacy")
    assert not reader_agent.enabled()
    monkeypatch.setenv("CWA_AGENT_RUNTIME", "strands")
    monkeypatch.setenv("CWA_INFERENCE_TOKEN_FILE", "/legacy-transport")
    assert not reader_agent.enabled()


def test_admin_connection_test_exercises_native_tool_results(monkeypatch):
    def script(request, number):
        if number == 1:
            return call("library", {"query": "sample"}, number)
        proof = last_result(request)["content"][0]["json"]["proof"]
        return call("confirm_connection", {"proof": proof}, number)

    requests = configure(monkeypatch, script)
    assert reader_agent.test_connection("fixture-model", 8192) == {"model": "fixture-model"}
    assert len(requests) == 2


def test_native_history_is_discarded_when_book_access_is_revoked(library, monkeypatch):
    client, _, _ = library

    def script(request, number):
        if number == 1:
            return call("load_skill", {"name": "discussion"}, number)
        if number == 2:
            return call("book", {"book_id": 1}, number)
        if number == 3:
            return call("submit_answer", {"text": "Ocean [1].", "recommendations": []}, number)
        assert len(request["messages"]) == 1
        assert "Ocean [1]" not in json.dumps(request)
        return call("submit_answer", {"text": "Il contesto precedente non è disponibile.", "recommendations": []}, number)

    configure(monkeypatch, script)
    assert turn(client, "8", {"question": "Descrivi il libro", "sources": ["library"]})["state"] == "ready"
    monkeypatch.setattr(reader_tools.ReaderTools, "can_revisit", lambda self, editions: not editions)
    result = turn(client, "9", {"question": "Continua", "sources": ["library"]})
    assert result["state"] == "ready" and not result["sources"] and not result["previous_turns"]


def test_native_book_discussion_keeps_read_through_boundary(library, monkeypatch):
    from .test_reading_notebook import device
    client, _, _ = library
    sections = client.get("/kosync/assistant/book/1/sections?uuid=edition-1", headers=device(1)).json

    def script(request, number):
        assert "Secret ending" not in json.dumps(request)
        if number == 1:
            names = {t["toolSpec"]["name"] for t in request["toolConfig"]["tools"]}
            assert names == {"load_skill", "submit_answer", "passages", "expand_passage"}
            return call("load_skill", {"name": "discussion"}, number)
        if number == 2:
            return call("passages", {}, number)
        evidence = last_result(request)["content"][0]["json"]["evidence"]
        assert evidence[0]["text"] == "A storm arrives."
        return call("submit_answer", {"text": "Arriva una tempesta [2].", "recommendations": []}, number)

    configure(monkeypatch, script)
    result = turn(client, "a", dict(question="Cosa succede?", sources=["library"], book_only=True,
                                     book_id=1, uuid="edition-1", through=1, edition=sections["edition"]))
    assert result["state"] == "ready", result
    assert result["sources"][0]["text"] == "A storm arrives."


def test_native_sql_uses_authorized_snapshot(library, monkeypatch):
    client, _, _ = library

    def script(request, number):
        if number == 1:
            return call("load_skill", {"name": "statistics"}, number)
        if number == 2:
            return call("query_data", {"sql": "SELECT title FROM books ORDER BY id"}, number)
        data = last_result(request)["content"][0]["json"]
        assert "Other reader only" not in json.dumps(data)
        assert [row for e in data["evidence"] for row in e["rows"]] == [["Ocean"], ["Tides"]]
        return call("submit_answer", {"text": "Due libri [1].", "recommendations": []}, number)

    configure(monkeypatch, script)
    result = turn(client, "b", {"question": "Quali libri ho?", "sources": ["library"]})
    assert result["state"] == "ready", result


def test_agent_loop_budget_stops_repeated_tools(library, monkeypatch):
    client, _, _ = library
    requests = configure(monkeypatch, lambda request, number: call("load_skill", {"name": "discussion"}, number))
    result = turn(client, "c", {"question": "Ciao", "sources": ["library"]})
    assert result["state"] == "failed" and result["error_code"] == "lookup_limit"
    assert len(requests) == 14


def test_lookup_budget_reserves_verification_and_final_answer(library, monkeypatch):
    client, _, _ = library
    searches, editions = [], []

    def search(*args, **kwargs):
        searches.append(kwargs)
        return [dict(kind="bibliography", title="North", author="A. Writer")], "found"

    def external(self, query, **kwargs):
        editions.append(query)
        return [dict(kind="external", title="North", author="A. Writer", format="EPUB",
                     language="English", import_token="private-import-token")]

    def script(request, number):
        if number == 1:
            return call("load_skill", {"name": "discovery"}, number)
        if number <= 10:
            return call("search_books", {"query": "fiction", "page": number - 1}, number)
        if number == 11:
            result = last_result(request)["content"][0]["json"]
            assert result["finish_required"] is True
            assert result["agent_budget"]["model_calls_remaining"] == 4
            return call("prepare_recommendations", {"references": [1]}, number)
        assert last_result(request)["content"][0]["json"]["agent_budget"]["finish_required"] is True
        return call("submit_answer", {"text": "Ti propongo North [2].", "recommendations": [1]}, number)

    requests = configure(monkeypatch, script)
    monkeypatch.setattr(reader_catalogs, "search", search)
    monkeypatch.setattr(reader_tools.ReaderTools, "external", external)
    result = turn(client, "e", {"question": "Consigliami fiction"})
    assert result["state"] == "ready", result
    assert len(searches) == 8 and len(requests) == 12
    assert editions == ["North A. Writer"]
    assert result["catalog_results"][0]["title"] == "North"


@pytest.mark.parametrize("maximum", [20, 0])
@pytest.mark.parametrize("source", ["environment", "ui"])
def test_model_and_tool_limits_can_be_raised_or_disabled(library, monkeypatch, maximum, source):
    client, _, _ = library
    monkeypatch.setenv("CWA_AGENT_MAX_MODEL_CALLS", str(maximum))
    monkeypatch.setenv("CWA_AGENT_MAX_TOOL_CALLS", str(maximum))
    monkeypatch.setenv("CWA_AGENT_RESERVE_MODEL_CALLS", "0")
    monkeypatch.setenv("CWA_AGENT_RESERVE_TOOL_CALLS", "0")
    if source == "ui":
        notebook_semantic.save_agent_limits(dict(max_model_calls=maximum, max_tool_calls=maximum,
                                                reserve_model_calls=0, reserve_tool_calls=0))
        monkeypatch.setenv("CWA_AGENT_MAX_MODEL_CALLS", "2")
        monkeypatch.setenv("CWA_AGENT_MAX_TOOL_CALLS", "2")

    def script(request, number):
        if number > 1:
            budget = last_result(request)["content"][0]["json"]["agent_budget"]
            assert budget["finish_required"] is False
            assert budget["model_calls_remaining"] == (maximum - number + 1 if maximum else None)
        if number < 18:
            return call("load_skill", {"name": "discussion"}, number)
        return call("submit_answer", {"text": "Quale periodo storico ti interessa?", "recommendations": []}, number)

    requests = configure(monkeypatch, script)
    result = turn(client, "f", {"question": "Ciao", "sources": ["library"]})
    assert result["state"] == "ready", result
    assert len(requests) == 18


@pytest.mark.parametrize("setting", ["CWA_AGENT_MAX_MODEL_CALLS", "CWA_AGENT_MAX_TOOL_CALLS"])
def test_configured_call_limits_are_enforced(library, monkeypatch, setting):
    client, _, _ = library
    monkeypatch.setenv(setting, "3")
    monkeypatch.setenv("CWA_AGENT_RESERVE_MODEL_CALLS", "0")
    monkeypatch.setenv("CWA_AGENT_RESERVE_TOOL_CALLS", "0")
    requests = configure(monkeypatch, lambda request, number: call("load_skill", {"name": "discussion"}, number))
    result = turn(client, "a", {"question": "Ciao", "sources": ["library"]})
    assert result["state"] == "failed" and result["error_code"] == "lookup_limit"
    assert len(requests) <= 4


def test_tool_diagnostics_distinguish_repeated_and_rejected_lookups():
    runtime = object.__new__(reader_agent.Runtime)
    runtime.tool_outcomes = {}
    for data, status, expected in [({"repeated": True}, "success", "repeated"),
                                   ({"error": "private text"}, "error", "error"),
                                   ({"load_skill_first": ["notes"]}, "success", "load_skill_first"),
                                   ({"status": "private text"}, "success", "other")]:
        assert runtime.record_tool("search_books", status, data) == expected
    assert "private text" not in json.dumps(runtime.tool_outcomes)


def test_admin_edits_persistent_call_limits_without_inference(app_data, monkeypatch):
    client, state = app_data
    state.get(ub.User, 1).role = constants.ROLE_ADMIN
    state.commit()
    monkeypatch.setenv("CWA_AGENT_RUNTIME", "strands")
    monkeypatch.delenv("CWA_INFERENCE_TOKEN_FILE", raising=False)
    monkeypatch.setenv("CWA_AGENT_MAX_MODEL_CALLS", "99")
    monkeypatch.setattr(notebook_semantic, "bedrock_configured", lambda: False)
    notebook_semantic.save_chat_model("saved-model", 1234)
    path, admin = "/reading-assistant/settings", {"X-Test-User": "1"}
    page = client.get(path, headers=admin).text
    csrf_key = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
    assert 'name="max_model_calls"' in page
    form = dict(action="save_agent_limits", csrf_token=csrf_key, max_model_calls="40",
                max_tool_calls="80", reserve_model_calls="0", reserve_tool_calls="0")
    assert client.post(path, headers={"X-Test-User": "2"}, data=form).status_code == 403
    assert client.post(path, headers=admin, data={**form, "csrf_token": ""}).status_code == 400
    for invalid in ("-1", "1.5", "", "2147483648"):
        reply = client.post(path, headers=admin, data={**form, "max_model_calls": invalid})
        assert reply.status_code == 400 and "Enter a whole number" in reply.text
        assert reader_agent.call_limits()["max_model_calls"] == 99
    assert client.post(path, headers=admin, data=form).status_code == 303
    assert reader_agent.call_limits() == dict(max_model_calls=40, max_tool_calls=80,
                                             reserve_model_calls=0, reserve_tool_calls=0)
    page = client.get(path, headers=admin).text
    assert 'value="40"' in page and 'value="80"' in page
    assert notebook_semantic.chat_settings() == ("saved-model", 1234)
    notebook_semantic.save_chat_model("replacement-model", 5678)
    assert reader_agent.call_limits()["max_model_calls"] == 40
    assert client.post(path, headers=admin, data=dict(action="reset_agent_limits", csrf_token=csrf_key)).status_code == 303
    assert reader_agent.call_limits()["max_model_calls"] == 99
    assert notebook_semantic.chat_settings() == ("replacement-model", 5678)


def test_provider_errors_are_sanitized_through_sdk_wrappers(library, monkeypatch, caplog):
    from botocore.exceptions import ClientError
    client, _, _ = library

    def script(request, number):
        raise ClientError({"Error": {"Code": "ValidationException", "Message": "secret provider request"}}, "Converse")

    configure(monkeypatch, script)
    result = turn(client, "d", {"question": "Ciao"})
    assert result["state"] == "failed" and result["error_code"] == "model_request"
    assert "secret provider request" not in caplog.text + json.dumps(result)


def test_parallel_preparation_and_submission_requires_reading_verification(library, monkeypatch):
    client, _, _ = library
    monkeypatch.setattr(reader_catalogs, "search", lambda *a, **kw: (
        [dict(kind="bibliography", title="North", author="A. Writer")], "found"))
    queries = []
    monkeypatch.setattr(reader_tools.ReaderTools, "external", lambda self, query, **kw: queries.append(query) or [])

    def script(request, number):
        if number == 1:
            return call("load_skill", {"name": "discovery"}, number)
        if number == 2:
            return call("search_books", {"query": "fiction"}, number)
        if number == 3:
            return [*call("prepare_recommendations", {"references": [1]}, "3a"),
                    *call("submit_answer", {"text": "Disponibile!", "recommendations": [1]}, "3b")]
        assert last_result(request)["content"][0]["json"]["revision_required"]
        return call("submit_answer", {"text": "Non ho trovato un'edizione di North [1].", "recommendations": [1]}, number)

    configure(monkeypatch, script)
    result = turn(client, "e", {"question": "Consigliami libri fiction"})
    assert result["state"] == "ready" and "Disponibile!" not in result["answer"]
    assert queries == ["North A. Writer"]


def test_native_recommendation_preserves_alternate_edition_picker(library, monkeypatch):
    client, _, _ = library
    monkeypatch.setattr(reader_catalogs, "search", lambda *a, **kw: (
        [dict(kind="bibliography", title="North", author="A. Writer")], "found"))
    monkeypatch.setattr(reader_tools.ReaderTools, "external", lambda self, *a, **kw: [
        dict(kind="external", title="North", author="A. Writer", format=fmt, language="English",
             import_token="edition-" + fmt) for fmt in ("EPUB", "MOBI", "AZW3", "PDF")])

    def script(request, number):
        if number == 1:
            return call("load_skill", {"name": "discovery"}, number)
        if number == 2:
            return call("search_books", {"query": "fiction"}, number)
        if number == 3:
            return call("prepare_recommendations", {"references": [1]}, number)
        return call("submit_answer", {"text": "North [2].", "recommendations": [1]}, number)

    configure(monkeypatch, script)
    result = turn(client, "f", {"question": "Consigliami libri fiction"})
    assert result["state"] == "ready", result
    assert {c["format"] for c in result["catalog_results"]} == {"EPUB", "MOBI", "AZW3", "PDF"}
    assert set(result["catalog_groups"][0]["numbers"]) == {2, 3, 4, 5}

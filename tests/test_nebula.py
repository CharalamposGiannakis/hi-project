import json
import os
from hashlib import sha256

import httpx
import pytest

from hi_scenario import nebula
from hi_scenario.model import Scenario
from hi_scenario.vocabulary import export_vocabulary


KEY = "test-nebula-credential"
DESCRIPTION = {
    "full_description": "  A human and AI work together.\nTask types are undecided.  ",
    "use_case": "Research collaboration",
    "additional_notes": "Ébauche.",
}


@pytest.fixture
def stub_nebula(monkeypatch, tmp_path):
    """Exercise the real HTTP client request and response handling without using the network."""
    client = httpx.Client
    monkeypatch.setattr(nebula, "_LOCAL_CONFIG", tmp_path / ".env.nebula")
    monkeypatch.setenv("NEBULA_API_KEY", KEY)
    monkeypatch.delenv("NEBULA_MODEL", raising=False)

    def install(handler):
        requests = []

        def intercept(request):
            requests.append(request)
            return handler(request)

        def connect(**options):
            return client(transport=httpx.MockTransport(intercept), **options)

        monkeypatch.setattr(nebula.httpx, "Client", connect)
        return requests

    return install


def completion(content, finish_reason="stop"):
    return httpx.Response(200, json={"choices": [{
        "finish_reason": finish_reason, "message": {"content": content},
    }]})


def test_request_includes_exact_answers_canonical_schema_and_all_hint_concepts(stub_nebula):
    result = {"scenario": {"tasks": []}, "diagnostics": []}
    requests = stub_nebula(lambda _: completion(json.dumps(result)))

    assert nebula.request_interpretation(DESCRIPTION) == ("FAST.gpt-oss:120b", result)
    (request,) = requests
    assert request.method == "POST"
    assert str(request.url) == "https://nebula.cs.vu.nl/api/chat/completions"
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    payload = json.loads(request.content)
    assert payload["model"] == "FAST.gpt-oss:120b"
    assert payload["temperature"] == 0
    system, user = payload["messages"]
    assert (system["role"], user["role"]) == ("system", "user")
    assert nebula.system_prompt_sha256() == sha256(system["content"].encode("utf-8")).hexdigest()
    assert json.loads(user["content"]) == DESCRIPTION
    assert KEY not in system["content"] and KEY not in user["content"]
    instructions, _, schemas = system["content"].partition("Complete canonical Scenario JSON schema:\n")
    schema_text, _, hint_text = schemas.partition(
        "\n\nComplete approved HINT vocabulary (IDs, labels, and source definitions by category):\n"
    )
    assert json.loads(schema_text) == Scenario.model_json_schema()
    vocabulary_json, _, draft_check = hint_text.partition("\n\nFinal draft check:\n")
    vocabulary = json.loads(vocabulary_json)
    assert vocabulary == json.loads(export_vocabulary())
    assert len(vocabulary) == 16
    assert sum(map(len, vocabulary.values())) == 215
    assert "formal assignment alone" in instructions
    assert "full_description field" in instructions
    assert "refer to the same scenario" in instructions
    assert "goal.required_tasks" in instructions
    assert "unsupported_relationship" in instructions
    assert "A single named agent is enough to return a draft" in instructions
    assert "Inventory before classification" in instructions
    assert "omit that field and keep the record" in instructions
    assert "Every explicitly required task also appears in goal.required_tasks" in draft_check
    assert 'suggested "term" and its HINT "category"' in instructions
    assert "Missing IDs need no diagnostic" in instructions


def test_configured_model_and_fenced_json(stub_nebula, monkeypatch):
    monkeypatch.setenv("NEBULA_MODEL", "custom-model")
    requests = stub_nebula(lambda _: completion('```json\n{"scenario": null, "diagnostics": []}\n```'))
    assert nebula.request_interpretation(DESCRIPTION) == ("custom-model", {"scenario": None, "diagnostics": []})
    assert json.loads(requests[0].content)["model"] == "custom-model"


def test_local_file_supplies_unset_settings_without_changing_the_environment(stub_nebula, monkeypatch):
    monkeypatch.delenv("NEBULA_API_KEY")
    config = (
        "# Local Nebula settings\n"
        f"  export NEBULA_API_KEY = '{KEY}' # operator note\n"
        "NEBULA_MODEL=\"local-model\"\n"
        "UNRELATED_SETTING=ignore-me\n"
        "NEBULA_MODEL='unterminated\n"
    )
    nebula._LOCAL_CONFIG.write_text(config, encoding="utf-8-sig")
    monkeypatch.delenv("UNRELATED_SETTING", raising=False)
    requests = stub_nebula(lambda _: completion("{}"))

    assert nebula.request_interpretation(DESCRIPTION) == ("local-model", {})
    assert requests[0].headers["Authorization"] == f"Bearer {KEY}"
    assert "NEBULA_API_KEY" not in os.environ
    assert "NEBULA_MODEL" not in os.environ
    assert "UNRELATED_SETTING" not in os.environ

    nebula._LOCAL_CONFIG.write_text(config + "NEBULA_API_KEY= # temporarily disabled\n", encoding="utf-8-sig")
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION)
    assert error.value.status_code == 503
    assert len(requests) == 1


def test_each_explicit_environment_value_has_priority_over_the_file(stub_nebula, monkeypatch):
    nebula._LOCAL_CONFIG.write_text("NEBULA_API_KEY=file-key\nNEBULA_MODEL=file-model\n", encoding="utf-8")
    requests = stub_nebula(lambda _: completion("{}"))

    assert nebula.request_interpretation(DESCRIPTION) == ("file-model", {})
    assert requests[0].headers["Authorization"] == f"Bearer {KEY}"
    monkeypatch.delenv("NEBULA_API_KEY")
    monkeypatch.setenv("NEBULA_MODEL", "model-from-env")
    assert nebula.request_interpretation(DESCRIPTION) == ("model-from-env", {})
    assert requests[1].headers["Authorization"] == "Bearer file-key"

    monkeypatch.setenv("NEBULA_MODEL", "")
    assert nebula.request_interpretation(DESCRIPTION) == (nebula.DEFAULT_MODEL, {})
    monkeypatch.setenv("NEBULA_API_KEY", "")
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION)
    assert error.value.status_code == 503
    assert len(requests) == 3


@pytest.mark.parametrize("contents", [b'NEBULA_API_KEY="unterminated\n', b'\xff', None])
def test_unreadable_or_malformed_local_file_is_safely_ignored(stub_nebula, monkeypatch, contents):
    monkeypatch.delenv("NEBULA_API_KEY")
    if contents is None:
        nebula._LOCAL_CONFIG.mkdir()
    else:
        nebula._LOCAL_CONFIG.write_bytes(contents)
    requests = stub_nebula(lambda _: pytest.fail("Unconfigured interpretation must not contact Nebula"))

    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION)
    assert error.value.status_code == 503
    assert requests == []


def test_missing_key_keeps_backend_usable_and_does_not_send_a_request(stub_nebula, monkeypatch):
    monkeypatch.delenv("NEBULA_API_KEY")
    requests = stub_nebula(lambda _: pytest.fail("Unconfigured interpretation must not contact Nebula"))
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION)
    assert error.value.status_code == 503
    assert requests == []


@pytest.mark.parametrize("status", [302, 401, 403, 429, 500])
def test_provider_errors_do_not_expose_raw_response_or_follow_redirects(stub_nebula, status):
    requests = stub_nebula(lambda _: httpx.Response(
        status, text=f"Provider debug output with {KEY}", headers={"Location": "https://example.invalid/"},
    ))
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION)
    assert error.value.status_code == 502
    assert KEY not in str(error.value)
    assert "Provider debug output" not in str(error.value)
    assert len(requests) == 1


@pytest.mark.parametrize(("failure", "status"), [(httpx.ConnectError, 502), (httpx.ReadTimeout, 504)])
def test_provider_transport_failure_has_a_safe_message(stub_nebula, failure, status):
    def fail(_):
        raise failure(f"Provider debug output with {KEY}")

    stub_nebula(fail)
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION)
    assert error.value.status_code == status
    assert KEY not in str(error.value)


@pytest.mark.parametrize("response", [
    httpx.Response(200, text="not an API response"),
    httpx.Response(200, json={"choices": []}),
    completion(None),
    completion("Provider text before a JSON object: {}"),
    completion('{"value": NaN}'),
    completion('{"scenario": null, "diagnostics": []}', finish_reason="length"),
])
def test_malformed_outputs_and_truncated_completions_are_rejected(stub_nebula, response):
    stub_nebula(lambda _: response)
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION)
    assert error.value.status_code == 502


def test_evaluation_provider_is_opt_in_and_does_not_change_production_client(stub_nebula, monkeypatch):
    monkeypatch.setenv("HI_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai-key")
    monkeypatch.setenv("OPENAI_MODEL", "test-openai-model")
    raw = {"scenario": None, "diagnostics": []}
    requests = stub_nebula(lambda _: httpx.Response(200, headers={"X-Request-ID": "req_known"}, json={
        "id": "chatcmpl-known",
        "model": "reported-model",
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "other": False},
        "choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(raw), "reasoning": f"Private provider detail {KEY}",
        }}],
    }))
    events = []

    assert nebula.request_inference(DESCRIPTION, observe=events.append) == nebula.InferenceResult(
        "openai", "test-openai-model", raw, "reported-model",
    )
    assert nebula.request_interpretation(DESCRIPTION) == (nebula.DEFAULT_MODEL, raw)
    evaluation_request, production_request = requests
    assert str(evaluation_request.url) == nebula.OPENAI_ENDPOINT
    assert evaluation_request.headers["Authorization"] == "Bearer synthetic-openai-key"
    payload = json.loads(evaluation_request.content)
    assert payload["store"] is False
    assert "temperature" not in payload
    assert payload["messages"][0]["role"] == "developer"
    assert payload["messages"][0]["content"] == json.loads(production_request.content)["messages"][0]["content"]
    assert str(production_request.url) == nebula.ENDPOINT
    assert production_request.headers["Authorization"] == f"Bearer {KEY}"
    (event,) = events
    assert event["provider"] == "openai"
    assert event["requested_model"] == "test-openai-model"
    assert event["reported_model"] == "reported-model"
    assert event["prompt_version"] == "1a.2-v9"
    assert event["prompt_sha256"] == nebula.system_prompt_sha256()
    assert event["request_options"] == {"instruction_role": "developer", "store": False}
    assert event["request_id"] == "req_known"
    assert event["completion_id"] == "chatcmpl-known"
    assert event["usage"] == {"prompt_tokens": 10, "completion_tokens": 2}
    assert event["elapsed_ms"] >= 0
    assert event["reasoning_present"] is True
    assert KEY not in json.dumps(event)
    assert "Private provider detail" not in json.dumps(event)


@pytest.mark.parametrize(("response", "reason"), [
    (completion("unreadable"), "unreadable_response"),
    (completion("{}", finish_reason="length"), "incomplete_response"),
    (httpx.Response(429, headers={"X-Request-ID": "req_" + KEY}, json={
        "model": KEY, "error": {"code": "rate_limit_exceeded", "message": f"Private detail {KEY}"},
    }), "provider_failure"),
])
def test_evaluation_preserves_safe_metadata_on_failures(stub_nebula, monkeypatch, response, reason):
    monkeypatch.delenv("HI_LLM_PROVIDER", raising=False)
    requests = stub_nebula(lambda _: response)
    events = []

    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_inference(DESCRIPTION, observe=events.append)

    assert error.value.reason == reason
    assert error.value.provider == "nebula"
    (request,) = requests
    assert str(request.url) == nebula.ENDPOINT
    (event,) = events
    assert event["provider"] == "nebula"
    assert event["request_options"] == {"instruction_role": "system", "temperature": 0}
    assert event["http_status"] == response.status_code
    if reason == "provider_failure":
        assert event["provider_error"] == "rate_limit_exceeded"
        assert event["reported_model"] is None
        assert event["request_id"] is None
    assert KEY not in str(error.value) + json.dumps(event)


@pytest.mark.parametrize(("selection", "provider"), [("openai", "openai"), ("nebula", "nebula"), ("unknown", None)])
def test_evaluation_configuration_failure_identifies_only_valid_provider(stub_nebula, monkeypatch, selection, provider):
    monkeypatch.setenv("HI_LLM_PROVIDER", selection)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("NEBULA_API_KEY")
    requests = stub_nebula(lambda _: pytest.fail("Invalid configuration must not send requests"))
    events = []

    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_inference(DESCRIPTION, observe=events.append)

    assert error.value.status_code == 503
    assert error.value.provider == provider
    assert error.value.reason == "provider_failure"
    assert requests == events == []

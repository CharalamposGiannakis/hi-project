import json
import os
from hashlib import sha256

import httpx
import pytest

from hi_scenario import nebula
from hi_scenario.model import Scenario
from hi_scenario.vocabulary import export_vocabulary


KEY = "test-nebula-credential"
OPENAI_KEY = "test-openai-credential"
OPENAI_MODEL = "gpt-5.4-mini"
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
    monkeypatch.delenv("HI_LLM_PROVIDER", raising=False)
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


def test_request_includes_exact_answers_canonical_schema_and_all_hint_concepts(stub_nebula, monkeypatch):
    result = {"scenario": {"tasks": []}, "diagnostics": []}
    requests = stub_nebula(lambda _: completion(json.dumps(result)))
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
    monkeypatch.setenv("OPENAI_MODEL", OPENAI_MODEL)

    assert nebula.request_interpretation(DESCRIPTION) == nebula.InferenceResult("nebula", "FAST.gpt-oss:120b", result)
    (request,) = requests
    assert request.method == "POST"
    assert str(request.url) == "https://try.nebula.cs.vu.nl/api/chat/completions"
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
    assert nebula.request_interpretation(DESCRIPTION) == nebula.InferenceResult(
        "nebula", "custom-model", {"scenario": None, "diagnostics": []},
    )
    assert json.loads(requests[0].content)["model"] == "custom-model"


def test_observer_receives_only_inference_metadata(stub_nebula):
    result = {"scenario": {"use_case": {"name": "Private model output"}}, "diagnostics": []}
    stub_nebula(lambda _: httpx.Response(200, headers={
        "X-Request-ID": "req_0123456789", "X-Debug": KEY,
    }, json={
        "id": "chatcmpl_0123456789",
        "model": "deployed-model:8b",
        "usage": {
            "prompt_tokens": 10400, "completion_tokens": 127, "total_tokens": 10527,
            "prompt_tokens_details": {"cached_tokens": 512, "debug": KEY},
            "completion_tokens_details": {"reasoning_tokens": 63, "cached_tokens": -1},
        },
        "choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(result), "reasoning": f"Private reasoning {KEY}",
        }}],
    }))

    events = []
    assert nebula.request_interpretation(DESCRIPTION, observe=events.append) == nebula.InferenceResult(
        "nebula", nebula.DEFAULT_MODEL, result, "deployed-model:8b",
    )
    (event,) = events
    assert event == {
        "provider": "nebula",
        "requested_model": nebula.DEFAULT_MODEL, "reported_model": "deployed-model:8b",
        "prompt_version": nebula.PROMPT_VERSION, "prompt_sha256": nebula.system_prompt_sha256(),
        "system_utf8_bytes": len(nebula._system_prompt().encode("utf-8")),
        "user_utf8_bytes": len(json.dumps(DESCRIPTION, ensure_ascii=False).encode("utf-8")),
        "request_options": {"instruction_role": "system", "temperature": 0},
        "elapsed_ms": event["elapsed_ms"], "http_status": 200, "response_media_type": "application/json",
        "completion_id": "chatcmpl_0123456789", "request_id": "req_0123456789", "finish_reason": "stop",
        "provider_error": None, "reasoning_present": True, "refusal_present": False,
        "usage": {"prompt_tokens": 10400, "completion_tokens": 127, "total_tokens": 10527,
                  "prompt_tokens_details": {"cached_tokens": 512},
                  "completion_tokens_details": {"reasoning_tokens": 63}},
    }
    assert event["elapsed_ms"] >= 0


def test_observer_withholds_version_for_a_different_prompt(stub_nebula, monkeypatch):
    build_payload = nebula._payload
    alternate_prompt = "Alternate probe prompt"

    def alternate_payload(*args, **kwargs):
        payload = build_payload(*args, **kwargs)
        payload["messages"][0]["content"] = alternate_prompt
        return payload

    monkeypatch.setattr(nebula, "_payload", alternate_payload)
    stub_nebula(lambda _: completion("{}"))
    events = []
    nebula.request_interpretation(DESCRIPTION, observe=events.append)
    (event,) = events
    assert event["prompt_version"] is None
    assert event["prompt_sha256"] == sha256(alternate_prompt.encode("utf-8")).hexdigest()


def test_openai_reuses_exact_prompt_parser_and_observer(stub_nebula, monkeypatch):
    monkeypatch.setenv("HI_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
    monkeypatch.setenv("OPENAI_MODEL", OPENAI_MODEL)
    reported_model = "gpt-5.4-mini-2026-03-17"
    raw = {"scenario": {"agents": [{"name": "Mira", "kind": "human"}]}, "diagnostics": []}
    usage = {"prompt_tokens": 10400, "completion_tokens_details": {"reasoning_tokens": 63}}
    requests = stub_nebula(lambda _: httpx.Response(200, json={
        "model": reported_model, "usage": usage, "choices": [{
            "finish_reason": "stop", "message": {"content": f"```json\n{json.dumps(raw)}\n```"},
        }],
    }))

    events = []
    assert nebula.request_interpretation(DESCRIPTION, observe=events.append) == nebula.InferenceResult(
        "openai", OPENAI_MODEL, raw, reported_model,
    )
    (request,) = requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.openai.com/v1/chat/completions"
    assert request.headers["Authorization"] == f"Bearer {OPENAI_KEY}"
    assert json.loads(request.content) == {
        "model": OPENAI_MODEL, "store": False, "messages": [
            {"role": "developer", "content": nebula._system_prompt()},
            {"role": "user", "content": json.dumps(DESCRIPTION, ensure_ascii=False)},
        ],
    }
    assert nebula.PROMPT_VERSION == "1a.2-v9"
    (event,) = events
    assert event["provider"] == "openai"
    assert event["requested_model"] == OPENAI_MODEL and event["reported_model"] == reported_model
    assert event["finish_reason"] == "stop" and event["usage"] == usage
    assert event["prompt_version"] == nebula.PROMPT_VERSION
    assert event["prompt_sha256"] == nebula.system_prompt_sha256()
    assert event["request_options"] == {"instruction_role": "developer", "store": False}
    assert all(secret not in json.dumps(event) for secret in (KEY, OPENAI_KEY))


@pytest.mark.parametrize(("provider", "key", "model"), [
    ("openai", "", OPENAI_MODEL),
    ("openai", OPENAI_KEY, ""),
    ("openai", OPENAI_KEY, OPENAI_KEY),
    ("unknown", OPENAI_KEY, OPENAI_MODEL),
])
def test_invalid_provider_configuration_sends_no_request(stub_nebula, monkeypatch, provider, key, model):
    monkeypatch.setenv("HI_LLM_PROVIDER", provider)
    monkeypatch.setenv("OPENAI_API_KEY", key)
    monkeypatch.setenv("OPENAI_MODEL", model)
    requests = stub_nebula(lambda _: pytest.fail("Invalid configuration must not send a request"))
    events = []

    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION, observe=events.append)

    assert error.value.status_code == 503
    assert error.value.provider == ("openai" if provider == "openai" else None)
    assert error.value.reason == "provider_failure"
    assert OPENAI_KEY not in str(error.value)
    assert requests == events == []


def test_openai_error_is_safe_and_does_not_fall_back(stub_nebula, monkeypatch):
    monkeypatch.setenv("HI_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
    monkeypatch.setenv("OPENAI_MODEL", OPENAI_MODEL)
    requests = stub_nebula(lambda _: httpx.Response(429, json={
        "error": {"code": "rate_limit_exceeded", "message": f"Private provider detail {OPENAI_KEY}"},
    }))

    events = []
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION, observe=events.append)

    assert error.value.status_code == 502 and "OpenAI" in str(error.value)
    assert error.value.provider == "openai"
    assert error.value.reason == "provider_failure"
    (request,) = requests
    assert str(request.url) == nebula.OPENAI_ENDPOINT
    (event,) = events
    assert event["provider"] == "openai" and event["provider_error"] == "rate_limit_exceeded"
    assert OPENAI_KEY not in str(error.value) + json.dumps(event)


def test_observer_keeps_safe_status_when_provider_fails(stub_nebula):
    stub_nebula(lambda _: httpx.Response(400, headers={"X-Request-ID": "req_" + KEY}, json={
        "model": KEY, "error": {"code": "context_length_exceeded", "message": f"Private error {KEY}"},
    }))
    events = []
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION, observe=events.append)

    assert error.value.status_code == 502
    assert error.value.provider == "nebula"
    assert error.value.reason == "provider_failure"
    (event,) = events
    assert event["http_status"] == 400
    assert event["provider_error"] == "context_length_exceeded"
    assert event["reported_model"] is None and event["request_id"] is None
    assert KEY not in json.dumps(event)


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

    assert nebula.request_interpretation(DESCRIPTION) == nebula.InferenceResult("nebula", "local-model", {})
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

    assert nebula.request_interpretation(DESCRIPTION) == nebula.InferenceResult("nebula", "file-model", {})
    assert requests[0].headers["Authorization"] == f"Bearer {KEY}"
    monkeypatch.delenv("NEBULA_API_KEY")
    monkeypatch.setenv("NEBULA_MODEL", "model-from-env")
    assert nebula.request_interpretation(DESCRIPTION) == nebula.InferenceResult("nebula", "model-from-env", {})
    assert requests[1].headers["Authorization"] == "Bearer file-key"

    monkeypatch.setenv("NEBULA_MODEL", "")
    assert nebula.request_interpretation(DESCRIPTION) == nebula.InferenceResult("nebula", nebula.DEFAULT_MODEL, {})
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
    events = []
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION, observe=events.append)
    assert error.value.status_code == 503
    assert error.value.provider == "nebula"
    assert error.value.reason == "provider_failure"
    assert requests == events == []


def test_nebula_model_containing_its_key_is_rejected(stub_nebula, monkeypatch):
    monkeypatch.setenv("NEBULA_MODEL", f"example-model:{KEY}")
    requests = stub_nebula(lambda _: pytest.fail("Invalid configuration must not contact Nebula"))
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION)
    assert error.value.status_code == 503
    assert error.value.provider == "nebula"
    assert error.value.reason == "provider_failure"
    assert KEY not in str(error.value)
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
    events = []
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION, observe=events.append)
    assert error.value.status_code == status
    assert error.value.provider == "nebula"
    assert error.value.reason == "provider_failure"
    assert KEY not in str(error.value)
    (event,) = events
    assert event["transport_error"] == ("timeout" if status == 504 else "connection_error")
    assert KEY not in json.dumps(event)


@pytest.mark.parametrize(("response", "reason"), [
    (httpx.Response(200, text="not an API response"), "unreadable_response"),
    (httpx.Response(200, json={"choices": []}), "unreadable_response"),
    (completion(None), "unreadable_response"),
    (completion("Provider text before a JSON object: {}"), "unreadable_response"),
    (completion('{"value": NaN}'), "unreadable_response"),
    (completion('{"scenario": null, "diagnostics": []}', finish_reason="length"), "incomplete_response"),
])
def test_malformed_outputs_and_truncated_completions_preserve_metadata(stub_nebula, response, reason):
    stub_nebula(lambda _: response)
    events = []
    with pytest.raises(nebula.NebulaError) as error:
        nebula.request_interpretation(DESCRIPTION, observe=events.append)
    assert error.value.status_code == 502
    assert error.value.provider == "nebula"
    assert error.value.reason == reason
    (event,) = events
    assert event["provider"] == "nebula"
    assert event["http_status"] == 200
    if reason == "incomplete_response":
        assert event["finish_reason"] == "length"

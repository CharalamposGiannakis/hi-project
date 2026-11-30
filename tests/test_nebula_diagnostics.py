import json
import sys
from types import SimpleNamespace

import pytest

from hi_scenario import nebula, nebula_diagnostics as diagnostics
from hi_scenario.interpretation import InterpretationRequest, MAX_DESCRIPTION_LENGTH


class CharacterEncoding:
    """Exercise the probe logic without downloading the optional vocabulary."""

    def encode_ordinary(self, text):
        return list(map(ord, text))

    def decode(self, tokens):
        return "".join(map(chr, tokens))

    def decode_with_offsets(self, tokens):
        return self.decode(tokens), list(range(len(tokens)))


def test_probe_is_reproducible_and_hits_target_with_markers_throughout_user_message():
    args = (CharacterEncoding(), 500, 3000, 17)
    description, markers, measurement = diagnostics._probe(*args)
    assert diagnostics._probe(*args) == (description, markers, measurement)
    assert diagnostics._probe(*args[:2], None, args[3])[1] == markers
    assert measurement["total_content_tokens"] == 3000
    content = nebula._payload(nebula.DEFAULT_MODEL, description)["messages"][1]["content"]
    for position, name in markers.items():
        offset = content.index(name)
        assert measurement["positions"][position] == {
            "user_token_offset": offset, "content_token_offset": 500 + offset,
        }
    start, middle, end = [entry["user_token_offset"] for entry in measurement["positions"].values()]
    assert start < 100 and 1100 < middle < 1400 and end > 2400


def test_offline_cli_counts_components_without_reading_nebula_settings(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "tiktoken", SimpleNamespace(get_encoding=lambda _: CharacterEncoding()))

    def settings():
        raise AssertionError("Offline mode must not read Nebula settings.")

    monkeypatch.setattr(nebula, "_settings", settings)
    assert diagnostics.main([]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["tokenizer"] == "o200k_harmony"
    counts = record["system_tokens"]
    assert counts.pop("system_total") == len(nebula._system_prompt()) == sum(counts.values())
    assert counts["canonical_schema"] > 0 and counts["hint_vocabulary"] > counts["canonical_schema"]
    assert record["baseline_user_tokens"] > 0
    assert record["app_limit_user_tokens"] > record["baseline_user_tokens"]


def test_live_cli_reports_exact_retrieval_without_disclosing_description_or_output(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "tiktoken", SimpleNamespace(get_encoding=lambda _: CharacterEncoding()))
    monkeypatch.setenv("HI_LLM_PROVIDER", "nebula")
    monkeypatch.setattr(nebula, "_settings", lambda: ("sensitive-key", nebula.DEFAULT_MODEL))
    _, markers, _ = diagnostics._probe(CharacterEncoding(), 500, None, diagnostics.DEFAULT_SEED)
    first, middle, last = markers.values()
    submitted_lengths = []

    def interpret(description, *, observe):
        InterpretationRequest(description=description)
        submitted_lengths.append(sum(map(len, description.values())))
        assert all(name in str(description) for name in markers.values())
        observe({"http_status": 200, "finish_reason": "stop"})
        return nebula.InferenceResult("nebula", nebula.DEFAULT_MODEL, {
            "scenario": {"agents": [
                {"name": first, "kind": "human"},
                {"name": middle.lower(), "kind": "human"},
                {"name": last, "kind": "artificial"},
            ]},
            "diagnostics": ["sensitive-output"],
        })

    monkeypatch.setattr(nebula, "request_interpretation", interpret)
    assert diagnostics.main(["--live", "--targets"]) == 0
    output = capsys.readouterr().out
    assert not any(text in output for text in [*markers.values(), "sensitive-key", "sensitive-output"])
    measurement, short, app_limit = [json.loads(line) for line in output.splitlines()]
    assert measurement["kind"] == "prompt_measurement"
    assert 0 < submitted_lengths[0] < submitted_lengths[1] == MAX_DESCRIPTION_LENGTH
    assert [short["case"], app_limit["case"]] == ["short_baseline", "app_limit"]
    for probe in (short, app_limit):
        assert probe["retrieved"] == {
            "full_description_start": True, "guided_agents": False, "additional_notes_end": True,
        }
        assert probe["metadata"] == {"http_status": 200, "finish_reason": "stop"}


def test_live_cli_stops_after_an_inaccessible_baseline(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "tiktoken", SimpleNamespace(get_encoding=lambda _: CharacterEncoding()))
    monkeypatch.setenv("HI_LLM_PROVIDER", "nebula")
    monkeypatch.setattr(nebula, "_settings", lambda: ("sensitive-key", nebula.DEFAULT_MODEL))

    def interpret(_description, *, observe):
        observe({"http_status": 404, "response_media_type": "text/html"})
        raise nebula.NebulaError(502, "private upstream failure")

    monkeypatch.setattr(nebula, "request_interpretation", interpret)
    assert diagnostics.main(["--live", "--targets"]) == 1
    output = capsys.readouterr().out
    assert "private upstream failure" not in output
    _, short = [json.loads(line) for line in output.splitlines()]
    assert short["case"] == "short_baseline"
    assert short["retrieved"] is None
    assert short["metadata"]["http_status"] == 404


def test_nebula_live_cli_declines_openai_selection(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "tiktoken", SimpleNamespace(get_encoding=lambda _: CharacterEncoding()))
    monkeypatch.setenv("HI_LLM_PROVIDER", "openai")

    def unexpected(*args, **kwargs):
        pytest.fail("Nebula live diagnostics must never submit a request to OpenAI")

    monkeypatch.setattr(nebula, "request_interpretation", unexpected)
    with pytest.raises(SystemExit) as error:
        diagnostics.main(["--live", "--targets"])

    assert error.value.code == 2
    assert "Nebula-only live probes" in capsys.readouterr().err

import csv
import json
from pathlib import Path

import httpx
import pytest

from hi_scenario import evaluation, nebula
from hi_scenario.evaluation_cases import Capture, EvaluationCase, load_input


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "examples" / "evaluation"


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _only_attempt(output):
    attempt, = _read(output / "results.json")["attempts"]
    return attempt


def _outcomes(stage):
    return {row["key"]: row["outcome"] for row in stage["scores"]["rows"] if row["key"] is not None}


def _no_provider(monkeypatch):
    def contacted(*args, **kwargs):
        pytest.fail("Offline replay contacted the provider")

    monkeypatch.setattr(nebula, "request_interpretation", contacted)


def test_bundled_offline_workflow_and_replay_saved_capture(tmp_path, monkeypatch, capsys):
    _no_provider(monkeypatch)
    first = tmp_path / "offline"
    assert evaluation.main(["replay", "--output-dir", str(first)]) == 0
    result = _only_attempt(first)
    assert result["source"] == "synthetic_mock"
    assert result["reference_version"] == 2
    assert result["inference_metadata"] == {}
    before, after = result["stages"].values()
    assert _outcomes(before)["goal-requires-collection"] == "unresolved_reference"
    assert _outcomes(after)["goal-requires-collection"] == "match"
    assert _outcomes(before)["maria-role"] == _outcomes(after)["maria-role"] == "wrong_fill"
    assert _outcomes(before)["use-case-concept"] == _outcomes(after)["use-case-concept"] == "review"
    assert _outcomes(before)["false-transparency-gap"] == "false_finding"
    assert "goal-validation-cascade" not in _outcomes(before)
    assert _outcomes(after)["goal-validation-cascade"] == "cascade"
    assert result["diagnostic_changes"] == {"added": 5, "removed": 2, "retained": 3}
    assert {item["reason"] for item in before["diagnostic_provenance"] if item["status"] == "removed"} == {
        "approved_vocabulary", "duplicate",
    }
    assert {(item["source"], item["status"]) for item in after["diagnostic_provenance"]} == {
        ("model", "retained"), ("backend", "added"),
    }
    assert "id" not in before["scenario"]
    assert before["technical"]["assigned_scenario_id"] == "evaluation-model"
    assert before["technical"]["error_counts"]["canonical"] == {
        "cardinality": 2, "missing_required_field": 2, "pattern": 2,
    }
    saved_capture = first / result["capture"]
    assert _read(saved_capture)["output"] == _read(FIXTURES / "maria-atlas.capture.json")["output"]

    second = tmp_path / "replay"
    assert evaluation.main(["replay", "--capture", str(saved_capture), "--output-dir", str(second)]) == 0
    replayed = _only_attempt(second)
    assert replayed["capture_sha256"] == result["capture_sha256"]
    assert {stage: data["scores"]["summary"] for stage, data in replayed["stages"].items()} == {
        stage: data["scores"]["summary"] for stage, data in result["stages"].items()
    }

    with (second / "results.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert {row["stage"] for row in rows} == {"model", "recovered"}
    assert any(row["axis"] == "mappings" and row["reference_items"] == "2" for row in rows)
    assert any(row["scope"] == "abstention_reporting" and row["outcome"] == "reported" for row in rows)
    assert "mappings: 6/7 scored" in (second / "summary.txt").read_text(encoding="utf-8")
    assert "Reports and replay captures saved" in capsys.readouterr().out


def test_live_is_explicit_and_retains_failures_for_offline_replay(tmp_path, monkeypatch):
    case = _read(FIXTURES / "maria-atlas.case.json")
    other_case = _write(tmp_path / "other.json", {**case, "id": "other"})
    requests = []
    raw = {"scenario": None, "diagnostics": []}
    monkeypatch.setenv("HI_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-evaluation-key")
    monkeypatch.setenv("OPENAI_MODEL", "requested-model")

    def respond(request):
        assert str(request.url) == nebula.OPENAI_ENDPOINT
        payload = json.loads(request.content)
        requests.append(json.loads(payload["messages"][1]["content"]))
        content = json.dumps(raw) if len(requests) == 1 else "Malformed answer"
        return httpx.Response(200, json={
            "model": "reported-model",
            "usage": {"total_tokens": 23},
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
        })

    client = httpx.Client
    monkeypatch.setattr(nebula.httpx, "Client", lambda **options: client(transport=httpx.MockTransport(respond), **options))
    assemble = evaluation.assemble_interpretation
    findings = []

    def observe_recovery(*args, **kwargs):
        result = assemble(*args, **kwargs)
        findings.append(result.interpretation)
        return result

    monkeypatch.setattr(evaluation, "assemble_interpretation", observe_recovery)
    output = tmp_path / "live"
    assert evaluation.main([
        "live", "--case", str(FIXTURES / "maria-atlas.case.json"), "--case", str(other_case),
        "--case-id", "other", "--repetitions", "2", "--output-dir", str(output),
    ]) == 1
    assert requests == [case["description"], case["description"]]
    report = _read(output / "results.json")
    assert report["configuration"] == {"mode": "live", "case_ids": ["other"], "repetitions": 2}
    success, failure = report["attempts"]
    metadata = success["inference_metadata"]
    assert metadata["prompt_version"] == "1a.2-v9"
    assert metadata["prompt_sha256"] == nebula.system_prompt_sha256()
    assert metadata["elapsed_ms"] >= 0
    assert metadata["usage"] == {"total_tokens": 23}
    assert metadata["request_options"] == {"instruction_role": "developer", "store": False}
    assert (metadata["provider"], metadata["requested_model"], metadata["reported_model"]) == (
        "openai", "requested-model", "reported-model",
    )
    saved_capture = output / success["capture"]
    assert _read(saved_capture)["output"] == raw
    assert failure["status"] == "inference_failure"
    assert failure["failure"] == {"reason": "unreadable_response", "status": 502}
    assert failure["stages"] == {}
    assert failure["inference_metadata"]["provider"] == "openai"
    assert failure["inference_metadata"]["http_status"] == 200
    failure_capture = output / failure["capture"]
    assert "output" not in _read(failure_capture)

    _no_provider(monkeypatch)
    replay = tmp_path / "successful-replay"
    assert evaluation.main([
        "replay", "--case", str(other_case), "--capture", str(saved_capture), "--output-dir", str(replay),
    ]) == 0
    assert _only_attempt(replay)["inference_metadata"] == metadata
    assert [(item.provider, item.model, item.reported_model) for item in findings] == [
        ("openai", "requested-model", "reported-model"),
        ("openai", "requested-model", "reported-model"),
    ]

    replay = tmp_path / "failed-replay"
    assert evaluation.main([
        "replay", "--case", str(other_case), "--capture", str(failure_capture), "--output-dir", str(replay),
    ]) == 1
    assert _only_attempt(replay)["stages"] == {}


@pytest.mark.parametrize("old_export", [
    {"scenario": {}, "interpretation": {"diagnostics": []}},
    {"source_description": {}, "scenario": {}, "interpretation": {"generated_scenario": {}}},
    {
        "schema_version": 1, "kind": "decoded_output", "case_id": "maria-atlas", "case_version": 1,
        "source": "external", "output": {"scenario": {}, "interpretation": {}},
    },
])
def test_replay_rejects_recovered_only_exports(old_export, tmp_path, monkeypatch, capsys):
    _no_provider(monkeypatch)
    path = _write(tmp_path / "recovered.json", old_export)
    output = tmp_path / "run"
    with pytest.raises(SystemExit) as exc:
        evaluation.main(["replay", "--capture", str(path), "--output-dir", str(output)])
    assert exc.value.code == 2
    assert "recovered-only" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize("output", [
    ["not a readable interpretation"],
    {"scenario": {}, "diagnostics": []},
    {"scenario": {"unrecognized": "content"}, "diagnostics": []},
])
def test_unreadable_decoded_values_are_not_scored_as_successful_empty_interpretations(output):
    case = load_input(FIXTURES / "maria-atlas.case.json", EvaluationCase)
    good = load_input(FIXTURES / "maria-atlas.capture.json", Capture)
    unreadable = good.model_copy(update={"output": output})
    result = evaluation.evaluate_capture(case, unreadable)
    assert result["status"] == "unreadable_decoded_output"
    assert result["stages"]["model"]["scores"] is None
    assert result["stages"]["recovered"]["scores"] is None
    assert result["stages"]["recovered"]["diagnostics"]
    abstained = good.model_copy(update={"output": {"scenario": None, "diagnostics": []}})
    assert evaluation.evaluate_capture(case, abstained)["stages"]["model"]["scores"] is not None


def test_capture_binding_rejects_different_source_but_allows_new_reference():
    case = load_input(FIXTURES / "maria-atlas.case.json", EvaluationCase)
    capture = load_input(FIXTURES / "maria-atlas.capture.json", Capture)
    changed_source = case.model_copy(update={"description": {"full_description": "Different source."}})
    with pytest.raises(ValueError, match="description digest"):
        evaluation.evaluate_capture(changed_source, capture)
    new_reference = case.reference.model_copy(update={"version": 2})
    new_case = case.model_copy(update={"reference": new_reference})
    assert evaluation.evaluate_capture(new_case, capture)["reference_version"] == 2


def test_technical_validation_is_separate_from_semantic_scores():
    case = load_input(FIXTURES / "maria-atlas.case.json", EvaluationCase)
    scenario = _read(ROOT / "examples" / "s1.json")
    del scenario["id"]
    scenario["goal"]["required_tasks"] = [task["id"] for task in scenario["tasks"]]
    raw = {"scenario": scenario, "diagnostics": []}
    capture = Capture(
        schema_version=1, kind="decoded_output", source="external",
        case_id=case.id, case_version=case.version, output=raw,
    )
    evaluated = evaluation.evaluate_capture(case, capture)
    assert "id" not in evaluated["stages"]["model"]["scenario"]
    for data in evaluated["stages"].values():
        assert data["technical"]["canonical"] == data["technical"]["vocabulary_rdf"] == "valid"
        assert data["technical"]["shacl"] == "conforms"
        assert _outcomes(data)["maria"] == "review"


def test_maria_and_atlas_review_variations_separate_uncertainty_and_blocked_assessment():
    case = load_input(FIXTURES / "maria-atlas.case.json", EvaluationCase)
    capture = load_input(FIXTURES / "maria-atlas.capture.json", Capture)
    renamed = capture.model_copy(deep=True)
    renamed.output["scenario"]["agents"][1]["name"] = "Maria Rossi"
    renamed.output["scenario"]["goal"]["name"] = "Assess environmental conditions"
    renamed.output["scenario"]["tasks"][0]["name"] = "Collecting field measurements"
    rows = _outcomes(evaluation.evaluate_capture(case, renamed)["stages"]["model"])
    assert rows["maria"] == rows["collection"] == "review"
    assert rows["assessment"] == "match"
    assert rows["goal-gap"] == "expected_detected"

    missing = capture.model_copy(deep=True)
    missing.output["scenario"]["tasks"] = []
    model = evaluation.evaluate_capture(case, missing)["stages"]["model"]
    rows = _outcomes(model)
    assert rows["collection"] == "omission"
    assert rows["collection-concept"] == rows["goal-requires-collection"] == "blocked"
    links = next(group for group in model["scores"]["summary"] if group["axis"] == "relationships")
    assert links["reference_items"] == links["blocked_reference_items"] == 1
    assert links["scored_reference_items"] == 0


def test_maria_and_atlas_review_variations_preserve_abstention_coverage():
    case = load_input(FIXTURES / "maria-atlas.case.json", EvaluationCase)
    capture = load_input(FIXTURES / "maria-atlas.capture.json", Capture).model_copy(deep=True)
    del capture.output["diagnostics"][0]
    capture.output["scenario"]["team_constraints"] = ["TransparencyConstraint", "PrivacyConstraint"]
    model = evaluation.evaluate_capture(case, capture)["stages"]["model"]
    rows = {row["key"]: row for row in model["scores"]["rows"] if row["key"]}
    assert rows["transparency"]["outcome"] == "correct_fill"
    assert rows["domain"]["outcome"] == rows["goal-concept"]["outcome"] == "correct_abstention"
    assert rows["domain"]["abstention_reporting"] == "silent"
    assert rows["goal-concept"]["abstention_reporting"] == "reported"

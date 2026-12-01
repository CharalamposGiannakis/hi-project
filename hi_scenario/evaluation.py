"""Replay or explicitly run interpretation cases and compare model and backend stages."""

import argparse
import csv
import json
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

from . import nebula
from .evaluation_cases import Capture, EvaluationCase, Stage, STAGES, fingerprint, load_input
from .evaluation_scoring import score_stage
from .evaluation_validation import validate_candidate
from .interpretation import assemble_interpretation
from .model import Scenario
from .rdf import ONTOLOGY_DIR


_REPOSITORY = Path(__file__).resolve().parents[1]
_EXAMPLES = _REPOSITORY / "examples" / "evaluation"
_DEFAULT_CASE = _EXAMPLES / "maria-atlas.case.json"
_DEFAULT_CAPTURE = _EXAMPLES / "maria-atlas.capture.json"
_DEFAULT_RUNS = _REPOSITORY / ".local" / "interpretation-evaluation"
_SCENARIO_FIELDS = Scenario.model_fields.keys() - {"id"}
_INFERENCE_COLUMNS = ("provider", "requested_model", "reported_model", "prompt_version", "prompt_sha256", "elapsed_ms")
_TOKEN_COLUMNS = ("prompt_tokens", "completion_tokens", "total_tokens")


def _model_parts(output: object) -> tuple[str, dict | None, list | None]:
    if not isinstance(output, dict):
        return "unreadable", None, None
    diagnostics = output.get("diagnostics")
    diagnostics = diagnostics if isinstance(diagnostics, list) else None
    if "scenario" in output:
        scenario = output["scenario"]
        if scenario is None or (isinstance(scenario, dict) and _SCENARIO_FIELDS.intersection(scenario)):
            return "envelope", scenario, diagnostics
    elif _SCENARIO_FIELDS.intersection(output):
        return "bare_scenario", {key: value for key, value in output.items() if key != "diagnostics"}, diagnostics
    return "unreadable", None, diagnostics


def _check_capture_case(case: EvaluationCase, capture: Capture) -> None:
    if (case.id, case.version) != (capture.case_id, capture.case_version):
        raise ValueError("A capture has no matching selected case ID and version.")
    if capture.case_description_sha256 not in (None, case.description_sha256):
        raise ValueError("A capture's description digest differs from the selected case.")


def _stage_report(case: EvaluationCase, stage: Stage, scenario: dict | None, diagnostics: list | None,
                  provenance: list[dict] | None, *, readable: bool) -> dict:
    return {
        "scenario": scenario, "diagnostics": diagnostics, "diagnostic_provenance": provenance,
        "technical": validate_candidate(scenario, stage=stage),
        "scores": score_stage(scenario, diagnostics, case.reference, stage=stage, provenance=provenance)
        if readable else None,
    }


def evaluate_capture(case: EvaluationCase, capture: Capture) -> dict:
    """Evaluate one attempt and keep validation, inference and backend failures separate."""
    _check_capture_case(case, capture)
    result = {
        "case_id": case.id, "case_version": case.version, "case_description_sha256": case.description_sha256,
        "reference_version": case.reference.version, "reference_status": case.reference.status,
        "reference_sha256": fingerprint(case.reference.model_dump(mode="json")),
        "attempt": capture.attempt, "source": capture.source, "inference_metadata": capture.metadata,
        "status": capture.kind, "stages": {},
    }
    if capture.kind == "inference_failure":
        return {**result, "failure": {"reason": capture.failure_reason, "status": capture.failure_status}}

    layout, scenario, diagnostics = _model_parts(capture.output)
    readable = layout != "unreadable"
    result["model_layout"] = layout
    result["status"] = "evaluated" if readable else "unreadable_decoded_output"
    metadata = capture.metadata
    reported_model = metadata.get("reported_model")
    trace = {}
    try:
        recovered = assemble_interpretation(
            capture.output, metadata.get("requested_model") or "unknown",
            metadata.get("prompt_version") or "unknown",
            prompt_sha256=metadata.get("prompt_sha256") or "unknown",
            provider="openai" if metadata.get("provider") == "openai" else "nebula",
            reported_model=reported_model if isinstance(reported_model, str) else None,
            observe_diagnostics=trace.update,
        )
    except Exception as exc:
        recovered = None
        result.update(status="recovery_error", recovery_error_type=type(exc).__name__)

    result["stages"]["model"] = _stage_report(case, "model", scenario, diagnostics, trace.get("model"), readable=readable)
    if recovered is None:
        return result
    findings = recovered.interpretation.model_dump(mode="json")
    result["stages"]["recovered"] = {
        **_stage_report(case, "recovered", recovered.scenario, findings["diagnostics"], trace["recovered"], readable=readable),
        "interpretation_status": findings["status"],
    }
    result["diagnostic_changes"] = {
        "added": sum(item["status"] == "added" for item in trace["recovered"]),
        "removed": sum(item["status"] == "removed" for item in trace["model"]),
        "retained": sum(item["status"] == "retained" for item in trace["recovered"]),
    }
    return result


def _capture_live(case: EvaluationCase, attempt: int) -> Capture:
    metadata = {"prompt_version": nebula.PROMPT_VERSION, "prompt_sha256": nebula.system_prompt_sha256()}
    fields = {
        "schema_version": 1, "case_id": case.id, "case_version": case.version, "source": "live",
        "case_description_sha256": case.description_sha256, "attempt": attempt, "metadata": metadata,
    }
    try:
        inference = nebula.request_interpretation(case.description, observe=metadata.update)
    except nebula.NebulaError as exc:
        metadata.setdefault("provider", exc.provider)
        return Capture(**fields, kind="inference_failure", failure_reason=exc.reason, failure_status=exc.status_code)
    metadata.setdefault("provider", inference.provider)
    metadata.setdefault("requested_model", inference.model)
    metadata.setdefault("reported_model", inference.reported_model)
    try:
        fingerprint(inference.output)
    except (ValueError, UnicodeError, RecursionError):
        return Capture(**fields, kind="inference_failure", failure_reason="unreadable_response")
    return Capture(**fields, kind="decoded_output", output=inference.output)


def _backend_fingerprints() -> dict[str, str]:
    files = [
        "hi_scenario/evaluation.py", "hi_scenario/evaluation_cases.py", "hi_scenario/evaluation_scoring.py",
        "hi_scenario/evaluation_diagnostics.py", "hi_scenario/evaluation_validation.py",
        "hi_scenario/interpretation.py", "hi_scenario/model.py", "hi_scenario/nebula.py", "hi_scenario/rdf.py",
        "hi_scenario/validation.py", "hi_scenario/vocabulary.py",
    ]
    files.extend(str((ONTOLOGY_DIR / name).relative_to(_REPOSITORY)) for name in (
        "hi-ontology.ttl", "hi-thesaurus.ttl", "hi-shacl.ttl",
    ))
    return {Path(name).as_posix(): sha256((_REPOSITORY / name).read_bytes()).hexdigest() for name in files}


def _json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, indent=2, allow_nan=False) + "\n"


def _write_json(path: Path, value: object) -> None:
    path.write_text(_json_text(value), encoding="utf-8")


def _summary(report: dict) -> str:
    config = report["configuration"]
    lines = [
        f"Interpretation evaluation ({config['mode']})",
        "Each stage is scored against the case's versioned reference.",
    ]
    for result in report["attempts"]:
        lines.append(
            f"\n{result['case_id']} v{result['case_version']}, reference v{result['reference_version']}"
            f" ({result['reference_status']}), attempt {result['attempt']} [{result['source']}]"
        )
        lines.append(f"  Status {result['status']}")
        if failure := result.get("failure"):
            lines.append(f"  Failure {json.dumps(failure['reason'])}, status {failure['status']}")
        metadata = result["inference_metadata"]
        metrics = {key: metadata[key] for key in _INFERENCE_COLUMNS if metadata.get(key) is not None}
        usage = metadata.get("usage")
        if isinstance(usage, dict):
            metrics.update({key: usage[key] for key in _TOKEN_COLUMNS if key in usage})
        if metrics:
            lines.append("  " + ", ".join(f"{key}={json.dumps(value)}" for key, value in metrics.items()))
        for stage in STAGES:
            data = result["stages"].get(stage)
            if data is None:
                continue
            technical = data["technical"]
            lines.append(
                f"  {stage}: canonical {technical['canonical']}, RDF/vocabulary {technical['vocabulary_rdf']},"
                f" SHACL {technical['shacl']}"
            )
            if "assigned_scenario_id" in technical:
                lines.append("    Used a local scenario ID for validation.")
            for check, errors in technical["error_counts"].items():
                if errors:
                    details = ", ".join(f"{key}={value}" for key, value in sorted(errors.items()))
                    lines.append(f"    {check} errors: {details}")
            if data["scores"] is None:
                lines.append("    Scoring skipped")
                continue
            for axis in ("entities", "relationships", "mappings", "diagnostics"):
                groups = [group for group in data["scores"]["summary"] if group["axis"] == axis]
                reference = sum(group["reference_items"] for group in groups)
                scored = sum(group["scored_reference_items"] for group in groups)
                counts: Counter = Counter()
                abstentions: Counter = Counter()
                observations: Counter = Counter()
                for group in groups:
                    counts.update(group["reference_outcomes"])
                    observations.update(group["observation_outcomes"])
                    abstentions.update(group.get("abstention_reporting", {}))
                outcomes = ", ".join(f"{key}={value}" for key, value in sorted(counts.items()))
                lines.append(f"    {axis}: {scored}/{reference} scored" + (f" ({outcomes})" if outcomes else ""))
                if observations:
                    details = ", ".join(f"{key}={value}" for key, value in sorted(observations.items()))
                    lines.append(f"      Additional observations: {details}")
                if abstentions:
                    details = ", ".join(f"{key}={value}" for key, value in sorted(abstentions.items()))
                    lines.append(f"      Correct abstentions: {details}")
        changes = result.get("diagnostic_changes")
        if changes is not None:
            lines.append(
                f"  Diagnostic provenance: {changes['added']} added by the backend,"
                f" {changes['removed']} removed, {changes['retained']} retained"
            )
    return "\n".join(lines) + "\n"


def _csv_rows(report: dict):
    config = report["configuration"]
    for result in report["attempts"]:
        context = {key: result.get(key) for key in (
            "case_id", "case_version", "reference_version", "reference_status", "attempt", "source", "status",
            "capture", "capture_sha256", "case_description_sha256", "reference_sha256",
        )}
        context.update({"mode": config["mode"], "repetitions": config["repetitions"]})
        metadata = result["inference_metadata"]
        context.update({field: metadata.get(field) for field in _INFERENCE_COLUMNS})
        usage = metadata.get("usage")
        if isinstance(usage, dict):
            context.update({field: usage.get(field) for field in _TOKEN_COLUMNS})
        context["failure_reason"] = result.get("failure", {}).get("reason")
        context["failure_status"] = result.get("failure", {}).get("status")
        if not result["stages"]:
            yield context
        for stage, data in result["stages"].items():
            groups = data["scores"]["summary"] if data["scores"] is not None else []
            technical = data["technical"]
            stage_context = {**context, "stage": stage, **{
                key: technical.get(key) for key in ("canonical", "vocabulary_rdf", "shacl", "assigned_scenario_id")
            }, "technical_error_counts": json.dumps(technical["error_counts"], sort_keys=True), **{
                f"diagnostics_{status}": count
                for status, count in (result.get("diagnostic_changes") or {}).items()
            }}
            if not groups:
                yield stage_context
            for group in groups:
                coverage = {key: group[key] for key in (
                    "axis", "category", "reference_items", "scored_reference_items", "review_reference_items",
                    "blocked_reference_items", "observation_items",
                )}
                groups_by_scope = {
                    "reference": group["reference_outcomes"], "observation": group["observation_outcomes"],
                    "abstention_reporting": group.get("abstention_reporting", {}),
                }
                for scope, outcomes in groups_by_scope.items():
                    for outcome, count in sorted(outcomes.items()):
                        yield {**stage_context, **coverage, "scope": scope, "outcome": outcome, "count": count}


def _write_csv(path: Path, report: dict) -> None:
    columns = [
        "case_id", "case_version", "reference_version", "reference_status",
        "mode", "repetitions", "attempt", "source", "status",
        "capture", "capture_sha256", "case_description_sha256", "reference_sha256",
        *_INFERENCE_COLUMNS, *_TOKEN_COLUMNS, "failure_reason", "failure_status",
        "stage", "canonical", "vocabulary_rdf", "shacl", "assigned_scenario_id", "technical_error_counts",
        "diagnostics_added", "diagnostics_removed", "diagnostics_retained", "axis", "category", "reference_items",
        "scored_reference_items", "review_reference_items", "blocked_reference_items", "observation_items",
        "scope", "outcome", "count",
    ]
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for row in _csv_rows(report):
            writer.writerow({
                key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@"))
                else value
                for key, value in row.items()
            })


def _select_cases(paths: list[Path], selected: list[str]) -> dict[str, EvaluationCase]:
    cases = {}
    for path in paths or [_DEFAULT_CASE]:
        case = load_input(path, EvaluationCase)
        if case.id in cases:
            raise ValueError(f"Case ID {case.id} was supplied more than once.")
        cases[case.id] = case
    if not set(selected) <= cases.keys():
        raise ValueError("A selected case ID is missing from the supplied case files.")
    return {key: case for key, case in cases.items() if not selected or key in selected}


def _load_replay(paths: list[Path], cases: dict[str, EvaluationCase]) -> list[tuple[EvaluationCase, Capture]]:
    matched = []
    for path in paths or [_DEFAULT_CAPTURE]:
        capture = load_input(path, Capture)
        case = cases.get(capture.case_id)
        if case is None:
            raise ValueError("A capture has no matching selected case ID and version.")
        _check_capture_case(case, capture)
        matched.append((case, capture))
    if set(cases) != {case.id for case, _ in matched}:
        raise ValueError("Each selected case needs at least one replay capture.")
    return matched


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    replay = commands.add_parser("replay", help="Evaluate a saved output locally (defaults to the bundled mock)")
    live = commands.add_parser("live", help="Opt in to contacting the configured provider and saving its decoded output")
    for command in (replay, live):
        command.add_argument("--case", type=Path, action="append", default=[], help="Versioned case JSON (repeatable)")
        command.add_argument("--case-id", action="append", default=[], help="Select from supplied case IDs (repeatable)")
        command.add_argument("--output-dir", type=Path, help="New run directory (default: a new directory under .local)")
    replay.add_argument("--capture", type=Path, action="append", default=[], help="Versioned decoded capture (repeatable)")
    live.add_argument("--repetitions", type=int, default=1, help="Provider calls per selected case")
    args = parser.parse_args(argv)
    if args.mode == "live" and args.repetitions < 1:
        live.error("--repetitions must be positive")

    try:
        cases = _select_cases(args.case, args.case_id)
        if args.mode == "replay":
            attempts = _load_replay(args.capture, cases)
        else:
            attempts = (
                (case, _capture_live(case, attempt))
                for case in cases.values() for attempt in range(1, args.repetitions + 1)
            )
        started = datetime.now(timezone.utc)
        output = args.output_dir or _DEFAULT_RUNS / f"{started:%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
        capture_dir = output / "captures"
        output.mkdir(parents=True, exist_ok=False)
        capture_dir.mkdir()
        report = {
            "schema_version": 2, "started_at": started.isoformat(),
            "configuration": {
                "mode": args.mode, "case_ids": list(cases), "repetitions": getattr(args, "repetitions", None),
            },
            "backend_sha256": _backend_fingerprints(),
            "validation_versions": {name: version(name) for name in ("pydantic", "rdflib", "pyshacl")},
            "attempts": [],
        }
        for index, (case, capture) in enumerate(attempts, start=1):
            artifact = capture.model_dump(mode="json", exclude_unset=True)
            capture_path = capture_dir / f"{index:03d}-{case.id}.json"
            _write_json(capture_path, artifact)
            result = evaluate_capture(case, capture)
            report["attempts"].append({
                **result, "capture": capture_path.relative_to(output).as_posix(), "capture_sha256": fingerprint(artifact),
            })
        results = report["attempts"]
        _write_json(output / "results.json", report)
        _write_csv(output / "results.csv", report)
        summary = _summary(report)
        (output / "summary.txt").write_text(summary, encoding="utf-8")
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))
    print(summary, end="")
    print(f"Reports and replay captures saved in {output.resolve()}")
    return int(any(result["status"] != "evaluated" for result in results))


if __name__ == "__main__":
    raise SystemExit(main())

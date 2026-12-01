"""Run production validation on an evaluation-only view of a candidate."""

from collections import Counter
from collections.abc import Iterable
from typing import Literal

from pydantic import ValidationError
from rdflib import Graph
from rdflib.namespace import SH

from .model import Scenario
from .rdf import to_rdf
from .validation import validate_rdf


_EVALUATION_SCENARIO_ID = "evaluation-model"


def _canonical_error_class(error: dict) -> str:
    code = error["type"]
    match code:
        case "missing":
            return "missing_required_field"
        case "string_pattern_mismatch":
            return "pattern"
        case "too_short" | "too_long":
            return "cardinality"
        case "extra_forbidden":
            return "unexpected_field"
        case "literal_error":
            return "invalid_choice"
        case "value_error":
            # The canonical cross-field validators currently emit plain ValueError.
            message = error["msg"].removeprefix("Value error, ")
            if "references unknown " in message:
                return "reference"
            if message.startswith("Duplicate "):
                return "duplicate"
            if message.startswith("A team must include "):
                return "team_composition"
            if message.startswith("required_tasks must be "):
                return "cardinality"
    return "type" if code.endswith("_type") else code


def _counts(classes: Iterable[str]) -> dict[str, int]:
    return dict(sorted(Counter(classes).items()))


def _shacl_counts(report_graph: object) -> dict[str, int]:
    if not isinstance(report_graph, Graph):
        return {"validation_failure": 1}
    classes = []
    for result in set(report_graph.objects(None, SH.result)):
        component = report_graph.value(result, SH.sourceConstraintComponent)
        classes.append(str(component).removeprefix(str(SH)) if component is not None else "unknown_constraint")
    return _counts(classes)


def validate_candidate(candidate: dict | None, *, stage: Literal["model", "recovered"]) -> dict:
    """Check the supplied fields, filling only a root ID the application assigns."""
    counts = {"canonical": {}, "vocabulary_rdf": {}, "shacl": {}}
    outcome = {"canonical": "skipped", "vocabulary_rdf": "skipped", "shacl": "skipped", "error_counts": counts}
    if candidate is None:
        return outcome
    if stage == "model" and "id" not in candidate:
        candidate = {**candidate, "id": _EVALUATION_SCENARIO_ID}
        outcome["assigned_scenario_id"] = _EVALUATION_SCENARIO_ID
    try:
        scenario = Scenario.model_validate(candidate)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        for error in errors:
            error["class"] = _canonical_error_class(error)
        counts["canonical"] = _counts(error["class"] for error in errors)
        return {**outcome, "canonical": "invalid", "canonical_errors": errors}
    outcome["canonical"] = "valid"
    try:
        graph = to_rdf(scenario)
    except ValueError as exc:
        message = str(exc)
        if message.startswith("Unknown HINT concept: "):
            error_class = "unknown_concept"
        elif message.startswith("HINT concept ") and " is not a " in message:
            error_class = "wrong_category"
        else:
            error_class = "rdf_value_error"
        counts["vocabulary_rdf"] = {error_class: 1}
        return {**outcome, "vocabulary_rdf": "invalid", "vocabulary_error": message}
    except Exception as exc:
        counts["vocabulary_rdf"] = {"processing_error": 1}
        return {**outcome, "vocabulary_rdf": "error", "error_type": type(exc).__name__}
    outcome["vocabulary_rdf"] = "valid"
    try:
        conforms, report_graph, report = validate_rdf(graph)
    except Exception as exc:
        counts["shacl"] = {"processing_error": 1}
        return {**outcome, "shacl": "error", "error_type": type(exc).__name__}
    counts["shacl"] = _shacl_counts(report_graph)
    return {**outcome, "shacl": "conforms" if conforms else "fails", "shacl_report": report}

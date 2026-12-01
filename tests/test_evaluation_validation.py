import json
from copy import deepcopy
from pathlib import Path

import pytest

from hi_scenario import evaluation_validation
from hi_scenario.rdf import HI, to_rdf


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def candidate():
    return json.loads((EXAMPLES / "s1.json").read_text(encoding="utf-8"))


def test_model_root_id_is_assigned_only_in_the_validation_view(candidate):
    del candidate["id"]
    before = deepcopy(candidate)

    raw_check = evaluation_validation.validate_candidate(candidate, stage="model")
    recovered_check = evaluation_validation.validate_candidate(candidate, stage="recovered")

    assert candidate == before
    assert raw_check["assigned_scenario_id"] == "evaluation-model"
    assert raw_check["canonical"] == raw_check["vocabulary_rdf"] == "valid"
    assert raw_check["shacl"] == "conforms"
    assert "assigned_scenario_id" not in recovered_check
    assert recovered_check["error_counts"]["canonical"] == {"missing_required_field": 1}
    assert recovered_check["canonical_errors"][0]["loc"] == ("id",)


@pytest.mark.parametrize(("invalid_id", "error_class"), [(None, "type"), ("invalid ID", "pattern")])
def test_model_id_normalization_never_masks_a_supplied_invalid_value(candidate, invalid_id, error_class):
    candidate["id"] = invalid_id
    result = evaluation_validation.validate_candidate(candidate, stage="model")

    assert "assigned_scenario_id" not in result
    assert result["canonical"] == "invalid"
    assert result["error_counts"]["canonical"] == {error_class: 1}
    assert result["canonical_errors"][0]["loc"] == ("id",)


def test_bundled_partial_candidate_exposes_canonical_error_classes():
    capture_path = EXAMPLES / "evaluation" / "maria-atlas.capture.json"
    capture = json.loads(capture_path.read_text(encoding="utf-8"))
    result = evaluation_validation.validate_candidate(capture["output"]["scenario"], stage="model")

    assert result["canonical"] == "invalid"
    assert result["vocabulary_rdf"] == result["shacl"] == "skipped"
    assert result["error_counts"]["canonical"] == {"cardinality": 2, "missing_required_field": 2, "pattern": 2}
    assert {error["loc"] for error in result["canonical_errors"]} == {
        ("use_case", "concept"),
        ("goal", "concept"),
        ("goal", "required_tasks"),
        ("goal", "required_tasks", 0),
        ("tasks",),
        ("tasks", 0, "id"),
    }


def test_cross_record_reference_failure_has_its_own_class(candidate):
    candidate["goal"]["required_tasks"] = ["unknown-task"]

    result = evaluation_validation.validate_candidate(candidate, stage="model")

    assert result["canonical"] == "invalid"
    assert result["error_counts"]["canonical"] == {"reference": 1}
    assert result["canonical_errors"][0]["type"] == "value_error"


@pytest.mark.parametrize(("concept", "error_class"), [
    ("MadeUpGoal", "unknown_concept"),
    ("HumanUserRole", "wrong_category"),
])
def test_vocabulary_failures_are_distinct_from_canonical_errors(candidate, concept, error_class):
    candidate["goal"]["concept"] = concept
    result = evaluation_validation.validate_candidate(candidate, stage="model")

    assert result["canonical"] == "valid"
    assert result["vocabulary_rdf"] == "invalid"
    assert result["shacl"] == "skipped"
    assert result["error_counts"] == {"canonical": {}, "vocabulary_rdf": {error_class: 1}, "shacl": {}}


def test_reports_real_shacl_constraint_classes(candidate, monkeypatch):
    def graph_without_roles(scenario):
        graph = to_rdf(scenario)
        graph.remove((None, HI.hasRoleConcept, None))
        return graph

    monkeypatch.setattr(evaluation_validation, "to_rdf", graph_without_roles)
    result = evaluation_validation.validate_candidate(candidate, stage="recovered")

    assert result["canonical"] == result["vocabulary_rdf"] == "valid"
    assert result["shacl"] == "fails"
    assert result["error_counts"]["shacl"] == {"MinCountConstraintComponent": 2}
    assert "Conforms: False" in result["shacl_report"]

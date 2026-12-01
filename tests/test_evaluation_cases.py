import pytest
from pydantic import ValidationError

from hi_scenario.evaluation_cases import Reference


def test_backend_diagnostic_expectations_are_scoped_in_legacy_references():
    reference = Reference.model_validate({
        "version": 1,
        "diagnostics": [
            {"key": "gap", "kind": "unsupported_vocabulary"},
            {"key": "echo", "kind": "missing_information", "expected": "cascade", "cascade_of": "gap"},
            {"key": "validation", "kind": "technical_validation"},
            {"key": "claimed-validation", "kind": "technical_validation", "stage": "model"},
        ],
    })
    assert [item.key for item in reference.diagnostics if item.applies_to("model")] == ["gap", "claimed-validation"]
    assert [item.key for item in reference.diagnostics if item.applies_to("recovered")] == ["gap", "echo", "validation"]


def test_distinct_stage_annotations_can_describe_the_same_slot():
    mapping = {"field": "team_constraints", "category": "Constraint", "acceptable": [["TransparencyConstraint"]]}
    reference = {
        "version": 1,
        "mappings": [
            {**mapping, "key": "raw", "stage": "model", "abstention": "missing_information"},
            {**mapping, "key": "after-recovery", "stage": "recovered", "partial": True},
        ],
    }
    before, after = Reference.model_validate(reference).mappings
    assert before.applies_to("model") and after.applies_to("recovered")

    reference["mappings"][0]["stage"] = "both"
    with pytest.raises(ValidationError, match="one annotation per stage"):
        Reference.model_validate(reference)


def test_partial_mapping_requires_a_multi_value_field():
    with pytest.raises(ValidationError, match="only for a multi-value field"):
        Reference.model_validate({
            "version": 1,
            "entities": [{"key": "study", "section": "use_case"}],
            "mappings": [{
                "key": "study-mapping", "entity": "study", "field": "concept", "category": "UseCase",
                "acceptable": [["PersonalAssistantUseCase"]], "partial": True,
            }],
        })


def test_partial_mapping_requires_an_annotated_value_set():
    with pytest.raises(ValidationError, match="known acceptable value set"):
        Reference.model_validate({
            "version": 1,
            "mappings": [{
                "key": "constraints", "field": "team_constraints", "category": "Constraint",
                "abstention": "missing_information", "partial": True,
            }],
        })

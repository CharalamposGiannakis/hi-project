from types import SimpleNamespace

import pytest

from hi_scenario.evaluation_cases import MappingAnnotation, Reference
from hi_scenario.evaluation_diagnostics import assess_diagnostics
from hi_scenario.interpretation import assemble_interpretation


_CASE = {
    "agents": [{"id": "atlas", "name": "Atlas"}, {"id": "lead-researcher", "name": "Dr. Maria"}],
    "goal": {"name": "Assess conditions"},
}
_ALIGNMENT = {
    "maria": SimpleNamespace(match=SimpleNamespace(path="agents.1"), review=None),
    "goal": SimpleNamespace(match=SimpleNamespace(path="goal"), review=None),
}


def _reference(*diagnostics):
    return Reference(
        version=1,
        entities=[{"key": "maria", "section": "agents", "aliases": ["Dr. Maria"]}, {"key": "goal", "section": "goal"}],
        diagnostics=list(diagnostics),
    )


_ROLE = {
    "key": "maria-role", "kind": "unsupported_vocabulary", "entity": "maria", "path": "roles",
    "message_contains": ["environmental scientist"],
}


def _assess(notes, reference, **options):
    return assess_diagnostics(_CASE, notes, reference, _ALIGNMENT, stage=options.pop("stage", "model"), **options)


@pytest.mark.parametrize("path", [
    "agents.1.roles.0", "scenario.agents[1].roles[0]", "agents.lead-researcher.roles",
    "scenario.agents['lead-researcher'].roles", '$.scenario.agents["lead-researcher"].roles',
])
def test_equivalent_paths_and_structured_diagnostic_evidence(path):
    note = {"kind": "unsupported_vocabulary", "path": path, "message": "No suitable term.",
            "term": "Environmental-scientist"}
    row, = _assess([note], _reference(_ROLE)).rows
    assert row["outcome"] == "expected_detected"
    assert row["observed"] == [note]


def test_ambiguous_path_or_wording_needs_review_but_confirmed_findings_do_not_hide_omissions():
    assignment = {"key": "assignment", "kind": "unsupported_relationship", "message_contains": ["assign"]}
    authority = {"key": "authority", "kind": "unsupported_relationship", "message_contains": ["authority"]}
    ref = _reference(assignment, authority)
    original = {"kind": "unsupported_relationship", "message": "The assignment has no representation."}
    assert [row["outcome"] for row in _assess([original], ref).rows] == ["expected_detected", "expected_missing"]
    reworded = {**original, "message": "Maria's formal allocation to the task has no representation."}
    assert [row["outcome"] for row in _assess([reworded], ref).rows] == ["review", "review"]

    note = {"kind": "unsupported_vocabulary", "path": "agents.ambiguous.roles",
            "message": "No HINT role for an environmental scientist."}
    case = {"agents": [{"id": "ambiguous"}, {"id": "ambiguous"}]}
    row, = assess_diagnostics(case, [note], _reference(_ROLE), _ALIGNMENT, stage="model").rows
    assert row["outcome"] == "review"
    assert row["observed"] == [note]


def test_scopes_and_provenance_limit_backend_cascade_credit():
    ref = _reference(_ROLE, {
        "key": "echo", "kind": "missing_information", "entity": "maria", "path": "roles",
        "expected": "cascade", "cascade_of": "maria-role", "stage": "recovered",
    })
    notes = [
        {"kind": "unsupported_vocabulary", "path": "agents.1.roles", "message": "Environmental scientist is unmapped."},
        {"kind": "missing_information", "path": "agents.1.roles", "message": "Role is missing."},
    ]
    assert [row["key"] for row in _assess(notes, ref).rows] == ["maria-role", None]
    trace = [{"index": 0, "source": "model", "status": "retained"}, {"index": 1, "source": "backend", "status": "added"}]
    row = _assess(notes, ref, stage="recovered", provenance=trace).rows[1]
    assert row["outcome"] == "cascade"
    assert row["cascade_of"] == "maria-role"
    assert row["observed_provenance"] == [trace[1]]

    trace[1]["source"] = "model"
    assert _assess(notes, ref, stage="recovered", provenance=trace).rows[1]["outcome"] == "review"


def test_abstention_reporting_distinguishes_confirmed_silent_and_uncertain_findings():
    ref = _reference(_ROLE)
    mapping = MappingAnnotation(
        key="maria-role", entity="maria", field="roles", category="Role", abstention="unsupported_vocabulary",
    )
    note = {"kind": "unsupported_vocabulary", "path": "agents[lead-researcher].roles[0]",
            "message": "No HINT role for an environmental scientist."}
    assert _assess([note], ref).abstention(mapping, "agents.1") == "reported"
    assert _assess([], ref).abstention(mapping, "agents.1") == "silent"
    assert _assess([{**note, "message": "No HINT role for the field researcher."}], ref).abstention(
        mapping, "agents.1",
    ) == "review"
    assert _assess([note], ref).abstention(mapping, "agents.0") == "silent"
    assert _assess(None, ref).abstention(mapping, "agents.1") == "review"


def test_recovery_observer_preserves_findings_and_traces_suppression_and_exact_deduplication():
    retained = {"kind": "unsupported_relationship", "message": "  A formal assignment cannot be represented.  "}
    raw = {"scenario": None, "diagnostics": [
        retained, retained.copy(),
        {"kind": "unsupported_vocabulary", "path": "team_constraints", "term": "TransparencyConstraint",
         "message": "TransparencyConstraint is unavailable in HINT."},
        {"kind": "missing_information", "path": "scenario.id", "message": "No scenario ID was supplied."},
        {"kind": "structural", "path": "scenario", "message": "The model returned an unreadable interpretation diagnostic."},
        123,
    ]}
    observed = []
    kwargs = {"model": "fixture", "prompt_version": "fixture", "prompt_sha256": "fixture"}
    plain = assemble_interpretation(raw, **kwargs)
    traced = assemble_interpretation(raw, **kwargs, observe_diagnostics=observed.append)
    assert traced.model_dump() == plain.model_dump()
    trace, = observed
    assert [entry["status"] for entry in trace["model"]] == ["removed", "retained", "removed", "removed",
                                                            "retained", "removed"]
    assert [entry["reason"] for entry in trace["model"] if "reason" in entry] == [
        "duplicate", "approved_vocabulary", "application_managed_id", "unreadable",
    ]
    assert trace["model"][0]["recovered_index"] == 0
    assert trace["recovered"] == [
        {"index": 0, "source": "model", "status": "retained", "backend_occurrences": 0, "model_index": 1},
        {"index": 1, "source": "model", "status": "retained", "backend_occurrences": 1, "model_index": 4},
    ]
    observed.clear()
    assemble_interpretation({"scenario": None, "diagnostics": [123]}, **kwargs, observe_diagnostics=observed.append)
    assert observed[0]["recovered"] == [{"index": 0, "source": "backend", "status": "added", "backend_occurrences": 1}]

from copy import deepcopy

from hi_scenario.evaluation_cases import Reference
from hi_scenario.evaluation_scoring import score_stage


def reference(**annotations):
    return Reference(version=1, **annotations)


def outcomes(score):
    return {row["key"]: row["outcome"] for row in score["rows"] if row["key"] is not None}


def test_aligns_aliases_and_links_after_identifiers_and_order_change():
    annotated = reference(
        entities=[
            {"key": "run", "section": "executions", "links": {"agent": "maria", "task": "collect"}},
            {"key": "maria", "section": "agents", "aliases": ["Dr Maria", "Maria"]},
            {"key": "atlas", "section": "agents", "aliases": ["Atlas"]},
            {"key": "collect", "section": "tasks", "aliases": ["Collect readings"]},
            {"key": "explain", "section": "tasks", "aliases": ["Explain readings"]},
            {"key": "goal", "section": "goal"},
        ],
        relationships=[
            {"key": "performer", "source": "run", "field": "agent", "target": "maria"},
            {"key": "task-required", "source": "goal", "field": "required_tasks", "target": "collect"},
            {"key": "task-optional", "source": "goal", "field": "required_tasks", "target": "explain", "expected": False},
        ],
    )
    candidate = {
        "agents": [{"id": "first", "name": "DR. MARIA"}, {"id": "second", "name": "Atlas"}],
        "tasks": [{"id": "sample", "name": "collect_readings"}, {"id": "explain", "name": "Explain-readings"}],
        "goal": {"name": "Collect readable data", "required_tasks": ["sample"]},
        "executions": [{"id": "trial", "agent": "first", "task": "sample"}],
    }
    before = outcomes(score_stage(candidate, [], annotated))
    changed = deepcopy(candidate)
    changed["agents"][0]["id"] = changed["executions"][0]["agent"] = "person-17"
    changed["tasks"][0]["id"] = changed["executions"][0]["task"] = changed["goal"]["required_tasks"][0] = "job-5"
    changed["agents"].reverse()
    changed["tasks"].reverse()
    assert outcomes(score_stage(changed, [], annotated)) == before
    assert before == {annotation.key: "match" for annotation in annotated.entities} | {
        "performer": "match", "task-required": "match", "task-optional": "correct_absence",
    }
    changed["goal"]["required_tasks"] = ["explain"]
    scored = outcomes(score_stage(changed, [], annotated))
    assert scored["task-required"] == "omission"
    assert scored["task-optional"] == "unexpected"


def test_scores_mapping_alternatives_and_separates_missing_entities_from_abstentions():
    annotated = reference(
        entities=[
            {"key": "maria", "section": "agents", "aliases": ["Maria"]},
            {"key": "atlas", "section": "agents", "aliases": ["Atlas"]},
            {"key": "collect", "section": "tasks", "aliases": ["Collect readings"]},
            {"key": "compare", "section": "tasks", "aliases": ["Compare readings"]},
            {"key": "goal", "section": "goal"},
            {"key": "context", "section": "context"},
        ],
        mappings=[
            {"key": "roles", "entity": "maria", "field": "roles", "category": "Role",
             "acceptable": [["HumanUserRole"], ["FineManipulatorRole", "HumanUserRole"]]},
            {"key": "domain-gap", "field": "team_constraints", "category": "Constraint",
             "abstention": "missing_information"},
            {"key": "unknown-role", "entity": "atlas", "field": "roles", "category": "Role",
             "abstention": "unsupported_vocabulary"},
            {"key": "wrong-task-type", "entity": "collect", "field": "concept", "category": "Task",
             "acceptable": [["DataCollectionTask"]]},
            {"key": "omitted-task-type", "entity": "compare", "field": "concept", "category": "Task",
             "acceptable": [["ConflictResolutionTask"]]},
            {"key": "goal-review", "entity": "goal", "field": "concept", "category": "Goal",
             "review": "Requires scientific review."},
            {"key": "missing-context", "entity": "context", "field": "concept", "category": "Context",
             "abstention": "unsupported_vocabulary"},
        ],
    )
    score = score_stage({
        "agents": [{"name": "Maria", "roles": ["HumanUserRole", "FineManipulatorRole"]}, {"name": "Atlas", "roles": []}],
        "tasks": [{"name": "Collect readings", "concept": "ExplanationTask"}, {"name": "Compare readings"},
                  {"name": "Additional task", "concept": "DataCollectionTask"}],
        "goal": {"name": "Improve sensor accuracy"},
    }, [], annotated)
    assert {row["key"]: row["outcome"] for row in score["rows"] if row["axis"] == "mappings" and row["key"]} == {
        "roles": "correct_fill", "domain-gap": "correct_abstention", "unknown-role": "correct_abstention",
        "wrong-task-type": "wrong_fill", "omitted-task-type": "avoidable_omission", "goal-review": "review",
        "missing-context": "blocked",
    }
    assert outcomes(score)["context"] == "omission"
    task_scores = next(row for row in score["summary"] if row["axis"] == "mappings" and row["category"] == "Task")
    assert task_scores == {
        "axis": "mappings", "category": "Task", "reference_items": 2, "scored_reference_items": 2,
        "review_reference_items": 0, "blocked_reference_items": 0, "observation_items": 1,
        "outcomes": {"avoidable_omission": 1, "review": 1, "wrong_fill": 1},
        "reference_outcomes": {"avoidable_omission": 1, "wrong_fill": 1},
        "observation_outcomes": {"review": 1},
    }


def test_ambiguous_names_and_duplicate_target_ids_do_not_force_link_results():
    annotated = reference(
        entities=[{"key": "goal", "section": "goal"},
                  {"key": "expected-task", "section": "tasks", "aliases": ["Sample stream"]}],
        relationships=[{"key": "edge", "source": "goal", "field": "required_tasks", "target": "expected-task"}],
    )
    candidate = {"goal": {"required_tasks": ["sample"]}, "tasks": [
        {"id": "sample", "name": "Sample stream"}, {"id": "sample", "name": "Different task"},
    ]}
    assert outcomes(score_stage(candidate, [], annotated)) == {
        "goal": "match", "expected-task": "match", "edge": "unresolved_reference",
    }
    candidate["tasks"][1] = {"id": "other", "name": "SAMPLE STREAM"}
    assert outcomes(score_stage(candidate, [], annotated))["expected-task"] == "review"
    candidate["tasks"][1]["name"] = "Different task"
    candidate["goal"]["required_tasks"] = [{"target": "sample"}]
    assert outcomes(score_stage(candidate, [], annotated))["edge"] == "review"
    candidate["tasks"] = "unreadable task array"
    assert outcomes(score_stage(candidate, [], annotated))["expected-task"] == "review"


def test_diagnostics_detect_duplicates_false_cascading_and_missed_findings():
    annotated = reference(
        entities=[{"key": "maria", "section": "agents", "aliases": ["Maria"]}],
        diagnostics=[
            {"key": "role-gap", "kind": "unsupported_vocabulary", "entity": "maria", "path": "roles",
             "message_contains": ["field lead"]},
            {"key": "false-id", "kind": "missing_information", "entity": "maria", "path": "id", "expected": "false"},
            {"key": "cascading-role", "kind": "technical_validation", "entity": "maria", "path": "roles",
             "expected": "cascade", "cascade_of": "role-gap"},
            {"key": "assignment", "kind": "unsupported_relationship", "message_contains": ["assigned"]},
            {"key": "uncertain", "kind": "ambiguity", "review": "Ambiguity is unresolved."},
        ],
    )
    candidate = {"agents": [{"id": "bot", "name": "Atlas"}, {"name": "Maria"}]}
    diagnostics = [
        {"kind": "unsupported_vocabulary", "path": "scenario.agents[1].roles[0]", "message": "Field lead has no match."},
        {"kind": "unsupported_vocabulary", "path": "agents.1.roles.0", "message": "Field lead has no match."},
        {"kind": "missing_information", "path": "agents.1.id", "message": "No ID supplied."},
        {"kind": "technical_validation", "path": "agents.1.roles", "message": "Role is required."},
        {"kind": "structural", "path": "agents", "message": "A different finding needs review."},
    ]
    score = score_stage(candidate, diagnostics, annotated, stage="recovered")
    assert outcomes(score) == {
        "maria": "match", "role-gap": "expected_detected", "false-id": "false_finding",
        "cascading-role": "cascade", "assignment": "expected_missing", "uncertain": "review",
    }
    observed_diagnostics = [row for row in score["rows"] if row["axis"] == "diagnostics" and row["key"] is None]
    assert [row["outcome"] for row in observed_diagnostics] == ["duplicate", "review"]


def test_unreadable_or_overlapping_diagnostic_annotations_are_unscored():
    annotated = reference(diagnostics=[
        {"key": "missing-evidence", "kind": "missing_information", "message_contains": ["reading"]},
        {"key": "specific-evidence", "kind": "missing_information", "message_contains": ["stream reading"]},
    ])
    for diagnostics in (None, [{}], [{"kind": "missing_information", "message": "Missing stream reading."}]):
        assert outcomes(score_stage({}, diagnostics, annotated)) == {"missing-evidence": "review", "specific-evidence": "review"}
    assert outcomes(score_stage({}, [], annotated)) == {"missing-evidence": "expected_missing", "specific-evidence": "expected_missing"}
    diagnostics = [{"kind": "missing_information", "message": f"Missing {location} reading."} for location in ("bank", "bed")]
    assert outcomes(score_stage({}, diagnostics, annotated)) == {"missing-evidence": "review", "specific-evidence": "review"}

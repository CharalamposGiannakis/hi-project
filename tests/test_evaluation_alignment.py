from copy import deepcopy

from hi_scenario.evaluation_cases import Reference
from hi_scenario.evaluation_scoring import score_stage


def _row(score, key):
    return next(row for row in score["rows"] if row["key"] == key)


def _summary(score, axis, category):
    return next(item for item in score["summary"] if (item["axis"], item["category"]) == (axis, category))


def test_renamed_entities_and_singletons_do_not_become_omissions():
    reference = Reference(version=1, entities=[
        {"key": "maria", "section": "agents", "aliases": ["Dr. Maria", "Maria"]},
        {"key": "atlas", "section": "agents", "aliases": ["Atlas"]},
        {"key": "goal", "section": "goal", "aliases": ["Assess local environmental conditions"]},
        {"key": "collect", "section": "tasks", "aliases": ["Collect field measurements"]},
    ], mappings=[
        {"key": "task-type", "entity": "collect", "field": "concept", "category": "Task",
         "acceptable": [["DataCollectionTask"]]},
    ], relationships=[
        {"key": "task-required", "source": "goal", "field": "required_tasks", "target": "collect"},
    ])
    original = {
        "agents": [{"id": "person", "name": "Dr. Maria"}, {"id": "atlas", "name": "Atlas"}],
        "goal": {"name": "Assess local environmental conditions", "required_tasks": ["collect"]},
        "tasks": [{"id": "collect", "name": "Collect field measurements", "concept": "DataCollectionTask"}],
    }
    changed = deepcopy(original)
    changed["agents"][0]["name"] = "Maria Rossi"
    changed["goal"]["name"] = "Assess environmental conditions"
    changed["tasks"][0]["name"] = "Collecting field measurements"

    renamed = score_stage(changed, [], reference)
    assert _row(renamed, "maria")["outcome"] == "review"
    assert _row(renamed, "maria")["observed"] == [{"path": "agents.0", "name": "Maria Rossi"}]
    assert _row(renamed, "atlas")["outcome"] == "match"
    assert _row(renamed, "goal")["outcome"] == "match"
    assert _row(renamed, "collect")["outcome"] == "review"
    assert _row(renamed, "task-required")["outcome"] == "blocked"
    assert _row(renamed, "task-type")["outcome"] == "blocked"

    changed["tasks"].clear()
    changed["agents"].pop(0)
    missing = score_stage(changed, [], reference)
    assert _row(missing, "maria")["outcome"] == _row(missing, "collect")["outcome"] == "omission"
    assert _row(missing, "task-required")["outcome"] == "blocked"
    assert _row(missing, "task-type")["outcome"] == "blocked"
    before = score_stage(original, [], reference)
    for axis, category in (("relationships", "required_tasks"), ("mappings", "Task")):
        assert _summary(before, axis, category)["reference_items"] == 1
        coverage = _summary(missing, axis, category)
        assert coverage["reference_items"] == coverage["blocked_reference_items"] == 1
        assert coverage["scored_reference_items"] == coverage["review_reference_items"] == 0


def test_label_references_are_unresolved_until_recovery_supplies_an_id():
    reference = Reference(version=1, entities=[
        {"key": "goal", "section": "goal"},
        {"key": "collect", "section": "tasks", "aliases": ["Collect field measurements"]},
    ], relationships=[
        {"key": "task-required", "source": "goal", "field": "required_tasks", "target": "collect"},
    ])
    candidate = {
        "tasks": [{"id": "measure", "name": "Collect field measurements"}],
        "goal": {"name": "Study", "required_tasks": ["Collect field measurements"]},
    }
    score = score_stage(candidate, [], reference)
    assert _row(score, "task-required")["outcome"] == "unresolved_reference"
    assert _summary(score, "relationships", "required_tasks")["observation_items"] == 0

    candidate["goal"]["required_tasks"] = ["measure"]
    assert _row(score_stage(candidate, [], reference), "task-required")["outcome"] == "match"
    candidate["goal"]["required_tasks"] = []
    assert _row(score_stage(candidate, [], reference), "task-required")["outcome"] == "omission"

    candidate["goal"]["required_tasks"] = ["dangling"]
    score = score_stage(candidate, [], reference)
    assert _row(score, "task-required")["outcome"] == "review"
    assert _summary(score, "relationships", "required_tasks")["observation_outcomes"] == {"unresolved_reference": 1}


def test_partial_slots_allow_reviewable_extras_and_alternatives_alongside_abstention():
    reference = Reference(version=1, mappings=[
        {"key": "constraints", "field": "team_constraints", "category": "Constraint", "partial": True,
         "acceptable": [["TransparencyConstraint"], ["PrivacyConstraint"]], "abstention": "missing_information"},
    ])
    accepted_with_extra = score_stage(
        {"team_constraints": ["TransparencyConstraint", "FairnessConstraint"]}, [], reference,
    )
    assert _row(accepted_with_extra, "constraints")["outcome"] == "correct_fill"
    extra, = [row for row in accepted_with_extra["rows"] if row["key"] is None]
    assert extra["outcome"] == "review"
    assert extra["observed"]["value"] == "FairnessConstraint"
    assert _summary(accepted_with_extra, "mappings", "Constraint")["reference_outcomes"] == {"correct_fill": 1}

    for values, expected in (
        (["PrivacyConstraint"], "correct_fill"),
        ([], "correct_abstention"),
        (["FairnessConstraint"], "avoidable_omission"),
        (["TransparencyConstraint", "AccountabilityConstraint"], "wrong_fill"),
        (["TransparencyConstraint", "AIAssistantRole"], "wrong_fill"),
    ):
        score = score_stage({"team_constraints": values}, [], reference)
        assert _row(score, "constraints")["outcome"] == expected


def test_stage_specific_entities_do_not_compete_for_a_singleton():
    reference = Reference(version=1, entities=[
        {"key": "model-goal", "section": "goal", "stage": "model"},
        {"key": "recovered-goal", "section": "goal", "stage": "recovered"},
    ])
    candidate = {"goal": {"name": "Study"}}
    for stage in ("model", "recovered"):
        row, = score_stage(candidate, [], reference, stage=stage)["rows"]
        assert (row["key"], row["outcome"]) == (f"{stage}-goal", "match")

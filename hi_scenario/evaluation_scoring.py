"""Score explicit reference annotations without assuming a complete gold standard."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from unicodedata import normalize

from .evaluation_cases import EntityAnnotation, MappingAnnotation, Reference, RelationshipAnnotation, Stage, _terms
from .evaluation_diagnostics import assess_diagnostics
from .interpretation import _category_for_path, _REFERENCE_FIELDS, _SCHEMA


@dataclass(frozen=True)
class Candidate:
    section: str
    path: str
    data: dict

    @property
    def identifier(self) -> str | None:
        value = self.data.get("id")
        return value if isinstance(value, str) and value.strip() else None

    @property
    def has_content(self) -> bool:
        return any(value for field, value in self.data.items() if field != "id")

    def observation(self) -> dict:
        return {"path": self.path, "name": self.data.get("name")}


@dataclass
class Alignment:
    candidates: list[Candidate]
    match: Candidate | None = None
    review: str | None = None
    blocked: str | None = None


def _words(value: object) -> tuple[str, ...]:
    if not isinstance(value, str):
        return ()
    words = normalize("NFKC", value).casefold()
    return tuple(re.findall(r"[^\W_]+", words))


def _records(scenario: dict) -> dict[str, list[Candidate]]:
    records: dict[str, list[Candidate]] = defaultdict(list)
    for section, field in _SCHEMA["properties"].items():
        value = scenario.get(section)
        if field.get("items", {}).get("$ref") and isinstance(value, list):
            records[section] = [Candidate(section, f"{section}.{index}", item)
                                for index, item in enumerate(value) if isinstance(item, dict)]
        elif isinstance(value, dict) and ("$ref" in field or "anyOf" in field):
            records[section] = [Candidate(section, section, value)]
    return records


def _values(value: object) -> list:
    if isinstance(value, list):
        return value
    if value is None or (isinstance(value, str) and not value.strip()):
        return []
    return [value]


def _text_match(candidate: Candidate, entity: EntityAnnotation) -> bool:
    if entity.expected and "items" not in _SCHEMA["properties"][entity.section]:
        # A positive singleton annotation identifies the sole structural slot.
        return candidate.has_content
    record = candidate.data
    name = _words(record.get("name"))
    return (candidate.has_content
            and (not entity.aliases or (bool(name) and any(name == _words(alias) for alias in entity.aliases)))
            and all(_words(value) and _words(record.get(field)) == _words(value) for field, value in entity.identity.items()))


def _align(entities: list[EntityAnnotation], records: dict, scenario: dict) -> tuple[dict[str, Alignment], dict]:
    ids = {section: Counter(item.identifier for item in candidates if item.identifier)
           for section, candidates in records.items()}
    alignments = {
        entity.key: Alignment([item for item in records[entity.section] if _text_match(item, entity)], review=entity.review)
        for entity in entities
    }
    pending = {entity.key: entity for entity in entities if not entity.review}
    claimed = set()
    # Resolve independent identities first so dependent records can use their stage-local links.
    while pending:
        ready = {}
        for key, entity in pending.items():
            anchors = {field: [alignments[target].match for target in _values(targets)]
                       for field, targets in entity.links.items()}
            if any(anchor is None or not anchor.identifier or ids[anchor.section][anchor.identifier] != 1
                   for values in anchors.values() for anchor in values):
                continue
            ready[key] = [candidate for candidate in alignments[key].candidates
                          if all(all(anchor.identifier in _values(candidate.data.get(field)) for anchor in values)
                                 for field, values in anchors.items())]
        candidates_per_path = Counter(candidate.path for candidates in ready.values() for candidate in candidates)
        matches = {key: candidates[0] for key, candidates in ready.items()
                   if len(candidates) == 1 and candidates_per_path[candidates[0].path] == 1
                   and candidates[0].path not in claimed}
        if not matches:
            for key, entity in pending.items():
                alignment = alignments[key]
                if key not in ready and alignment.candidates:
                    alignment.blocked = "A link needed to identify the record is unavailable or unresolved."
                elif ready.get(key):
                    alignment.review = "More than one entity alignment is possible."
                elif _malformed_section(scenario.get(entity.section), entity.section):
                    alignment.review = "The entity section contains unreadable records."
                if key in ready and ready[key]:
                    alignment.candidates = ready[key]
                elif not alignment.review and not alignment.blocked:
                    alternatives = [candidate for candidate in records[entity.section]
                                    if candidate.has_content and candidate.path not in claimed]
                    if alternatives:
                        alignment.candidates = alternatives
                        alignment.review = "Unaligned records in this section may refer to this entity."
                    else:
                        alignment.candidates = []
            break
        for key, match in matches.items():
            alignments[key].candidates = [match]
            alignments[key].match = match
            claimed.add(match.path)
            del pending[key]
    return alignments, ids


def _malformed_section(value: object, section: str) -> bool:
    if value is None:
        return False
    if "items" in _SCHEMA["properties"][section]:
        return not isinstance(value, list) or any(not isinstance(item, dict) for item in value)
    return not isinstance(value, dict)


def _row(axis, category, outcome, annotation=None, *, observed=None, reason=None) -> dict:
    return {
        "axis": axis, "category": category, "key": annotation.key if annotation else None,
        "outcome": outcome, "reason": reason, "observed": observed,
        "evidence": annotation.evidence if annotation else None,
    }


def _entity_rows(entities: list[EntityAnnotation], records: dict, alignments: dict) -> list[dict]:
    rows = []
    mentioned = set()
    for entity in entities:
        alignment = alignments[entity.key]
        mentioned.update(item.path for item in alignment.candidates)
        if alignment.review:
            outcome = "review"
        elif alignment.blocked:
            outcome = "blocked"
        elif entity.expected:
            outcome = "match" if alignment.match else "omission"
        else:
            outcome = "unexpected" if alignment.match else "correct_absence"
        rows.append(_row("entities", entity.section, outcome, entity, reason=alignment.review or alignment.blocked,
                         observed=[item.observation() for item in alignment.candidates]))
    rows.extend(_row("entities", item.section, "review", observed=item.observation(),
                     reason="Observed entity has no reference annotation.")
                for candidates in records.values() for item in candidates if item.has_content and item.path not in mentioned)
    return rows


def _relationship_match(values: list, target: Candidate, candidates: list[Candidate], ids: Counter) -> tuple[str, str | None, list]:
    if target.identifier is not None and ids[target.identifier] == 1 and target.identifier in values:
        return "present", None, [target.identifier]
    intended = []
    ambiguous = False
    for value in values:
        if not isinstance(value, str) or not value.strip():
            ambiguous = True
        elif ids[value]:
            if value == target.identifier:
                intended.append(value)
        else:
            # A label suggests the intended target, but does not act as an ID.
            words = _words(value)
            targets = [candidate.path for candidate in candidates
                       if words and words == _words(candidate.data.get("name"))]
            if targets == [target.path]:
                intended.append(value)
            elif not targets or target.path in targets:
                ambiguous = True
    if intended:
        return "unresolved_reference", "A supplied reference points to this target but does not resolve to a unique ID.", intended
    if ambiguous:
        return "review", "A supplied reference could not be resolved or attributed to a target.", []
    return "absent", None, []


def _relationship_rows(
    relationships: list[RelationshipAnnotation], records: dict, alignments: dict, ids: dict,
) -> list[dict]:
    rows = []
    annotated = set()
    for relationship in relationships:
        source = alignments[relationship.source].match
        target = alignments[relationship.target].match
        value = source.data.get(relationship.field) if source else None
        reason = relationship.review
        if reason:
            outcome = "review"
        elif source is None or target is None:
            outcome = "blocked"
            reason = "Both endpoints must align before this relationship can be assessed."
        else:
            relation, reason, accounted_for = _relationship_match(
                _values(value), target, records[target.section], ids[target.section],
            )
            annotated.update((source.path, relationship.field, item) for item in accounted_for)
            if relation == "present":
                outcome = "match" if relationship.expected else "unexpected"
            elif relation == "absent":
                outcome = "omission" if relationship.expected else "correct_absence"
            else:
                outcome = relation
        rows.append(_row("relationships", relationship.field, outcome, relationship, observed=value, reason=reason))
    for section, fields in _REFERENCE_FIELDS.items():
        for source in records[section]:
            for field, target_section in fields.items():
                for value in _values(source.data.get(field)):
                    if isinstance(value, str) and (source.path, field, value) in annotated:
                        continue
                    resolved = isinstance(value, str) and ids.get(target_section, {}).get(value) == 1
                    reason = ("Observed relationship has no reference annotation." if resolved else
                              "Observed relationship does not resolve to a unique target ID.")
                    outcome = "review" if resolved else "unresolved_reference"
                    rows.append(_row("relationships", field, outcome, reason=reason,
                                     observed={"path": f"{source.path}.{field}", "value": value}))
    return rows


def _partial_mapping(mapping: MappingAnnotation, observed: list[str]) -> tuple[str, set[str]]:
    values = set(observed)
    alternatives = [set(choice) for choice in mapping.acceptable]
    satisfied = [choice for choice in alternatives if choice <= values]
    studied_values = set().union(*(satisfied or alternatives))
    approved = _terms(mapping.category)
    outside_category = values - approved
    unreviewed = (values & approved) - studied_values
    if outside_category:
        outcome = "wrong_fill"
    else:
        outcome = "correct_fill" if satisfied else "avoidable_omission"
    return outcome, unreviewed


def _mapping_rows(
    mappings: list[MappingAnnotation], scenario: dict | None, records: dict, alignments: dict, diagnostics,
) -> list[dict]:
    rows = []
    annotated = set()
    for mapping in mappings:
        entity = alignments[mapping.entity].match if mapping.entity is not None else None
        owner = entity.data if entity else scenario if mapping.entity is None else None
        value = owner.get(mapping.field) if owner is not None else None
        owner_path = entity.path if entity else ""
        reason = mapping.review
        if owner is not None:
            annotated.add((owner_path, mapping.field))
        values = _values(value)
        valid = all(isinstance(item, str) and item.strip() for item in values)
        unreviewed = set()
        if reason:
            outcome = "review"
        elif owner is None:
            outcome = "blocked"
            reason = "The record containing this mapping did not align."
        elif not values:
            outcome = "correct_abstention" if mapping.abstention else "avoidable_omission"
        elif valid and mapping.partial:
            outcome, unreviewed = _partial_mapping(mapping, values)
        elif valid and any(set(values) == set(option) for option in mapping.acceptable):
            outcome = "correct_fill"
        else:
            outcome = "wrong_fill"
        row = _row("mappings", mapping.category, outcome, mapping, observed=value, reason=reason or mapping.abstention)
        if outcome == "correct_abstention":
            row["abstention_reporting"] = diagnostics.abstention(mapping, owner_path)
        rows.append(row)
        path = f"{owner_path}.{mapping.field}".lstrip(".")
        for item in sorted(unreviewed):
            rows.append(_row("mappings", mapping.category, "review", reason="Additional value in a partially annotated slot.",
                             observed={"path": path, "value": item, "mapping": mapping.key}))
    owners = [("", scenario or {})]
    owners.extend((item.path, item.data) for candidates in records.values() for item in candidates)
    for path, owner in owners:
        for field in sorted(owner):
            field_path = f"{path}.{field}" if path else field
            category = _category_for_path(field_path)
            if category and (path, field) not in annotated and _values(owner[field]):
                rows.append(_row("mappings", category, "review", reason="Observed mapping has no reference annotation.",
                                 observed={"path": field_path, "value": owner[field]}))
    return rows


def _summaries(rows: list[dict]) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        groups[(row["axis"], row["category"])].append(row)
    summaries = []
    for (axis, category), group in sorted(groups.items()):
        annotated = [row for row in group if row["key"] is not None]
        reference_counts = Counter(row["outcome"] for row in annotated)
        observation_counts = Counter(row["outcome"] for row in group if row["key"] is None)
        reviewed = reference_counts["review"]
        blocked = reference_counts["blocked"]
        coverage = {
            "axis": axis, "category": category, "reference_items": len(annotated),
            "scored_reference_items": len(annotated) - reviewed - blocked,
            "review_reference_items": reviewed, "blocked_reference_items": blocked,
            "observation_items": len(group) - len(annotated),
            "outcomes": dict(sorted((reference_counts + observation_counts).items())),
            "reference_outcomes": dict(sorted(reference_counts.items())),
            "observation_outcomes": dict(sorted(observation_counts.items())),
        }
        reporting = Counter(row["abstention_reporting"] for row in group if "abstention_reporting" in row)
        if reporting:
            coverage["abstention_reporting"] = dict(sorted(reporting.items()))
        summaries.append(coverage)
    return summaries


def _anchors(
    reference: Reference, stage: Stage, entities: list[EntityAnnotation],
    relationships: list[RelationshipAnnotation], mappings: list[MappingAnnotation],
) -> list[EntityAnnotation]:
    # An unscored entity can still identify a stage-scoped annotation's dependencies.
    by_key = {item.key: item for item in reference.entities}
    keys = {item.key for item in entities}
    keys.update(endpoint for item in relationships for endpoint in (item.source, item.target))
    keys.update(item.entity for item in mappings if item.entity is not None)
    keys.update(item.entity for item in reference.diagnostics if item.applies_to(stage) and item.entity is not None)
    pending = list(keys)
    while pending:
        for targets in by_key[pending.pop()].links.values():
            for key in _values(targets):
                if key not in keys:
                    keys.add(key)
                    pending.append(key)
    return [item for item in reference.entities if item.key in keys]


def score_stage(
    scenario: dict | None, diagnostics: list | None, reference: Reference,
    *, stage: Stage = "model", provenance: list[dict] | None = None,
) -> dict:
    """Score one successful interpretation stage, preserving unscored observations."""
    records = _records(scenario or {})
    entities = [item for item in reference.entities if item.applies_to(stage)]
    relationships = [item for item in reference.relationships if item.applies_to(stage)]
    mappings = [item for item in reference.mappings if item.applies_to(stage)]
    alignments, ids = _align(_anchors(reference, stage, entities, relationships, mappings), records, scenario or {})
    assessments = assess_diagnostics(scenario, diagnostics, reference, alignments, stage=stage, provenance=provenance)
    rows = [*_entity_rows(entities, records, alignments),
            *_relationship_rows(relationships, records, alignments, ids),
            *_mapping_rows(mappings, scenario, records, alignments, assessments),
            *assessments.rows]
    return {"rows": rows, "summary": _summaries(rows)}

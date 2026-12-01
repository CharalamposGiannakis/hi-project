"""Score explicit reference annotations without assuming a complete gold standard."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import get_args
from unicodedata import normalize

from .evaluation_cases import Reference, _fields
from .interpretation import DiagnosticKind, _category_for_path, _REFERENCE_FIELDS, _SCHEMA


_DIAGNOSTIC_KINDS = get_args(DiagnosticKind)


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


def _text_match(candidate: Candidate, entity) -> bool:
    record = candidate.data
    name = _words(record.get("name"))
    return (candidate.has_content
            and (not entity.aliases or (bool(name) and any(name == _words(alias) for alias in entity.aliases)))
            and all(_words(value) and _words(record.get(field)) == _words(value) for field, value in entity.identity.items()))


def _align(reference: Reference, records: dict, scenario: dict) -> tuple[dict[str, Alignment], dict]:
    ids = {section: Counter(item.identifier for item in candidates if item.identifier)
           for section, candidates in records.items()}
    alignments = {
        entity.key: Alignment([item for item in records[entity.section] if _text_match(item, entity)], review=entity.review)
        for entity in reference.entities
    }
    pending = {entity.key: entity for entity in reference.entities if not entity.review}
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
                    alignment.review = "A linked identity cannot be resolved uniquely."
                elif ready.get(key):
                    alignment.review = "More than one entity alignment is possible."
                elif entity.links and alignment.candidates:
                    alignment.review = "No candidate can be identified by the annotated links."
                elif _malformed_section(scenario.get(entity.section), entity.section):
                    alignment.review = "The entity section contains unreadable records."
                if key in ready and ready[key]:
                    alignment.candidates = ready[key]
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


def _entity_rows(reference: Reference, records: dict, alignments: dict) -> list[dict]:
    rows = []
    mentioned = set()
    for entity in reference.entities:
        alignment = alignments[entity.key]
        mentioned.update(item.path for item in alignment.candidates)
        if alignment.review:
            outcome = "review"
        elif entity.expected:
            outcome = "match" if alignment.match else "omission"
        else:
            outcome = "unexpected" if alignment.match else "correct_absence"
        rows.append(_row("entities", entity.section, outcome, entity, reason=alignment.review,
                         observed=[item.observation() for item in alignment.candidates]))
    rows.extend(_row("entities", item.section, "review", observed=item.observation(),
                     reason="Observed entity has no reference annotation.")
                for candidates in records.values() for item in candidates if item.has_content and item.path not in mentioned)
    return rows


def _relationship_rows(reference: Reference, records: dict, alignments: dict, ids: dict) -> list[dict]:
    rows = []
    annotated = set()
    for relationship in reference.relationships:
        source = alignments[relationship.source].match
        target = alignments[relationship.target].match
        value = source.data.get(relationship.field) if source else None
        values = _values(value)
        reason = relationship.review
        present = False
        if source and target and target.identifier and ids[target.section][target.identifier] == 1:
            annotated.add((source.path, relationship.field, target.identifier))
            present = target.identifier in values
            if not present and not all(isinstance(item, str) and item.strip() for item in values):
                reason = reason or "Unreadable references prevent determining whether this relationship was reported."
        elif not reason:
            reason = "Both relationship endpoints must be identifiable with a unique target ID."
        if reason:
            outcome = "review"
        elif relationship.expected:
            outcome = "match" if present else "omission"
        else:
            outcome = "unexpected" if present else "correct_absence"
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
                    rows.append(_row("relationships", field, "review", reason=reason,
                                     observed={"path": f"{source.path}.{field}", "value": value}))
    return rows


def _mapping_rows(reference: Reference, scenario: dict | None, records: dict, alignments: dict) -> list[dict]:
    rows = []
    annotated = set()
    for mapping in reference.mappings:
        entity = alignments[mapping.entity].match if mapping.entity is not None else None
        owner = entity.data if entity else scenario if mapping.entity is None else None
        value = owner.get(mapping.field) if owner is not None else None
        reason = mapping.review
        if owner is None:
            reason = reason or "The record containing this mapping did not align."
        else:
            annotated.add((entity.path if entity else "", mapping.field))
        values = _values(value)
        valid = all(isinstance(item, str) and item.strip() for item in values)
        if reason:
            outcome = "review"
        elif not values:
            outcome = "correct_abstention" if mapping.abstention else "avoidable_omission"
        elif valid and any(set(values) == set(option) for option in mapping.acceptable):
            outcome = "correct_fill"
        else:
            outcome = "wrong_fill"
        rows.append(_row("mappings", mapping.category, outcome, mapping, observed=value,
                         reason=reason or mapping.abstention))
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


def _path(value: str) -> str:
    return re.sub(r"\[(\d+)\]", r".\1", value.strip()).removeprefix("scenario.")


def _is_leaf_list(path: str) -> bool:
    parts = [part for part in path.split(".") if not part.isdecimal()]
    if len(parts) == 1:
        definition = _fields(None).get(parts[0], {})
    elif len(parts) == 2 and parts[0] in _SCHEMA["properties"]:
        try:
            definition = _fields(parts[0]).get(parts[1], {})
        except KeyError:
            return False
    else:
        return False
    array = next((option for option in definition.get("anyOf", []) if option.get("type") == "array"), definition)
    return array.get("items", {}).get("type") == "string"


def _diagnostic_matches(note: dict, annotation, entity: Candidate | None) -> bool:
    if note["kind"] != annotation.kind or not all(fragment.casefold() in note["message"].casefold()
                                                  for fragment in annotation.message_contains):
        return False
    observed_path = _path(note["path"]) if isinstance(note.get("path"), str) else None
    if annotation.path is None:
        return entity is None or (observed_path is not None and
                                  (observed_path == entity.path or observed_path.startswith(f"{entity.path}.")))
    expected_path = ".".join(part for part in (entity.path if entity else "", _path(annotation.path)) if part)
    if observed_path is None:
        return False
    suffix = observed_path.removeprefix(f"{expected_path}.")
    return observed_path == expected_path or (suffix != observed_path and suffix.isdecimal() and _is_leaf_list(expected_path))


def _diagnostic_rows(reference: Reference, notes: list | None, alignments: dict) -> list[dict]:
    rows = []
    notes_by_signature = {}
    invalid = False
    for note in notes or []:
        if (not isinstance(note, dict) or note.get("kind") not in _DIAGNOSTIC_KINDS
                or not isinstance(note.get("message"), str) or not note["message"].strip()
                or (note.get("path") is not None and not isinstance(note["path"], str))):
            invalid = True
            rows.append(_row("diagnostics", "unreadable", "review", observed=note,
                             reason="Observed finding does not have a usable kind, message and path."))
            continue
        signature = (note["kind"], _path(note["path"]) if note.get("path") else None, note["message"].strip())
        if signature in notes_by_signature:
            rows.append(_row("diagnostics", note["kind"], "duplicate", observed=note,
                             reason="Repeated finding with the same kind, path and message."))
        else:
            notes_by_signature[signature] = note
    matches = {}
    reasons = {}
    for annotation in reference.diagnostics:
        entity = alignments[annotation.entity].match if annotation.entity is not None else None
        reason = annotation.review
        if notes is None:
            reason = reason or "A diagnostics list is unavailable at this stage."
        if annotation.entity is not None and entity is None:
            reason = reason or "The entity for this finding did not align."
            matches[annotation.key] = []
        else:
            matches[annotation.key] = [signature for signature, note in notes_by_signature.items()
                                       if _diagnostic_matches(note, annotation, entity)]
        reasons[annotation.key] = reason
    counts = Counter(signature for matches_for_item in matches.values() for signature in matches_for_item)
    for annotation in reference.diagnostics:
        observed = matches[annotation.key]
        reason = reasons[annotation.key]
        if not reason and any(counts[signature] > 1 for signature in observed):
            reason = "A finding matches more than one diagnostic annotation."
        if not reason and len(observed) > 1:
            reason = "More than one distinct finding matches this annotation."
        if not reason and not observed and invalid:
            reason = "Unreadable findings prevent determining whether this finding was reported."
        if reason:
            outcome = "review"
        elif annotation.expected == "expected":
            outcome = "expected_detected" if observed else "expected_missing"
        elif annotation.expected == "false":
            outcome = "false_finding" if observed else "correct_absence"
        else:
            outcome = "cascade" if observed else "correct_absence"
        rows.append(_row("diagnostics", annotation.kind, outcome, annotation, reason=reason or annotation.cascade_of,
                         observed=[notes_by_signature[signature] for signature in observed]))
    rows.extend(_row("diagnostics", note["kind"], "review", observed=note,
                     reason="Observed finding has no reference annotation.")
                for signature, note in notes_by_signature.items() if not counts[signature])
    return rows


def _summaries(rows: list[dict]) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        groups[(row["axis"], row["category"])].append(row)
    summaries = []
    for (axis, category), group in sorted(groups.items()):
        annotated = [row for row in group if row["key"] is not None]
        reviewed = sum(row["outcome"] == "review" for row in annotated)
        summaries.append({
            "axis": axis, "category": category, "reference_items": len(annotated),
            "scored_reference_items": len(annotated) - reviewed, "review_reference_items": reviewed,
            "observation_items": len(group) - len(annotated),
            "outcomes": dict(sorted(Counter(row["outcome"] for row in group).items())),
        })
    return summaries


def score_stage(scenario: dict | None, diagnostics: list | None, reference: Reference) -> dict:
    """Score one successful interpretation stage, preserving unscored observations."""
    records = _records(scenario or {})
    alignments, ids = _align(reference, records, scenario or {})
    rows = [*_entity_rows(reference, records, alignments),
            *_relationship_rows(reference, records, alignments, ids),
            *_mapping_rows(reference, scenario, records, alignments),
            *_diagnostic_rows(reference, diagnostics, alignments)]
    return {"rows": rows, "summary": _summaries(rows)}

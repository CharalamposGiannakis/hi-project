"""Match diagnostic evidence without treating unconfirmed paraphrases as misses."""

import re
from collections import Counter
from dataclasses import dataclass
from typing import get_args
from unicodedata import normalize

from .evaluation_cases import DiagnosticAnnotation, MappingAnnotation, Reference, Stage, _fields
from .interpretation import DiagnosticKind, _SCHEMA


_KINDS = get_args(DiagnosticKind)
_LIST_SECTIONS = {key for key, definition in _SCHEMA["properties"].items() if definition.get("items", {}).get("$ref")}
_BRACKET = re.compile(r"""\[\s*(?:"([^"]+)"|'([^']+)'|([^]\s]+))\s*\]""")


def _path(value: str) -> str:
    path = _BRACKET.sub(lambda match: "." + next(part for part in match.groups() if part is not None), value.strip())
    return path.removeprefix("$.").removeprefix("scenario.")


def _words(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", normalize("NFKC", value).casefold()))


def _leaf_list(path: str) -> bool:
    parts = path.split(".")
    if len(parts) == 3 and parts[0] in _LIST_SECTIONS and parts[1].isdecimal():
        parts.pop(1)
    if len(parts) == 1:
        definition = _fields(None).get(parts[0], {})
    elif len(parts) == 2 and parts[0] in _SCHEMA["properties"] and not parts[1].isdecimal():
        try:
            definition = _fields(parts[0]).get(parts[1], {})
        except KeyError:
            return False
    else:
        return False
    array = next((option for option in definition.get("anyOf", []) if option.get("type") == "array"), definition)
    return array.get("items", {}).get("type") == "string"


def _at_path(path: str, expected: str, *, descendants: bool = False) -> bool:
    if path == expected:
        return True
    suffix = path.removeprefix(expected + ".")
    return suffix != path and (descendants or (suffix.isdecimal() and _leaf_list(expected)))


@dataclass(frozen=True)
class _Location:
    raw: str | None
    paths: tuple[str, ...]


def _location(value: str | None, scenario: dict) -> _Location:
    if not value or not (path := _path(value)):
        return _Location(None, ())
    section, sep, remainder = path.partition(".")
    if section not in _LIST_SECTIONS or not sep:
        return _Location(path, (path,))
    selector, sep, tail = remainder.partition(".")
    records = scenario.get(section)
    if not isinstance(records, list):
        return _Location(path, ())
    positions = [
        index for index, record in enumerate(records)
        if isinstance(record, dict) and (record.get("id") == selector or str(index) == selector)
    ]
    return _Location(path, tuple(f"{section}.{index}{sep}{tail}" for index in positions))


@dataclass(frozen=True)
class _Finding:
    index: int
    note: dict
    location: _Location
    provenance: dict | None

    def contains(self, fragments: list[str]) -> bool:
        fields = [_words(value) for key in ("message", "term") if isinstance(value := self.note.get(key), str)]
        return all(
            (phrase := _words(fragment)) and any(re.search(r"(?<!\w)" + re.escape(phrase), field) for field in fields)
            for fragment in fragments
        )


@dataclass(frozen=True)
class _Expectation:
    annotation: DiagnosticAnnotation
    path: str | None
    descendants: bool = False

    def exact(self, finding: _Finding) -> bool:
        return (finding.note["kind"] == self.annotation.kind and finding.contains(self.annotation.message_contains)
                and (self.path is None or (
                    len(finding.location.paths) == 1
                    and _at_path(finding.location.paths[0], self.path, descendants=self.descendants)
                )))

    def plausible(self, finding: _Finding) -> bool:
        if finding.note["kind"] != self.annotation.kind:
            return False
        if self.path is None:
            return True
        location = finding.location
        if any(_at_path(path, self.path, descendants=self.descendants) for path in location.paths):
            return True
        if not location.raw:
            return finding.contains(self.annotation.message_contains)
        parts = location.raw.split(".")
        expected = self.path.split(".")
        # A stale or unresolved record selector cannot confirm a slot-level match.
        return (not location.paths and len(parts) >= 3 and len(expected) >= 3
                and parts[0] == expected[0] and parts[0] in _LIST_SECTIONS
                and parts[2] == expected[2] and finding.contains(self.annotation.message_contains))


@dataclass(frozen=True)
class _Assessment:
    expectation: _Expectation
    outcome: str
    findings: list[_Finding]


@dataclass(frozen=True)
class DiagnosticAssessment:
    rows: list[dict]
    _findings: list[_Finding]
    _assessments: list[_Assessment]
    _unreadable: set[str | None]
    _unavailable: bool

    def abstention(self, mapping: MappingAnnotation, owner_path: str) -> str:
        """Check evidence for a correct abstention at this mapping's specific slot."""
        expected_path = ".".join(part for part in (owner_path, mapping.field) if part)
        relevant = [
            item for item in self._assessments
            if item.expectation.annotation.kind == mapping.abstention
            and item.expectation.path is not None
            and _at_path(item.expectation.path, expected_path)
        ]
        excluded = {
            finding.index for item in relevant if item.outcome in ("false_finding", "cascade")
            for finding in item.findings
        }
        defined = any(item.expectation.annotation.expected == "expected" for item in relevant)
        confirmed = {
            finding.index for item in relevant if item.outcome == "expected_detected"
            for finding in item.findings
        }
        ambiguous = {
            finding.index for item in relevant if item.outcome == "review" for finding in item.findings
        }
        uncertain = self._unavailable or None in self._unreadable or mapping.abstention in self._unreadable
        for finding in self._findings:
            if finding.note["kind"] != mapping.abstention or finding.index in excluded:
                continue
            if not defined and finding.location.raw is None:
                uncertain = True
            if not any(_at_path(path, expected_path) for path in finding.location.paths):
                continue
            category = finding.note.get("category")
            if (len(finding.location.paths) == 1 and (category is None or category == mapping.category)
                    and finding.index not in ambiguous
                    and (not defined or finding.index in confirmed)):
                return "reported"
            uncertain = True
        return "review" if uncertain or ambiguous else "silent"


def _row(category: str, outcome: str, annotation: DiagnosticAnnotation | None = None, **evidence) -> dict:
    return {
        "axis": "diagnostics", "category": category, "key": annotation.key if annotation else None,
        "outcome": outcome, "reason": None, "observed": None, "evidence": annotation.evidence if annotation else None,
        **evidence,
    }


def _findings(
    notes: list | None, scenario: dict, provenance: list[dict] | None,
) -> tuple[list[dict], list[_Finding], set[str | None]]:
    origins = {entry["index"]: entry for entry in provenance or []}
    rows, findings, unreadable = [], [], set()
    seen = set()
    for index, note in enumerate(notes or []):
        kind = note.get("kind") if isinstance(note, dict) else None
        if (kind not in _KINDS or not isinstance(note.get("message"), str) or not note["message"].strip()
                or (note.get("path") is not None and not isinstance(note["path"], str))):
            unreadable.add(kind if kind in _KINDS else None)
            rows.append(_row("unreadable", "review", observed=note, observed_provenance=origins.get(index),
                             reason="Observed finding does not have a usable kind, message and path."))
            continue
        location = _location(note.get("path"), scenario)
        path_key = location.paths[0] if len(location.paths) == 1 else location.raw
        term, category = (note.get(key) if isinstance(note.get(key), str) else None for key in ("term", "category"))
        signature = (kind, path_key, note["message"].strip(), term, category)
        if signature in seen:
            rows.append(_row(kind, "duplicate", observed=note, observed_provenance=origins.get(index),
                             reason="Repeated finding with the same kind, path, message and structured evidence."))
        else:
            findings.append(_Finding(index, note, location, origins.get(index)))
            seen.add(signature)
    return rows, findings, unreadable


def assess_diagnostics(
    scenario: dict | None, notes: list | None, reference: Reference, alignments: dict, *,
    stage: Stage, provenance: list[dict] | None = None,
) -> DiagnosticAssessment:
    """Assess one stage and keep competing or loosely supported matches visible for review."""
    scenario = scenario or {}
    rows, findings, unreadable = _findings(notes, scenario, provenance)
    candidates = []
    for annotation in reference.diagnostics:
        if not annotation.applies_to(stage):
            continue
        alignment = alignments[annotation.entity] if annotation.entity is not None else None
        entity = alignment.match if alignment is not None else None
        base = entity.path if entity is not None else None
        path = ".".join(part for part in (base, _path(annotation.path) if annotation.path else None) if part) or None
        if base is None and path is not None:
            location = _location(path, scenario)
            if len(location.paths) == 1:
                path = location.paths[0]
        expectation = _Expectation(annotation, path, descendants=base is not None and annotation.path is None)
        if alignment is not None and entity is None:
            rows.append(_row(
                annotation.kind, "review" if annotation.review else "blocked", annotation,
                reason=annotation.review or "The entity for this finding did not align.",
            ))
            continue
        candidates.append((expectation, [finding for finding in findings if expectation.exact(finding)]))

    claims = Counter(finding.index for _, matches in candidates for finding in matches)
    reserved = {matches[0].index for _, matches in candidates if len(matches) == 1 and claims[matches[0].index] == 1}
    used = set()
    assessments = []
    for expectation, matches in candidates:
        annotation = expectation.annotation
        reason = annotation.review
        if not reason and notes is None:
            reason = "A diagnostics list is unavailable at this stage."
        if not reason and matches and (len(matches) > 1 or claims[matches[0].index] > 1):
            reason = "More than one diagnostic alignment is possible."
        observed = matches
        if not matches:
            observed = [finding for finding in findings
                        if finding.index not in reserved and expectation.plausible(finding)]
            if observed:
                reason = reason or "A finding may address this annotation, but its wording or path needs review."
            elif None in unreadable or annotation.kind in unreadable:
                reason = reason or "Unreadable findings prevent determining whether this finding was reported."
        if (not reason and annotation.expected == "cascade" and matches and matches[0].provenance
                and matches[0].provenance.get("source") != "backend"):
            reason = "The observed finding came from the model. The annotation describes a backend cascade."
        if reason:
            outcome = "review"
        elif annotation.expected == "expected":
            outcome = "expected_detected" if matches else "expected_missing"
        elif annotation.expected == "false":
            outcome = "false_finding" if matches else "correct_absence"
        else:
            outcome = "cascade" if matches else "correct_absence"
        rows.append(_row(
            annotation.kind, outcome, annotation, reason=reason,
            observed=[finding.note for finding in observed],
            observed_provenance=[finding.provenance for finding in observed],
            cascade_of=annotation.cascade_of,
        ))
        assessments.append(_Assessment(expectation, outcome, observed))
        used.update(finding.index for finding in observed)
    rows.extend(_row(finding.note["kind"], "review", observed=finding.note, observed_provenance=finding.provenance,
                     reason="Observed finding has no reference annotation.")
                for finding in findings if finding.index not in used)
    return DiagnosticAssessment(rows, findings, assessments, unreadable, notes is None)

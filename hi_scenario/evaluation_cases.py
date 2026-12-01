"""Versioned inputs for the offline interpretation evaluation harness."""

import json
from functools import cache
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Self, TypeVar

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, ValidationError, model_validator

from .interpretation import DiagnosticKind, InterpretationRequest, _category_for_path, _REFERENCE_FIELDS
from .model import Scenario
from .vocabulary import concepts


_SCHEMA = Scenario.model_json_schema()
Section = Literal[
    "use_case", "goal", "tasks", "agents", "context", "capabilities",
    "executions", "experiments", "evaluations", "interactions",
]
Key = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]*$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Version = Annotated[int, Field(ge=1)]
Stage = Literal["model", "recovered"]
STAGES: tuple[Stage, ...] = ("model", "recovered")


class EvaluationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Annotation(EvaluationInput):
    key: Key
    evidence: Text | None = None
    review: Text | None = None
    stage: Literal["both", "model", "recovered"] = "both"

    def applies_to(self, stage: Stage) -> bool:
        return self.stage in ("both", stage)


class EntityAnnotation(Annotation):
    section: Section
    aliases: list[Text] = Field(default_factory=list)
    identity: dict[Text, Text] = Field(default_factory=dict)
    links: dict[Text, Key | list[Key]] = Field(default_factory=dict)
    expected: bool = True


class RelationshipAnnotation(Annotation):
    source: Key
    field: Text
    target: Key
    expected: bool = True


class MappingAnnotation(Annotation):
    entity: Key | None = None
    field: Text
    category: Text
    acceptable: list[list[Text]] = Field(default_factory=list)
    abstention: Literal["missing_information", "unsupported_vocabulary"] | None = None
    partial: bool = False


class DiagnosticAnnotation(Annotation):
    kind: DiagnosticKind
    entity: Key | None = None
    path: Text | None = None
    message_contains: list[Text] = Field(default_factory=list)
    expected: Literal["expected", "false", "cascade"] = "expected"
    cascade_of: Key | None = None

    @model_validator(mode="after")
    def default_backend_stage(self) -> Self:
        if "stage" not in self.model_fields_set and (self.kind == "technical_validation" or self.expected == "cascade"):
            self.stage = "recovered"
        return self


@cache
def _terms(category: str) -> frozenset[str]:
    return frozenset(term["id"] for term in concepts(category))


def _fields(section: str | None) -> dict:
    if section is None:
        return _SCHEMA["properties"]
    definition = _SCHEMA["properties"][section]
    record = definition.get("items") or next(
        (option for option in definition.get("anyOf", []) if "$ref" in option), definition,
    )
    return _SCHEMA["$defs"][record["$ref"].rsplit("/", 1)[-1]]["properties"]


class Reference(EvaluationInput):
    version: Version
    status: Literal["provisional", "reviewed"] = "provisional"
    entities: list[EntityAnnotation] = Field(default_factory=list)
    relationships: list[RelationshipAnnotation] = Field(default_factory=list)
    mappings: list[MappingAnnotation] = Field(default_factory=list)
    diagnostics: list[DiagnosticAnnotation] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_references(self) -> Self:
        for items in (self.entities, self.relationships, self.mappings, self.diagnostics):
            if len({item.key for item in items}) != len(items):
                raise ValueError("Annotation keys must be unique within each axis.")
        entities = {item.key: item for item in self.entities}
        for item in self.entities:
            fields = _fields(item.section)
            if item.aliases and "name" not in fields:
                raise ValueError(f"{item.key} uses aliases on a record without a name field.")
            if any(field == "id" or field not in fields for field in item.identity):
                raise ValueError(f"{item.key} uses an unknown or generated identity field.")
            if (not item.review and "items" in _SCHEMA["properties"][item.section]
                    and not (item.aliases or item.identity or item.links)):
                raise ValueError(f"{item.key} needs an identity selector or a review reason.")
            for field, targets in item.links.items():
                target_keys = [targets] if isinstance(targets, str) else targets
                if not target_keys:
                    raise ValueError(f"{item.key} has an empty link selector.")
                for target in target_keys:
                    _check_link(entities, item, field, target)
        for stage in STAGES:
            relationships = [item for item in self.relationships if item.applies_to(stage)]
            relationship_slots = {(item.source, item.field, item.target) for item in relationships}
            if len(relationship_slots) != len(relationships):
                raise ValueError("Each relationship should have one annotation per stage.")
            mappings = [item for item in self.mappings if item.applies_to(stage)]
            if len({(item.entity, item.field) for item in mappings}) != len(mappings):
                raise ValueError("Each semantic slot should have one annotation per stage.")
        for item in self.relationships:
            _check_link(entities, _entity(entities, item.source), item.field, item.target)
        for item in self.mappings:
            section = _entity(entities, item.entity).section if item.entity is not None else None
            _check_mapping(item, section)
        diagnostics = {item.key: item for item in self.diagnostics}
        for item in self.diagnostics:
            if item.entity is not None:
                _entity(entities, item.entity)
            if item.cascade_of is not None:
                upstream = diagnostics.get(item.cascade_of)
                if item.expected != "cascade" or upstream is None or upstream.expected == "cascade":
                    raise ValueError(f"{item.key} must link to a non-cascade diagnostic annotation.")
        return self


def _entity(entities: dict[str, EntityAnnotation], key: str) -> EntityAnnotation:
    if key not in entities:
        raise ValueError(f"Unknown entity annotation key: {key}.")
    return entities[key]


def _check_link(entities: dict[str, EntityAnnotation], source: EntityAnnotation, field: str, target: str) -> None:
    expected_section = _REFERENCE_FIELDS.get(source.section, {}).get(field)
    if expected_section is None or _entity(entities, target).section != expected_section:
        raise ValueError(f"{source.key}.{field} does not reference the target entity's section.")


def _check_mapping(item: MappingAnnotation, section: str | None) -> None:
    path = f"{section}.{item.field}" if section is not None else item.field
    if _category_for_path(path) != item.category or item.field not in _fields(section):
        raise ValueError(f"{path} is not a HINT {item.category} field.")
    if not (item.acceptable or item.abstention or item.review):
        raise ValueError(f"{item.key} needs an acceptable mapping, abstention reason, or review reason.")
    multivalued = _fields(section)[item.field].get("type") == "array"
    if item.partial and not multivalued:
        raise ValueError(f"{item.key} can use partial coverage only for a multi-value field.")
    if item.partial and not item.acceptable:
        raise ValueError(f"{item.key} needs a known acceptable value set for partial coverage.")
    for choice in item.acceptable:
        if not choice or len(set(choice)) != len(choice) or (not multivalued and len(choice) != 1):
            raise ValueError(f"{item.key} has an invalid acceptable value set.")
        if not set(choice) <= _terms(item.category):
            raise ValueError(f"{item.key} has an unapproved HINT identifier for its category.")


class EvaluationCase(EvaluationInput):
    schema_version: Literal[1]
    id: Key
    version: Version
    description: dict[str, str]
    reference: Reference

    @model_validator(mode="after")
    def check_description(self) -> Self:
        InterpretationRequest(description=self.description)
        return self

    @property
    def description_sha256(self) -> str:
        return fingerprint(self.description)


class Capture(EvaluationInput):
    schema_version: Literal[1]
    kind: Literal["decoded_output", "inference_failure"]
    case_id: Key
    case_version: Version
    case_description_sha256: Digest | None = None
    source: Literal["synthetic_mock", "live", "external"]
    attempt: Version = 1
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    output: JsonValue = None
    failure_reason: Text | None = None
    failure_status: int | None = None

    @model_validator(mode="after")
    def check_payload(self) -> Self:
        has_output = "output" in self.model_fields_set
        if self.kind == "decoded_output":
            if not has_output or self.failure_reason is not None or self.failure_status is not None:
                raise ValueError("A decoded output capture requires an output field, which may be null.")
            if self.source == "external" and _is_recovered_export(self.output):
                raise ValueError("This capture contains a recovered-only Builder/API export.")
        elif has_output or not self.failure_reason:
            raise ValueError("A failure capture requires a failure reason and omits the output field.")
        return self


def fingerprint(value: JsonValue) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(encoded.encode()).hexdigest()


InputModel = TypeVar("InputModel", EvaluationCase, Capture)


def _is_recovered_export(value: object) -> bool:
    return isinstance(value, dict) and "interpretation" in value and "diagnostics" not in value


def load_input(path: Path, model: type[InputModel]) -> InputModel:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if model is Capture and _is_recovered_export(data):
        raise ValueError("This is a recovered-only Builder/API export. Replay requires a decoded pre-recovery capture.")
    try:
        parsed = model.model_validate(data)
        # Reject non-finite numbers, including overflow from otherwise valid JSON numeric literals.
        fingerprint(data)
        return parsed
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        details = "\n".join(f"{'.'.join(map(str, error['loc'])) or 'input'}: {error['msg']}" for error in errors)
        raise ValueError(details) from None

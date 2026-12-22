"""Offline tests: valid metadata conforms; each invalid mutation breaks the intended shape."""

import pytest
from rdflib import Literal, URIRef
from rdflib.namespace import DCTERMS, PROV, RDF, SH, XSD

from poc import (
    APP, CHANGES, DCAT, DRAFT, RDF_BACKED, SPDX, activity_iri, checksum_iri, draft_metadata, graph_iri,
    metadata_graph, review_metadata, s1_versions, scenario_iri, snapshot_iri, validate_metadata, version_iri,
    version_metadata,
)

SHAPE = "urn:hi-app:shape:management:"
S1, OTHER = scenario_iri("s1"), scenario_iri("other")
V1, V2, V3 = (version_iri("s1", number) for number in (1, 2, 3))
OTHER_V1 = version_iri("other", 1)
APPROVAL = activity_iri("s1", "review-1")
STUDY, STUDY_V1 = scenario_iri("study"), version_iri("study", 1)  # Has only an incomplete draft.
SNAPSHOT, CHECKSUM = snapshot_iri("s1", 1), checksum_iri("s1", 1)


@pytest.fixture
def metadata():
    """S1 with v3 current and v2 approved, a second scenario, and one that is still a draft."""
    graph = metadata_graph()
    scenarios = s1_versions()
    for number, scenario in scenarios.items():
        graph += version_metadata(scenario, number, CHANGES[number], day=number)
    graph += version_metadata(scenarios[1].model_copy(update={"id": "other"}), 1, "Second test scenario", day=1)
    graph += review_metadata("s1", 2, "review-1", "approved", day=4)
    graph += draft_metadata("study", "Draft study", 1, '{"scenario": null}', "Incomplete draft", day=1)
    graph.add((STUDY, DCAT.hasCurrentVersion, STUDY_V1))
    graph.add((S1, DCAT.hasCurrentVersion, V3))
    graph.add((OTHER, DCAT.hasCurrentVersion, OTHER_V1))
    graph.add((S1, APP.currentApproval, APPROVAL))
    return graph


def violations(graph) -> set[str]:
    conforms, report, _ = validate_metadata(graph)
    # SPARQL constraints report the node shape as source shape and the constraint separately.
    found = {str(source).removeprefix(SHAPE) for predicate in (SH.sourceShape, SH.sourceConstraint)
             for source in report.objects(None, predicate) if str(source).startswith(SHAPE)}
    assert conforms == (not found)
    return found


def test_shapes_are_valid_shacl(metadata):
    assert validate_metadata(metadata, meta_shacl=True)[0]


def test_valid_metadata_conforms(metadata):
    assert violations(metadata) == set()


def test_revoked_approval_conforms(metadata):
    metadata.remove((S1, APP.currentApproval, None))
    metadata += review_metadata("s1", 2, "review-2", "revoked", day=5)
    assert violations(metadata) == set()


def test_rejected_draft_conforms(metadata):
    metadata += review_metadata("study", 1, "review-1", "rejected", day=5)
    assert violations(metadata) == set()


# Each case: triples to remove (patterns), triples to add, and the shapes that must report it.
INVALID = {
    "version belongs to two scenarios": ([], [(OTHER, DCAT.hasVersion, V1)], {"Version-scenario"}),
    "version belongs to no scenario": ([(S1, DCAT.hasVersion, V1)], [], {"Version-scenario"}),
    "missing identifier": ([(V1, DCTERMS.identifier, None)], [], {"Version-identifier"}),
    "missing version number": ([(V1, DCAT.version, None)], [], {"Version-number"}),
    "malformed version number": (
        [(V1, DCAT.version, None)], [(V1, DCAT.version, Literal("draft", datatype=XSD.string))], {"Version-number"}),
    "two versions share a named graph": (
        [(V2, APP.scenarioGraph, None)], [(V2, APP.scenarioGraph, graph_iri("s1", 1))], {"ScenarioGraph-distinct"}),
    "version references two named graphs": (
        [], [(V2, APP.scenarioGraph, URIRef("urn:hi-app:graph:scenario:s1:extra"))], {"RdfBackedVersion-graph"}),
    "RDF-backed version loses its graph reference": ([(V1, APP.scenarioGraph, None)], [], {"RdfBackedVersion-graph"}),
    "draft references a graph": ([], [(STUDY_V1, APP.scenarioGraph, graph_iri("study", 1))], {"DraftVersion-graph"}),
    "version of no declared kind": ([(V1, RDF.type, RDF_BACKED)], [], {"Version-kind"}),
    "version of both kinds": ([], [(V1, RDF.type, DRAFT)], {"Version-kind", "DraftVersion-graph"}),
    "approval of a draft": (
        [], review_metadata("study", 1, "review-1", "approved", day=5), {"Review", "Review-approves-rdf"}),
    "active approval of a draft": (
        [], [*review_metadata("study", 1, "review-1", "approved", day=5),
             (STUDY, APP.currentApproval, activity_iri("study", "review-1"))], {"Review", "Review-approves-rdf"}),
    "missing generation time": ([(V1, PROV.generatedAtTime, None)], [], {"Version-generated"}),
    "generation time is not a dateTime": (
        [(V1, PROV.generatedAtTime, None)], [(V1, PROV.generatedAtTime, Literal("yesterday"))], {"Version-generated"}),
    "review without an end time": ([(APPROVAL, PROV.endedAtTime, None)], [], {"Review-ended"}),
    "version without a snapshot": ([(V1, DCAT.distribution, None)], [], {"Version-snapshot"}),
    "snapshot without JSON": ([(SNAPSHOT, PROV.value, None)], [], {"Snapshot-json"}),
    "snapshot with two JSON texts": ([], [(SNAPSHOT, PROV.value, Literal("{}"))], {"Snapshot-json"}),
    "snapshot without a checksum": (
        [(SNAPSHOT, SPDX.checksum, None)], [], {"Snapshot-checksum", "Snapshot-algorithm"}),
    "malformed checksum": (
        [(CHECKSUM, SPDX.checksumValue, None)], [(CHECKSUM, SPDX.checksumValue, Literal("abcd", datatype=XSD.hexBinary))],
        {"Snapshot-checksum"}),
    "named graph is a literal": (
        [(V2, APP.scenarioGraph, None)], [(V2, APP.scenarioGraph, Literal(str(graph_iri("s1", 2))))],
        {"RdfBackedVersion-graph"}),
    "current version of another scenario": (
        [(S1, DCAT.hasCurrentVersion, None)], [(S1, DCAT.hasCurrentVersion, OTHER_V1)],
        {"CurrentVersion", "CurrentVersion-scenario"}),
    "two current versions": ([], [(S1, DCAT.hasCurrentVersion, V2)], {"CurrentVersion-one"}),
    "approval of a nonexistent version": (
        [(APPROVAL, APP.reviewedVersion, None)], [(APPROVAL, APP.reviewedVersion, version_iri("s1", 99))],
        {"Review-version-exists", "Review", "Review-approves-rdf", "ActiveApproval", "ActiveApproval-scenario"}),
    "approval without a version": (
        [(APPROVAL, APP.reviewedVersion, None)], [], {"Review-version", "Review-version-exists"}),
    "approval without a reviewer": ([(APPROVAL, PROV.wasAssociatedWith, None)], [], {"Review-agent"}),
    "active approval of another scenario's version": (
        [(APPROVAL, APP.reviewedVersion, None)], [(APPROVAL, APP.reviewedVersion, OTHER_V1)],
        {"ActiveApproval", "ActiveApproval-scenario"}),
    "active approval is a revocation": (
        [(APPROVAL, APP.decision, None)], [(APPROVAL, APP.decision, Literal("revoked"))], {"ActiveApproval-decision"}),
}


@pytest.mark.parametrize("removed, added, expected", INVALID.values(), ids=INVALID.keys())
def test_invalid_metadata_fails_the_intended_shape(metadata, removed, added, expected):
    before = len(metadata)
    for pattern in removed:
        assert pattern in metadata  # A mutation that matches nothing would prove nothing.
        metadata.remove(pattern)
    for triple in added:
        metadata.add(triple)
    assert added or len(metadata) < before
    assert violations(metadata) == expected

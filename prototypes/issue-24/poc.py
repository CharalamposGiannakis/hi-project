"""Issue 24 proof of concept: shared model, metadata and GraphDB helpers.

Only ever talks to the disposable GraphDB from compose.yaml (port 7201).
All agents, dates, revisions and approvals are synthetic test data.

Run from the repository root with PYTHONPATH=. and PYTHONUTF8=1, where DIR is this folder:
    docker compose -f DIR/compose.yaml up -d --wait
    python DIR/run_snapshots.py
    python DIR/run_stored_queries.py
    python -m pytest -q DIR/test_metadata_shapes.py
    docker compose -f DIR/compose.yaml down
"""

import json
import re
from contextlib import contextmanager
from functools import cache
from hashlib import sha256
from pathlib import Path

import httpx
from pyshacl import validate
from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.compare import isomorphic
from rdflib.namespace import DCTERMS, PROV, RDF, SH, XSD

from hi_scenario.graphdb import GraphDBSettings, GraphDBStore
from hi_scenario.model import Identifier, Scenario
from hi_scenario.rdf import to_ntriples, to_rdf
from hi_scenario.validation import validate_rdf
from pydantic import TypeAdapter


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
BASE_URL = "http://127.0.0.1:7201"  # Deliberately not configurable: never the shared database on 7200.
DCAT = Namespace("http://www.w3.org/ns/dcat#")  # rdflib's bundled DCAT predates the DCAT 3 version terms.
SPDX = Namespace("http://spdx.org/rdf/terms#")  # The checksum vocabulary DCAT 3 refers to.
APP = Namespace("urn:hi-app:workflow:")
RDF_BACKED, DRAFT = APP.RdfBackedVersion, APP.DraftVersion
JSON_MEDIA_TYPE = URIRef("https://www.iana.org/assignments/media-types/application/json")
METADATA = "urn:hi-app:graph:metadata"
CATALOGUE = URIRef("urn:hi-app:catalogue")
AUTHOR = URIRef("urn:hi-app:agent:test-author")
REVIEWER = URIRef("urn:hi-app:agent:test-reviewer")
_ID = TypeAdapter(Identifier)
for generated in ("results", "versions", "queries/explorer"):
    (HERE / generated).mkdir(parents=True, exist_ok=True)


# --- Identity ---------------------------------------------------------------

def scenario_iri(scenario_id: str) -> URIRef:
    return URIRef("urn:hi-app:scenario:" + _ID.validate_python(scenario_id))


def version_iri(scenario_id: str, number: int) -> URIRef:
    return URIRef(f"urn:hi-app:version:{_ID.validate_python(scenario_id)}:v{number}")


def graph_iri(scenario_id: str, number: int) -> URIRef:
    return URIRef(f"urn:hi-app:graph:scenario:{_ID.validate_python(scenario_id)}:v{number}")


def snapshot_iri(scenario_id: str, number: int) -> URIRef:
    return URIRef(f"urn:hi-app:snapshot:{_ID.validate_python(scenario_id)}:v{number}")


def checksum_iri(scenario_id: str, number: int) -> URIRef:
    return URIRef(f"urn:hi-app:checksum:{_ID.validate_python(scenario_id)}:v{number}")


def activity_iri(scenario_id: str, name: str) -> URIRef:
    return URIRef(f"urn:hi-app:activity:{_ID.validate_python(scenario_id)}:{name}")


# --- Synthetic S1 revisions -------------------------------------------------

CHANGES = {
    1: "Unchanged canonical S1 example.",
    2: "Synthetic test revision: adds a description to the explanation interaction.",
    3: "Synthetic test revision: adds SafetyConstraint to the context.",
}


def s1_versions() -> dict[int, Scenario]:
    """Three cumulative, canonical-model-valid revisions sharing the ID 's1'."""
    data = json.loads((ROOT / "examples" / "s1.json").read_text(encoding="utf-8"))
    versions = {1: Scenario.model_validate(data)}
    data["interactions"][0]["description"] = "The assistant explains its decision to the user in a dialogue."
    versions[2] = Scenario.model_validate(data)
    data["context"]["constraints"].append("SafetyConstraint")
    versions[3] = Scenario.model_validate(data)
    return versions


def scenario_graph(scenario: Scenario) -> Graph:
    """The production JSON -> HINT -> RDF -> SHACL pipeline, unchanged."""
    graph = to_rdf(scenario)
    conforms, _, report = validate_rdf(graph)
    if not conforms:
        raise ValueError(report)
    return graph


def canonical_json(scenario: Scenario) -> str:
    """The exact text that is stored, hashed and later parsed again."""
    return scenario.model_dump_json(indent=2, exclude_none=True)


@cache
def graph_from_json(text: str) -> tuple[str, Graph]:
    """Rebuild (scenario ID, RDF) from a stored snapshot; raises ValueError if it is not valid."""
    scenario = Scenario.model_validate_json(text)
    return scenario.id, scenario_graph(scenario)


def text_digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def digest(graph: Graph) -> str:
    # Canonical scenario RDF has no blank nodes, so sorted N-Triples identify its content.
    return sha256(to_ntriples(graph).encode("utf-8")).hexdigest()


# --- Metadata ---------------------------------------------------------------

def _when(day: int) -> Literal:
    return Literal(f"2026-01-{day:02d}T09:00:00Z", datatype=XSD.dateTime)


def metadata_graph() -> Graph:
    graph = Graph()
    for prefix, namespace in (
        ("dcat", DCAT), ("prov", PROV), ("dcterms", DCTERMS), ("spdx", SPDX), ("app", APP),
    ):
        graph.bind(prefix, namespace)
    return graph


def version_metadata(scenario: Scenario, number: int, change: str, day: int) -> Graph:
    """An RDF-backed version: canonical JSON plus a reference to its named graph."""
    graph = _version_metadata(
        scenario.id, scenario.use_case.name, number, RDF_BACKED, canonical_json(scenario), change, day)
    graph.add((version_iri(scenario.id, number), APP.scenarioGraph, graph_iri(scenario.id, number)))
    return graph


def draft_metadata(scenario_id: str, title: str, number: int, text: str, change: str, day: int) -> Graph:
    """A draft version: the Builder's draft JSON as is, and no named graph."""
    return _version_metadata(scenario_id, title, number, DRAFT, text, change, day)


def _version_metadata(
    scenario_id: str, title: str, number: int, kind: URIRef, text: str, change: str, day: int,
) -> Graph:
    """New statements for one version. The current-version pointer is set by the update."""
    graph = metadata_graph()
    node, version = scenario_iri(scenario_id), version_iri(scenario_id, number)
    activity = activity_iri(scenario_id, f"revision-{number}")
    snapshot, checksum = snapshot_iri(scenario_id, number), checksum_iri(scenario_id, number)
    if number == 1:
        for triple in (
            (CATALOGUE, RDF.type, DCAT.Catalog),
            (CATALOGUE, DCTERMS.title, Literal("HI scenario catalogue (proof of concept)")),
            (CATALOGUE, DCAT.dataset, node),
            (node, RDF.type, DCAT.Dataset), (node, RDF.type, PROV.Entity),
            (node, DCTERMS.identifier, Literal(scenario_id)),
            (node, DCTERMS.title, Literal(title)),
            (node, DCTERMS.created, _when(day)),
            (AUTHOR, RDF.type, PROV.Agent),
            (AUTHOR, DCTERMS.title, Literal("Fictional test author")),
        ):
            graph.add(triple)
    for triple in (
        (node, DCAT.hasVersion, version),
        (version, RDF.type, DCAT.Dataset), (version, RDF.type, PROV.Entity), (version, RDF.type, kind),
        (version, DCTERMS.identifier, Literal(f"{scenario_id}:v{number}", datatype=XSD.string)),
        (version, DCAT.version, Literal(str(number), datatype=XSD.string)),
        (version, DCTERMS.title, Literal(f"{title}, version {number}")),
        (version, DCTERMS.description, Literal(change)),
        (version, PROV.generatedAtTime, _when(day)),
        (version, PROV.wasGeneratedBy, activity),
        (version, DCAT.distribution, snapshot),
        (snapshot, RDF.type, DCAT.Distribution), (snapshot, RDF.type, PROV.Entity),
        (snapshot, DCAT.mediaType, JSON_MEDIA_TYPE),
        (snapshot, PROV.value, Literal(text)),
        (snapshot, SPDX.checksum, checksum),
        (checksum, RDF.type, SPDX.Checksum),
        (checksum, SPDX.algorithm, SPDX.checksumAlgorithm_sha256),
        (checksum, SPDX.checksumValue, Literal(text_digest(text), datatype=XSD.hexBinary)),
        (activity, RDF.type, PROV.Activity),
        (activity, PROV.wasAssociatedWith, AUTHOR),
    ):
        graph.add(triple)
    if number > 1:
        previous = version_iri(scenario_id, number - 1)
        # previousVersion is a subproperty of wasRevisionOf, but inference is disabled.
        graph.add((version, DCAT.previousVersion, previous))
        graph.add((version, PROV.wasRevisionOf, previous))
        graph.add((activity, PROV.used, previous))
    return graph


def review_metadata(scenario_id: str, number: int, name: str, decision: str, day: int) -> Graph:
    """A recorded review activity by a fictional reviewer; not a scientific decision."""
    graph = metadata_graph()
    activity, version = activity_iri(scenario_id, name), version_iri(scenario_id, number)
    for triple in (
        (REVIEWER, RDF.type, PROV.Agent),
        (REVIEWER, DCTERMS.title, Literal("Fictional test reviewer")),
        (activity, RDF.type, PROV.Activity),
        (activity, DCTERMS.description, Literal("Synthetic test decision; not a real scientific review.")),
        (activity, PROV.endedAtTime, _when(day)),
        (activity, PROV.wasAssociatedWith, REVIEWER),
        (activity, PROV.used, version),
        (activity, APP.reviewedVersion, version),
        (activity, APP.decision, Literal(decision)),
    ):
        graph.add(triple)
    return graph


def validate_metadata(graph: Graph, **options) -> tuple[bool, Graph, str]:
    return validate(
        data_graph=graph, shacl_graph=Graph().parse(HERE / "shapes" / "management-shapes.ttl"),
        inference="none", inplace=False, **options,
    )


# --- SPARQL updates ---------------------------------------------------------

def publish_update(scenario_id: str, number: int, content: Graph | None, metadata: Graph) -> str:
    """Store the version graph (None for a draft) and metadata, and move the current pointer, atomically.

    The WHERE clause makes this a no-op unless the version and graph are unused and the
    expected predecessor is still current, so versions are never overwritten or forked.
    """
    node, version, target = scenario_iri(scenario_id), version_iri(scenario_id, number), graph_iri(scenario_id, number)
    if number > 1:
        previous = version_iri(scenario_id, number - 1)
        delete = f"DELETE {{ GRAPH <{METADATA}> {{ <{node}> <{DCAT.hasCurrentVersion}> <{previous}> }} }}"
        guard = f"GRAPH <{METADATA}> {{ <{node}> <{DCAT.hasCurrentVersion}> <{previous}> }}"
    else:
        delete = ""
        guard = f"FILTER NOT EXISTS {{ GRAPH <{METADATA}> {{ <{node}> <{DCAT.hasCurrentVersion}> ?any }} }}"
    return f"""
        {delete}
        INSERT {{
            {f"GRAPH <{target}> {{ {to_ntriples(content)} }}" if content is not None else ""}
            GRAPH <{METADATA}> {{ {to_ntriples(metadata)} <{node}> <{DCAT.hasCurrentVersion}> <{version}> . }}
        }}
        WHERE {{
            {guard}
            FILTER NOT EXISTS {{ GRAPH <{METADATA}> {{ <{version}> ?p ?o }} }}
            FILTER NOT EXISTS {{ GRAPH <{target}> {{ ?s ?p ?o }} }}
        }}
    """


def approve_update(scenario_id: str, name: str, metadata: Graph) -> str:
    node, activity = scenario_iri(scenario_id), activity_iri(scenario_id, name)
    return f"""
        DELETE {{ GRAPH <{METADATA}> {{ <{node}> <{APP.currentApproval}> ?old }} }}
        INSERT {{ GRAPH <{METADATA}> {{ {to_ntriples(metadata)} <{node}> <{APP.currentApproval}> <{activity}> . }} }}
        WHERE {{ OPTIONAL {{ GRAPH <{METADATA}> {{ <{node}> <{APP.currentApproval}> ?old }} }} }}
    """


def revoke_update(scenario_id: str, metadata: Graph) -> str:
    """Remove only the active-approval pointer; the original decision stays recorded."""
    node = scenario_iri(scenario_id)
    return f"""
        DELETE {{ GRAPH <{METADATA}> {{ <{node}> <{APP.currentApproval}> ?old }} }}
        INSERT {{ GRAPH <{METADATA}> {{ {to_ntriples(metadata)} }} }}
        WHERE {{ GRAPH <{METADATA}> {{ <{node}> <{APP.currentApproval}> ?old }} }}
    """


# --- GraphDB ----------------------------------------------------------------

JSON_RESULTS = {"Accept": "application/sparql-results+json"}


class Repository:
    """A test repository with the production configuration, owned by one script."""

    def __init__(self, client: httpx.Client, name: str):
        self.client, self.name = client, name
        self.endpoint = f"/repositories/{name}"
        # The unmodified production store, pointed at the test repository.
        self.store = GraphDBStore(client, GraphDBSettings(url=BASE_URL, repository=name))

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        response = self.client.request(method, path, **kwargs)
        if response.is_error:
            raise RuntimeError(f"{method} {path}: {response.status_code} {response.text[:300]}")
        return response

    def recreate(self) -> None:
        listed = {item["id"] for item in self.request("GET", "/rest/repositories").json()}
        if self.name in listed:
            self.request("DELETE", f"/rest/repositories/{self.name}")
        config = (ROOT / "infra" / "hi-repository.ttl").read_text(encoding="utf-8")
        config = config.replace("<#hi>", f"<#{self.name}>").replace('repositoryID "hi"', f'repositoryID "{self.name}"')
        self.request("POST", "/rest/repositories", files={"config": ("repository.ttl", config, "text/turtle")})

    def update(self, update: str) -> None:
        self.request("POST", self.endpoint + "/statements", data={"update": update})

    def select(self, query: str, **bindings: str) -> list[dict]:
        """Run a query with SPARQL terms bound to its variables ($name=<iri>)."""
        data = {"query": query, "infer": "false", **{f"${name}": value for name, value in bindings.items()}}
        return simplify(self.request("POST", self.endpoint, data=data, headers=JSON_RESULTS).json())

    def read_graph(self, iri: str) -> Graph:
        query = f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ GRAPH <{iri}> {{ ?s ?p ?o }} }}"
        response = self.request(
            "POST", self.endpoint, data={"query": query, "infer": "false"}, headers={"Accept": "text/turtle"},
        )
        return metadata_graph().parse(data=response.content, format="turtle")

    @contextmanager
    def transaction(self):
        """Yield an open transaction. Rolled back unless the caller commits it."""
        location = self.request("POST", self.endpoint + "/transactions").headers["Location"]
        transaction = Transaction(self, f"{self.endpoint}/transactions/{location.rsplit('/', 1)[1]}")
        try:
            yield transaction
        finally:
            if not transaction.committed:
                self.request("DELETE", transaction.path)


class Transaction:
    def __init__(self, repository: Repository, path: str):
        self.repository, self.path, self.committed = repository, path, False

    def _put(self, action: str, content: str = "", params: list | None = None, **headers: str) -> httpx.Response:
        return self.repository.request(
            "PUT", self.path, params=[("action", action), *(params or [])], content=content.encode("utf-8"),
            headers={name.replace("_", "-"): value for name, value in headers.items()},
        )

    def add(self, iri: str, graph: Graph) -> None:
        self._put("ADD", to_ntriples(graph), [("context", f"<{iri}>")], Content_Type="application/n-triples")

    def update(self, update: str) -> None:
        self._put("UPDATE", update, Content_Type="application/sparql-update")

    def query(self, query: str, named_graphs: list[str] = (), **bindings: str) -> dict:
        params = [("infer", "false"), *(("named-graph-uri", iri) for iri in named_graphs),
                  *((f"${name}", value) for name, value in bindings.items())]
        return self._put("QUERY", query, params, Content_Type="application/sparql-query", **JSON_RESULTS).json()

    def select(self, query: str, **bindings: str) -> list[dict]:
        return simplify(self.query(query, **bindings))

    def metadata(self) -> Graph:
        return self.read_graph(METADATA)

    def read_graph(self, iri: str) -> Graph:
        query = f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ GRAPH <{iri}> {{ ?s ?p ?o }} }}"
        response = self._put("QUERY", query, [("infer", "false")],
                             Content_Type="application/sparql-query", Accept="text/turtle")
        return metadata_graph().parse(data=response.content, format="turtle")

    def commit(self) -> None:
        self._put("COMMIT")
        self.committed = True


@contextmanager
def connect(name: str):
    with httpx.Client(base_url=BASE_URL, timeout=20, trust_env=False) as client:
        repository = Repository(client, name)
        repository.recreate()
        yield repository


def simplify(result: dict) -> list[dict]:
    return [{name: term["value"] for name, term in row.items()} for row in result["results"]["bindings"]]


def load_query(path: str) -> str:
    return (HERE / "queries" / path).read_text(encoding="utf-8")


# --- Consistency ------------------------------------------------------------

def inconsistencies(source: "Repository | Transaction") -> list[str]:
    """Every disagreement between JSON snapshots, checksums, RDF graphs and metadata."""
    conforms, report, _ = validate_metadata(source.read_graph(METADATA))
    problems = [] if conforms else sorted({f"SHACL: {message}" for message in report.objects(None, SH.resultMessage)})
    for name in ("missing-graphs", "unregistered-graphs", "checksum-mismatches"):
        problems += [f"{name}: {short(row.get('version', row.get('graph')))}"
                     for row in source.select(load_query(f"integrity/{name}.rq"))]
    # Read as SPARQL JSON results: Turtle normalizes a raw carriage return in a literal.
    for row in source.select(load_query("management/version-snapshot.rq")):
        version = short(row["version"])
        if text_digest(row["json"]) != row["checksum"]:
            problems.append(f"checksum: {version}")
        if row["kind"] != str(RDF_BACKED):
            continue  # A draft is stored as is; it makes no claim to be a valid scenario.
        try:
            scenario_id, expected = graph_from_json(row["json"])
        except ValueError as exc:
            problems.append(f"invalid scenario: {version}: {str(exc).splitlines()[0]}")
            continue
        if str(scenario_iri(scenario_id)) != row["scenario"]:
            problems.append(f"scenario ID: {version}")
        if "graph" in row and not isomorphic(expected, source.read_graph(row["graph"])):
            problems.append(f"JSON and RDF differ: {version}")
    return problems


def commit_if_consistent(repository: "Repository", *updates: str) -> list[str]:
    """Apply updates in one transaction and commit only if nothing disagrees."""
    with repository.transaction() as tx:
        for update in updates:
            tx.update(update)
        problems = inconsistencies(tx)
        if not problems:
            tx.commit()
    return problems


def short(value: str) -> str:
    return re.sub(r"^urn:hi-app:(version|scenario|activity|agent|graph:scenario):", "", value)


class Checks:
    """Collect named PASS/FAIL results and write them with supporting evidence."""

    def __init__(self):
        self.results, self.evidence = [], {}

    def check(self, name: str, passed: bool, detail: object = None) -> None:
        self.results.append({"check": name, "passed": bool(passed), "detail": detail})
        print(f"{'PASS' if passed else 'FAIL'}  {name}" + ("" if passed else f"\n      {detail}"), flush=True)

    def finish(self, file_name: str) -> int:
        failed = sum(not item["passed"] for item in self.results)
        (HERE / "results" / file_name).write_text(json.dumps(
            {"passed": len(self.results) - failed, "failed": failed, "checks": self.results, "evidence": self.evidence},
            indent=2, ensure_ascii=False,
        ) + "\n", encoding="utf-8")
        print(f"{len(self.results) - failed} passed, {failed} failed -> results/{file_name}")
        return 1 if failed else 0

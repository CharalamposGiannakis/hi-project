"""Test GraphDB Saved Queries, SPARQL Templates and RDF-stored definitions for SELECT queries."""

import json
import re
import sys
import time
from uuid import uuid4

import httpx
from rdflib import RDF, SH, Graph, Literal, URIRef

from hi_scenario.explorer_queries import _QUERIES, EXPLORER_QUESTIONS, build_explorer_query, parse_explorer_rows
from hi_scenario.graphdb import HINT_GRAPH, ONTOLOGY_GRAPH
from hi_scenario.model import Scenario
from hi_scenario.rdf import HI, HINT
from hi_scenario.vocabulary import concepts
from infra.graphdb import REFERENCES
from poc import (
    CHANGES, HERE, JSON_RESULTS, ROOT, Checks, approve_update, connect, graph_iri, load_query, publish_update,
    review_metadata, s1_versions, scenario_graph, scenario_iri, simplify, version_metadata,
)

SAVED = "/rest/sparql/saved-queries"
QUERY_GRAPH = "urn:hi-app:graph:queries"
MANAGEMENT = ("scenario-catalogue", "version-history", "provenance", "current-version", "approved-version")
PLACEHOLDER = "urn:hi-app:poc:placeholder"


def scoped_query(question_id: str) -> str:
    """Turn a production query into one fixed text, with graph IRIs left as variables."""
    parameters = _QUERIES[question_id].parameters
    marker = HINT.placeholder
    query = build_explorer_query(question_id, [PLACEHOLDER], {name: "placeholder" for name, *_ in parameters})
    for name, _, _, variable in parameters:
        # Bind a separate variable and compare it. Binding ?variable directly returns
        # false rows when it first occurs inside an OPTIONAL (see the CQ5 check).
        production = f"FILTER(?{variable} = <{marker}>)"
        assert production in query
        query = query.replace(production, f"FILTER(!BOUND(?param_{name}) || ?{variable} = ?param_{name})")
    # Each scope is 'GRAPH <iri> { ... } BIND(<iri> AS ?name)'; CQ10 has a second one for peers.
    for variable in re.findall(rf"BIND\(<{PLACEHOLDER}> AS (\?\w+)\)", query):
        query = query.replace(f"GRAPH <{PLACEHOLDER}>", f"GRAPH {variable}", 1)
        query = query.replace(f"BIND(<{PLACEHOLDER}> AS {variable})", "", 1)
    assert PLACEHOLDER not in query
    lines = [line.strip() for line in query.splitlines() if line.strip()]
    return f"# {question_id}: derived from hi_scenario.explorer_queries; scope with named-graph-uri.\n" + "\n".join(lines) + "\n"


def expected_methods(execution: str, scope: list[str], db, provisional: dict[str, Graph]) -> set[str]:
    """Methods actually recorded for an execution in the selected graphs."""
    graphs = [provisional.get(iri) or db.read_graph(iri) for iri in scope]
    return {str(method) for graph in graphs for method in graph.objects(URIRef(execution), HI.hasMethodConcept)}


def main() -> int:
    checks = Checks()
    check, evidence = checks.check, checks.evidence
    with connect("issue-24-queries") as db:
        client = db.client
        templates = f"/rest/repositories/{db.name}/sparql-templates"

        def attempt(method: str, path: str, **kwargs) -> dict:
            try:
                response = client.request(method, path, **{"timeout": 4, **kwargs})
                return {"status": response.status_code, "body": response.text[:200]}
            except httpx.TimeoutException:
                return {"status": "blocked for 4 s"}

        for path, iri in REFERENCES:
            db.request("PUT", db.endpoint + "/statements", params={"context": f"<{iri}>"},
                       content=path.read_bytes(), headers={"Content-Type": "text/turtle"})
        for number, scenario in s1_versions().items():
            db.update(publish_update("s1", number, scenario_graph(scenario),
                                     version_metadata(scenario, number, CHANGES[number], day=number)))
        db.update(approve_update("s1", "review-1", review_metadata("s1", 2, "review-1", "approved", day=4)))

        available = [q for q, item in EXPLORER_QUESTIONS.items() if item["status"] == "available"]
        definitions = {f"urn:hi-app:query:{name}": load_query(f"management/{name}.rq") for name in MANAGEMENT}
        for question in available:
            text = scoped_query(question)
            (HERE / "queries" / "explorer" / f"{question}.rq").write_text(text, encoding="utf-8")
            definitions[f"urn:hi-app:query:{question}"] = text
        s1 = f"<{scenario_iri('s1')}>"
        approved_iri = "urn:hi-app:query:approved-version"
        approved_text = definitions[approved_iri]

        # 1. Saved Queries: storage, retrieval and direct execution attempts.
        for iri, text in definitions.items():
            client.delete(SAVED, params={"name": iri})  # This disposable server only.
            db.request("POST", SAVED, json={"name": iri, "body": text, "shared": True})

        def saved(iri: str) -> str:
            (item,) = db.request("GET", SAVED, params={"name": iri}).json()
            return item["body"]

        check("Saved Queries accept an IRI as name and return every definition verbatim",
              all(saved(iri) == text for iri, text in definitions.items()))
        attempts = {
            "GET repository ?savedQueryName=": attempt("GET", db.endpoint, params={"savedQueryName": approved_iri}, headers=JSON_RESULTS),
            "GET repository ?query=<IRI>": attempt("GET", db.endpoint, params={"query": approved_iri}, headers=JSON_RESULTS),
            "POST saved-queries/execute": attempt("POST", SAVED + "/execute", json={"name": approved_iri}),
        }
        evidence["saved_query_direct_execution"] = attempts
        check("No direct execution of a Saved Query by name succeeded", all(a["status"] != 200 for a in attempts.values()), attempts)
        invalid = attempt("POST", SAVED, json={"name": "poc-invalid", "body": "NOT SPARQL", "shared": False})
        client.delete(SAVED, params={"name": "poc-invalid"})
        check("Saved Queries store invalid SPARQL without validating it", invalid["status"] == 201, invalid)

        # 2. SPARQL Templates: SELECT rejection, with an UPDATE as the positive control.
        rejected = {iri: attempt("POST", templates, json={"templateID": iri, "query": text}) for iri, text in definitions.items()}
        evidence["select_template_response"] = rejected[approved_iri]
        check("SPARQL Templates reject all SELECT definitions",
              all(r["status"] == 500 and "type UPDATE" in r["body"] for r in rejected.values()), rejected)
        control = "INSERT { GRAPH <urn:poc:out> { ?s <urn:poc:copied> ?g } } WHERE { GRAPH ?g { ?s a <http://www.w3.org/ns/dcat#Dataset> } }"
        created = attempt("POST", templates, json={"templateID": "urn:hi-app:template:control", "query": control})
        copied = lambda: len(db.read_graph("urn:poc:out"))
        run = attempt("POST", templates + "/execute", json={"templateId": "urn:hi-app:template:control"})
        unbound = copied()
        db.update("DROP SILENT GRAPH <urn:poc:out>")
        urn = attempt("POST", templates + "/execute", json={"templateId": "urn:hi-app:template:control", "s": str(scenario_iri("s1"))})
        bound = copied()
        evidence["update_template"] = {"create": created, "execute": run, "copied": unbound, "execute_with_urn": urn, "copied_with_urn": bound}
        check("Control: an UPDATE template executes by IRI", created["status"] == 201 and run["status"] == 200 and unbound == 4,
              evidence["update_template"])
        check("Template execution with a urn: IRI parameter reports success but matches nothing", urn["status"] == 200 and bound == 0,
              evidence["update_template"])

        # 3. Definitions stored as RDF, using the SHACL vocabulary for executable queries.
        stored = Graph()
        for iri, text in definitions.items():
            stored.add((URIRef(iri), RDF.type, SH.SPARQLSelectExecutable))
            stored.add((URIRef(iri), SH.select, Literal(text)))
        db.store._request(db.endpoint + "/statements", params={"context": f"<{QUERY_GRAPH}>"},
                          content=stored.serialize(format="nt").encode("utf-8"), headers={"Content-Type": "application/n-triples"})
        lookup = f"SELECT ?text {{ GRAPH <{QUERY_GRAPH}> {{ ?definition <{SH.select}> ?text }} }}"
        check("RDF-stored definitions are retrieved verbatim by IRI",
              all(db.select(lookup, definition=f"<{iri}>") == [{"text": text}] for iri, text in definitions.items()))

        # 4. Retrieve, then execute separately with bound parameters.
        same = {name: db.select(saved(f"urn:hi-app:query:{name}"), **({} if name == "scenario-catalogue" else {"scenario": s1}))
                == db.select(definitions[f"urn:hi-app:query:{name}"]) != [] for name in MANAGEMENT}
        check("Retrieved management queries run with a bound $scenario and match the Git definition", all(same.values()), same)
        malicious = attempt("POST", db.endpoint, data={"query": approved_text, "$scenario": f"{s1} }} DROP ALL {{"}, headers=JSON_RESULTS)
        evidence["malformed_binding"] = malicious
        check("A malformed parameter value is rejected, not spliced into the query", malicious["status"] == 400, malicious)

        # 5. The provisional transaction: approved v2 (committed) with S2 and S5 (staged, unseen IRIs).
        nonce = uuid4().hex
        provisional = {f"urn:hi-app:explorer:upload:{nonce}:{name}": scenario_graph(Scenario.model_validate_json(
            (ROOT / "examples" / f"{name}.json").read_text(encoding="utf-8"))) for name in ("s2", "s5")}
        approved = [row["graph"] for row in db.select(saved(approved_iri))]
        scope = [*approved, *provisional]
        dataset = [*scope, ONTOLOGY_GRAPH, HINT_GRAPH]  # Label lookups need the reference graphs too.
        comparison, visible = {}, {}
        with db.transaction() as tx:
            for iri, graph in provisional.items():
                tx.add(iri, graph)
            read_back = simplify(tx.query(lookup, definition=f"<{approved_iri}>"))
            for question in available:
                text = saved(f"urn:hi-app:query:{question}")
                cases = [({}, {})]
                for name, _, category, _ in _QUERIES[question].parameters:
                    cases += [({name: item["id"]}, {f"param_{name}": f"<{HINT[item['id']]}>"}) for item in concepts(category)]
                outcome = comparison[question] = {"cases": 0, "cases_with_rows": 0, "rows_unfiltered": None, "different": []}
                for production, bindings in cases:
                    expected = parse_explorer_rows(question, tx.query(build_explorer_query(question, scope, production)), scope)
                    actual = parse_explorer_rows(question, tx.query(text, dataset, **bindings), scope)
                    outcome["cases"] += 1
                    outcome["cases_with_rows"] += bool(expected[0])
                    if not production:
                        outcome["rows_unfiltered"] = len(expected[0])
                    if expected != actual:
                        outcome["different"].append(production)
            # Binding the query's own OPTIONAL variable instead of a guarded parameter.
            wrong = HINT.ArgumentationReasoningMethod
            direct = simplify(tx.query(saved("urn:hi-app:query:cq5"), dataset, method_iri=f"<{wrong}>"))
            recorded = {method for iri in {row["execution_iri"] for row in direct}
                        for method in expected_methods(iri, scope, db, provisional)}
            evidence["direct_binding_cq5"] = {"bound": str(wrong), "rows": len(direct), "recorded_methods": sorted(recorded)}
            seen = lambda query, named=(): sorted({r["graph"].replace(nonce, "<nonce>") for r in simplify(tx.query(query, named))})
            pattern = "SELECT DISTINCT ?graph { %s GRAPH ?graph { ?s a <https://w3id.org/hi-ontology#UseCase> } }"
            values = " ".join(f"<{iri}>" for iri in scope)
            visible["unscoped GRAPH ?graph"] = seen(pattern % "")
            visible["VALUES ?graph"] = seen(pattern % f"VALUES ?graph {{ {values} }}")
            visible["named-graph-uri"] = seen(pattern % "", scope)
            evidence["during_transaction"] = {
                "template execution": attempt("POST", templates + "/execute", json={"templateId": "urn:hi-app:template:control"}),
                "other client writes": attempt("POST", db.endpoint + "/statements", data={"update": "INSERT DATA { GRAPH <urn:poc:x> { <urn:a> <urn:b> 1 } }"}),
                "other client reads staged data": db.request("POST", db.endpoint, headers=JSON_RESULTS, data={
                    "query": f"ASK {{ GRAPH <{next(iter(provisional))}> {{ ?s ?p ?o }} }}"}).json()["boolean"],
            }
        evidence["competency_queries"], evidence["visible_graphs"] = comparison, visible
        check("An RDF-stored definition is readable inside the provisional transaction", read_back == [{"text": approved_text}])
        check("Stored CQs, text unchanged, equal production results over approved and staged graphs",
              not any(c["different"] for c in comparison.values()), comparison)
        check("Every CQ comparison includes non-empty results", all(c["rows_unfiltered"] for c in comparison.values()), comparison)
        check("Binding a variable that first occurs in an OPTIONAL returns false rows",
              direct and str(wrong) not in recorded, evidence["direct_binding_cq5"])
        check("named-graph-uri selects exactly the approved and staged graphs", len(visible["named-graph-uri"]) == 3, visible)
        check("An unscoped stored query also reads unapproved versions", str(graph_iri("s1", 3)) in visible["unscoped GRAPH ?graph"], visible)
        check("VALUES misses staged graphs with new IRIs", visible["VALUES ?graph"] == approved, visible)
        during = evidence["during_transaction"]
        check("While a provisional transaction is open, templates and other writes block",
              during["template execution"]["status"] == during["other client writes"]["status"] == "blocked for 4 s", during)
        check("Staged data is invisible outside its transaction", during["other client reads staged data"] is False, during)

        # GraphDB queued the blocked write, so it is applied although its client gave up.
        deadline = time.monotonic() + 5
        while not (landed := len(db.read_graph("urn:poc:x")) == 1) and time.monotonic() < deadline:
            time.sleep(0.2)
        check("The timed-out write is still applied after the transaction ends", landed)

        # The unmodified production method, which has no parameters: scope must be added to the text.
        text = saved("urn:hi-app:query:cq9")
        clause = "".join(f"FROM NAMED <{iri}>\n" for iri in dataset)
        result = db.store.explore(text.replace("WHERE {", clause + "WHERE {", 1), provisional)
        expected = db.store.explore(build_explorer_query("cq9", scope, {}), provisional)
        check("GraphDBStore.explore runs a stored CQ unmodified once FROM NAMED is added to the text",
              result["results"]["bindings"] == expected["results"]["bindings"] != [])
        check("Provisional graphs are gone after rollback", all(not len(db.read_graph(iri)) for iri in provisional))
        listed = json.dumps(db.request("GET", db.endpoint + "/statements", headers={"Accept": "application/n-quads"}).text)
        evidence["repository_export"] = {"contains RDF-stored definitions": QUERY_GRAPH in listed,
                                         "contains the UPDATE template": "urn:hi-app:template:control" in listed}
        check("Only RDF-stored definitions are part of a repository RDF export",
              evidence["repository_export"] == {"contains RDF-stored definitions": True, "contains the UPDATE template": False},
              evidence["repository_export"])
        for iri in definitions:
            client.delete(SAVED, params={"name": iri})
    return checks.finish("stored-queries.json")


if __name__ == "__main__":
    sys.exit(main())

"""Store JSON snapshots and drafts, and check that JSON, RDF and metadata stay consistent."""

import json
import sys
import time

from rdflib import Literal, URIRef
from rdflib.compare import isomorphic
from rdflib.namespace import PROV, RDF

from hi_scenario.interpretation import assemble_interpretation
from hi_scenario.model import Scenario
from poc import (
    APP, CHANGES, DCAT, DRAFT, HERE, METADATA, RDF_BACKED, ROOT, SPDX, Checks, activity_iri, approve_update,
    canonical_json, checksum_iri, commit_if_consistent, connect, digest, draft_metadata, graph_from_json, graph_iri,
    inconsistencies, load_query, publish_update, review_metadata, revoke_update, s1_versions, scenario_graph,
    scenario_iri, short, snapshot_iri, text_digest, version_iri, version_metadata,
)

SNAPSHOT_QUERY = load_query("management/version-snapshot.rq")
APPROVED_QUERY = load_query("management/approved-version.rq")


def draft_document(description: dict, raw: dict, scenario: dict | None = None) -> str:
    """The Builder's draft export: source text, editable candidate and interpretation findings."""
    result = assemble_interpretation(raw, "synthetic-test", "synthetic-test", prompt_sha256="0" * 64)
    return json.dumps({
        "source_description": description, "scenario": scenario or result.scenario,
        "interpretation": {**result.interpretation.model_dump(mode="json"),
                           "source_description": description, "generated_scenario": result.scenario},
    }, indent=2, ensure_ascii=False)


def incomplete_draft() -> str:
    """The repository's synthetic Maria/Atlas example, interpreted by the production code."""
    examples = ROOT / "examples" / "evaluation"
    case = json.loads((examples / "maria-atlas.case.json").read_text(encoding="utf-8"))
    capture = json.loads((examples / "maria-atlas.capture.json").read_text(encoding="utf-8"))
    notes = 'Awkward text: Zoë ☃ 😀 "quoted" C:\\temp\\new \\u0041 line\nbreak\u2028\u0007'
    return draft_document({**case["description"], "additional_notes": notes}, capture["output"])


def unresolved_s1_draft(scenario: Scenario) -> str:
    """S1 v3 with a structurally valid constraint that HINT does not define."""
    candidate = json.loads(canonical_json(scenario))
    candidate["team_constraints"] = ["DataSovereigntyConstraint"]
    finding = {"kind": "unsupported_vocabulary", "path": "team_constraints", "term": "DataSovereigntyConstraint",
               "category": "Constraint", "message": "HINT has no data sovereignty constraint."}
    return draft_document({"full_description": "Synthetic test revision of S1."},
                          {"scenario": candidate, "diagnostics": [finding]}, candidate)


def rejection(text: str) -> str | None:
    """Why the production pipeline refuses this JSON as a canonical scenario."""
    try:
        graph_from_json(text)
    except ValueError as exc:
        return str(exc).splitlines()[0]


def version_records(source) -> dict[str, str]:
    """Hash of each version's own statements (metadata, JSON, checksum, revision) and its RDF."""
    metadata, records = source.read_graph(METADATA), {}
    for version in set(metadata.objects(None, DCAT.hasVersion)):
        own = [version, *metadata.objects(version, DCAT.distribution), *metadata.objects(version, PROV.wasGeneratedBy)]
        own += [checksum for node in own for checksum in metadata.objects(node, SPDX.checksum)]
        statements = "".join(sorted(f"{s.n3()} {p.n3()} {o.n3()}\n" for node in own for s, p, o in metadata.triples((node, None, None))))
        graph = metadata.value(version, APP.scenarioGraph)
        records[short(version)] = text_digest(statements + (digest(source.read_graph(graph)) if graph else "no graph"))
    return records


def replace(subject: URIRef, predicate: URIRef, value) -> str:
    return f"""DELETE {{ GRAPH <{METADATA}> {{ <{subject}> <{predicate}> ?old }} }}
        INSERT {{ GRAPH <{METADATA}> {{ <{subject}> <{predicate}> {value.n3()} }} }}
        WHERE {{ OPTIONAL {{ GRAPH <{METADATA}> {{ <{subject}> <{predicate}> ?old }} }} }}"""


def replace_graph(iri: URIRef, graph) -> str:
    triples = "\n".join(f"{s.n3()} {p.n3()} {o.n3()} ." for s, p, o in graph)
    return f"DELETE {{ GRAPH <{iri}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH <{iri}> {{ ?s ?p ?o }} }} ; INSERT DATA {{ GRAPH <{iri}> {{ {triples} }} }}"


def main() -> int:
    checks = Checks()
    check, evidence = checks.check, checks.evidence
    versions = s1_versions()
    draft, s1_draft = incomplete_draft(), unresolved_s1_draft(versions[3])
    resolved = json.loads(canonical_json(versions[3]))
    resolved["team_constraints"] = ["PrivacyConstraint"]
    versions[5] = Scenario.model_validate(resolved)
    texts = {**{f"s1:v{n}": canonical_json(s) for n, s in versions.items()}, "s1:v4": s1_draft, "maria-atlas:v1": draft}
    (HERE / "versions" / "s1-v5.json").write_bytes(texts["s1:v5"].encode("utf-8"))
    (HERE / "versions" / "maria-atlas-v1-draft.json").write_bytes(draft.encode("utf-8"))
    (HERE / "versions" / "s1-v4-draft.json").write_bytes(s1_draft.encode("utf-8"))

    with connect("issue-24-snapshots") as db:
        timings: dict[str, float] = {}

        def snapshot(version: URIRef) -> dict:
            (row,) = db.select(SNAPSHOT_QUERY, version=f"<{version}>")
            return row

        def step(name: str, *updates: str) -> None:
            """Commit a legitimate change, then check everything again from committed data."""
            before, started = version_records(db), time.perf_counter()
            problems = commit_if_consistent(db, *updates)
            timings[name] = round(time.perf_counter() - started, 2)
            after = version_records(db)
            check(f"{name}: committed; JSON, checksums, RDF and metadata are consistent",
                  not problems and inconsistencies(db) == [], problems)
            check(f"{name}: every earlier version is unchanged",
                  all(after.get(version) == record for version, record in before.items()), {"before": before, "after": after})

        def publish(number: int, change: str) -> str:
            scenario = versions[number]
            return publish_update("s1", number, scenario_graph(scenario), version_metadata(scenario, number, change, day=number))

        # 1, 2, 5, 6. Canonical JSON next to the metadata, and reconstruction from it.
        for number in (1, 2, 3):
            step(f"Create S1 v{number}", publish(number, CHANGES[number]))
        for number in (1, 2, 3):
            row = snapshot(version_iri("s1", number))
            rebuilt = Scenario.model_validate_json(row["json"])
            stored = db.read_graph(graph_iri("s1", number))
            check(f"S1 v{number}: stored JSON rebuilds an equal Scenario and the same RDF as the named graph",
                  row["json"] == texts[f"s1:v{number}"] and rebuilt == versions[number]
                  and isomorphic(scenario_graph(rebuilt), stored) and digest(scenario_graph(rebuilt)) == digest(stored))
        explicit = json.loads(texts["s1:v1"])
        explicit["goal"]["required_tasks"] = [task["id"] for task in explicit["tasks"]]
        explicit = Scenario.model_validate(explicit)
        check("Two different canonical JSON documents can give identical RDF, so RDF cannot replace the JSON",
              explicit != versions[1] and digest(scenario_graph(explicit)) == digest(scenario_graph(versions[1])))

        # 3. Drafts: an incomplete new scenario and an unresolved revision of S1.
        reasons = {"maria-atlas:v1": rejection(json.dumps(json.loads(draft)["scenario"])),
                   "s1:v4": rejection(json.dumps(json.loads(s1_draft)["scenario"]))}
        evidence["why_drafts_have_no_rdf"] = reasons
        check("The production pipeline rejects both draft candidates", all(reasons.values()), reasons)
        step("Create Maria/Atlas v1 (incomplete draft)", publish_update("maria-atlas", 1, None, draft_metadata(
            "maria-atlas", "Environmental research study", 1, draft, "Synthetic incomplete draft.", day=1)))
        step("Create S1 v4 (draft with an unknown concept)", publish_update("s1", 4, None, draft_metadata(
            "s1", versions[3].use_case.name, 4, s1_draft, "Synthetic draft revision with an unresolved constraint.", day=4)))
        row = snapshot(version_iri("maria-atlas", 1))
        findings = json.loads(row["json"])["interpretation"]
        evidence["draft_findings"] = [{k: d.get(k) for k in ("kind", "path", "message")} for d in findings["diagnostics"]]
        check("The incomplete draft is retrieved exactly, with its description, candidate and unresolved findings",
              row["json"] == draft and findings["status"] == "incomplete" and len(findings["diagnostics"]) > 0
              and row["kind"] == str(DRAFT) and "graph" not in row, row)
        check("No named graph exists for either draft",
              not len(db.read_graph(graph_iri("maria-atlas", 1))) and not len(db.read_graph(graph_iri("s1", 4))))
        state = version_records(db)
        db.update(publish_update("s1", 4, None, draft_metadata("s1", "Overwrite", 4, "{}", "Overwrite attempt", day=9)))
        check("Republishing an existing draft version changes nothing", version_records(db) == state)

        # Approval while the current version is a draft.
        step("Approve S1 v2", approve_update("s1", "review-1", review_metadata("s1", 2, "review-1", "approved", day=6)))
        current = db.select(load_query("management/current-version.rq"), scenario=f"<{scenario_iri('s1')}>")
        approved = lambda source=db: [short(r["version"]) for r in source.select(APPROVED_QUERY)]
        check("S1's current version is the v4 draft while v2 is approved",
              short(current[0]["version"]) == "s1:v4" and "graph" not in current[0] and approved() == ["s1:v2"], current)

        # 4, 7. Ways a draft might enter the approved corpus. 'bypass' is what the approved
        # corpus query returns when a writer skips the gate and commits the same change directly.
        study = ("maria-atlas", 1)
        study_version, study_graph = version_iri(*study), graph_iri(*study)
        approve = approve_update("maria-atlas", "review-1", review_metadata("maria-atlas", 1, "review-1", "approved", day=6))
        relabel = replace(study_version, APP.scenarioGraph, study_graph) + f""" ;
            DELETE DATA {{ GRAPH <{METADATA}> {{ <{study_version}> <{RDF.type}> <{DRAFT}> }} }} ;
            INSERT DATA {{ GRAPH <{METADATA}> {{ <{study_version}> <{RDF.type}> <{RDF_BACKED}> }} }}"""
        unlink = f"DELETE WHERE {{ GRAPH <{METADATA}> {{ <{study_version}> <{APP.scenarioGraph}> ?g }} }}"
        valid_rdf = scenario_graph(versions[2])
        invalid_v5 = json.loads(s1_draft)["scenario"]
        invalid_metadata = version_metadata(Scenario.model_validate(invalid_v5), 5, "Unknown concept", day=9)
        attempts = {
            "Approve the incomplete draft": [approve],
            "Approve the S1 v4 draft": [approve_update("s1", "review-9", review_metadata("s1", 4, "review-9", "approved", day=9))],
            "Relabel the draft as RDF-backed without a graph, then approve": [relabel, unlink, approve],
            "Relabel it with a graph reference that does not exist, then approve": [relabel, approve],
            "Relabel it and reuse S1 v2's graph, then approve": [
                relabel, replace(study_version, APP.scenarioGraph, graph_iri("s1", 2)), approve],
            "Relabel it with unrelated valid RDF in its own graph, then approve": [
                relabel, replace_graph(study_graph, valid_rdf), approve],
            "Publish JSON with an unknown HINT concept as RDF-backed, then approve": [
                publish_update("s1", 5, scenario_graph(versions[3]), invalid_metadata),
                approve_update("s1", "review-9", review_metadata("s1", 5, "review-9", "approved", day=9))],
        }
        state, outcome = version_records(db), {}
        for name, updates in attempts.items():
            problems = commit_if_consistent(db, *updates)
            unchanged = version_records(db) == state and approved() == ["s1:v2"]
            with db.transaction() as tx:  # Rolled back: only shows what a writer without the gate would achieve.
                for update in updates:
                    tx.update(update)
                bypass = [version for version in approved(tx) if version not in ("s1:v2",)]
            outcome[name] = {"problems": problems, "in_corpus_if_gate_bypassed": bool(bypass)}
            check(f"Blocked: {name}", problems and unchanged, outcome[name])
        evidence["corpus_attempts"] = outcome

        # 4, 6. Tampering with stored content, each in a transaction that is rolled back.
        def after(*updates: str) -> list[str]:
            with db.transaction() as tx:
                for update in updates:
                    tx.update(update)
                return inconsistencies(tx)

        v1_snapshot, v1_checksum, v1 = snapshot_iri("s1", 1), checksum_iri("s1", 1), version_iri("s1", 1)
        hexadecimal = URIRef("http://www.w3.org/2001/XMLSchema#hexBinary")
        reformatted = json.dumps(json.loads(texts["s1:v1"]), ensure_ascii=False)
        edits = {
            "JSON reformatted only": [replace(v1_snapshot, PROV.value, Literal(reformatted))],
            "JSON content changed": [replace(v1_snapshot, PROV.value, Literal(texts["s1:v3"]))],
            "JSON and checksum changed": [
                replace(v1_snapshot, PROV.value, Literal(texts["s1:v3"])),
                replace(v1_checksum, SPDX.checksumValue, Literal(text_digest(texts["s1:v3"]), datatype=hexadecimal))],
            "RDF graph changed": [replace_graph(graph_iri("s1", 1), scenario_graph(versions[3]))],
            "RDF graph deleted": [f"DROP GRAPH <{graph_iri('s1', 1)}>"],
            "Graph reference removed": [f"DELETE WHERE {{ GRAPH <{METADATA}> {{ <{v1}> <{APP.scenarioGraph}> ?g }} }}"],
            "Draft JSON changed": [replace(snapshot_iri(*study), PROV.value, Literal("{}"))],
        }
        found = {name: after(*updates) for name, updates in edits.items()}
        evidence["tampering"] = found
        expected = {
            "JSON reformatted only": "checksum-mismatches: s1:v1", "JSON content changed": "checksum-mismatches: s1:v1",
            "JSON and checksum changed": "JSON and RDF differ: s1:v1", "RDF graph changed": "JSON and RDF differ: s1:v1",
            "RDF graph deleted": "missing-graphs: s1:v1",
            "Graph reference removed": "SHACL: An RDF-backed version must reference one named graph IRI.",
            "Draft JSON changed": "checksum-mismatches: maria-atlas:v1",
        }
        for name, problem in expected.items():
            check(f"Detected: {name}", problem in found[name], found[name])
        check("Reformatting alone is caught only by the checksum",
              found["JSON reformatted only"] == ["checksum-mismatches: s1:v1", "checksum: s1:v1"], found["JSON reformatted only"])
        consistent = after(*edits["JSON and checksum changed"], *edits["RDF graph changed"])
        evidence["tampering"]["JSON, checksum and RDF all changed"] = consistent
        check("Limitation: changing JSON, checksum and RDF together is not detected", consistent == [], consistent)
        demoted = after(*edits["RDF graph deleted"], *edits["Graph reference removed"], f"""
            DELETE DATA {{ GRAPH <{METADATA}> {{ <{v1}> <{RDF.type}> <{RDF_BACKED}> }} }} ;
            INSERT DATA {{ GRAPH <{METADATA}> {{ <{v1}> <{RDF.type}> <{DRAFT}> }} }}""")
        evidence["tampering"]["Relabelled as a draft and graph deleted"] = demoted
        check("Limitation: relabelling an unapproved version as a draft and deleting its graph is not detected", demoted == [], demoted)

        # A resolved draft becomes a new RDF-backed version; the draft stays in the history.
        step("Create S1 v5 (resolves the draft)", publish(5, "Synthetic test revision: uses PrivacyConstraint."))
        step("Revoke S1 v2", revoke_update("s1", review_metadata("s1", 2, "review-2", "revoked", day=7)))
        check("After revocation the approved corpus is empty", approved() == [])
        history = db.select(load_query("management/version-history.rq"))
        evidence["history"] = history
        check("The history keeps all six versions with kind and generation time",
              [(short(r["version"]), short(r["kind"]).rsplit(":", 1)[-1], r["generated_at"][:10]) for r in history] == [
                  ("maria-atlas:v1", "DraftVersion", "2026-01-01"), ("s1:v1", "RdfBackedVersion", "2026-01-01"),
                  ("s1:v2", "RdfBackedVersion", "2026-01-02"), ("s1:v3", "RdfBackedVersion", "2026-01-03"),
                  ("s1:v4", "DraftVersion", "2026-01-04"), ("s1:v5", "RdfBackedVersion", "2026-01-05")], history)
        rows = {short(r["version"]): r for r in db.select(SNAPSHOT_QUERY)}
        evidence["checksums"] = {version: r["checksum"] for version, r in rows.items()}
        check("Every stored snapshot still equals the original text and its SHA-256",
              {v: (r["json"], r["checksum"]) for v, r in rows.items()} == {v: (t, text_digest(t)) for v, t in texts.items()})
        metadata = db.read_graph(METADATA)
        ended = {name: str(metadata.value(activity_iri("s1", name), PROV.endedAtTime))[:10] for name in ("review-1", "review-2")}
        check("Both reviews record when they ended", ended == {"review-1": "2026-01-06", "review-2": "2026-01-07"}, ended)

        json_bytes = sum(len(r["json"].encode("utf-8")) for r in rows.values())
        evidence["size"] = {"versions": len(rows), "metadata_triples": len(metadata), "json_bytes": json_bytes,
                            "metadata_ntriples_bytes": len(metadata.serialize(format="nt").encode("utf-8"))}
        evidence["seconds_with_write_transaction_open"] = timings
        metadata.serialize(HERE / "results" / "metadata-snapshots.ttl", format="turtle")
    return checks.finish("snapshots.json")


if __name__ == "__main__":
    sys.exit(main())

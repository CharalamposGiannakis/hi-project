# Architecture

Three pillars share one canonical `Scenario` JSON model and one technical validation pipeline. See the [README](../README.md) for the current workflow and API.

## Roles

- **Researchers** contribute scenarios from their domains. Technical reviewers provide engineering feedback.
- **Scientific Authority (Ilaria)** stewards the shared knowledge graph and makes scientific decisions.
- **Engineering (Babis)** builds, operates, and maintains the system.

## Pillar 1 — Scenario Builder with LLM Assistance

**Implemented · Phase 1A**

- The full-description editor, guided questions, additional notes, and structured editor share a draft. Researchers can correct HINT-backed fields and preview, export, or reopen incomplete drafts.
- On request, FastAPI sends the full description to VU Nebula with the `Scenario` schema and approved HINT vocabulary. The prompt asks Nebula to inventory entities before classifying them, so partial proposals can retain stated details and links even when HINT mappings are unresolved.
- The draft keeps the source sent to Nebula, generated proposal, findings, model, prompt version, and SHA-256 of the effective system prompt alongside the editable candidate. Researchers verify the proposal against the source. Regeneration requires confirmation before replacing an existing candidate.
- Explicit validation checks the edited candidate against the model and HINT, generates RDF, and runs SHACL.

**Planned.** Researchers choose when to submit a draft for scientific review. Submissions can include unresolved semantic issues.

#### Deferred

- **Phase 1B.** Natural-language edits to selected parts of an existing candidate, if researchers need them.
- **Evaluated · GO-KGC.** Independent experiments are documented in the [GO-KGC evaluation](go-kgc-evaluation.md). Nebula remains the current interpretation solution. Hybrid integration with GO-KGC and Wikidata remains future work.

## Pillar 2 — Scientific Knowledge Management

**Planned**

- Ilaria reviews the original description, proposed representation, and findings. She can correct the representation, approve it for publication, or reject the submission. Scientific approval is separate from technical validation.
- Preserve the original submission, revisions, and scientific decisions. Keep resolved issues in the permanent record.
- Classify issues by type and group related issues across scenarios for shared resolution. Resolutions may inform changes to HINT or the HI ontology.

### Accepted design

**Planned.** Production still saves one unversioned graph per scenario and reads approvals from operator configuration.

- **Versions.** Each scenario has immutable versions. A change creates a new version and never edits an earlier one. The latest version is current.
- **Two kinds of version.** `app:DraftVersion` holds an incomplete or unresolved draft and has no scenario graph. `app:RdfBackedVersion` holds valid canonical JSON and references its own named graph. Completing a draft creates a new version.
- **JSON and RDF.** Every version stores its exact JSON and a SHA-256 checksum. JSON is the source for reopening a scenario, and RDF is the representation for querying. RDF cannot replace the JSON because different canonical documents can produce identical RDF.
- **Scientific approval.** A review is a recorded activity with a reviewer, decision, and end time. The scenario points to at most one active approval, independently of its current version. Only an RDF-backed version can be approved. Revoking removes the pointer and keeps the history.
- **Controlled writes.** Only the FastAPI backend writes to managed graphs. Each change runs in one GraphDB transaction and commits only if the consistency checks pass:
  1. Metadata conforms to its SHACL shapes, which are separate from the scenario shapes.
  2. Referenced named graphs exist, and no scenario graph is unregistered.
  3. Checksums match the stored JSON.
  4. The JSON of a new RDF-backed version passes the current canonical pipeline and yields the stored RDF.
- **Historical validity.** Only new versions are validated against the current pipeline. Each version records its validation context: the result and the revisions of the application, `Scenario` schema, HI ontology, HINT vocabulary, RDF mapping, and validation rules used. Historical versions keep that context and their scientific approval. A pipeline change alone never invalidates them.

Metadata lives in its own named graph and uses existing standards where they fit:

| Vocabulary | Use |
| --- | --- |
| DCAT 3 | Catalogue, scenarios, versions, current and previous version, JSON distribution |
| PROV-O | Revision and review activities, agents, generation and end times, stored JSON text |
| DCTERMS | Titles, descriptions, identifiers |
| SPDX | SHA-256 checksum, as specified by DCAT 3 |
| `urn:hi-app:workflow:` (`app:`) | Version kind, scenario graph, reviewed version, decision, active approval |

### Prototype findings

Verified with GraphDB 10.8.14 and synthetic data for [Issue 24](https://github.com/CharalamposGiannakis/hi-project/issues/53). These results describe a prototype, not production behavior.

- S1 versions and drafts were stored and retrieved exactly. JSON, checksums, RDF, and metadata stayed consistent through creation, approval, and revocation.
- The full checks blocked all seven attempts to approve a draft or invalid scenario. SHACL alone missed three, and four reached the approved corpus when the checks were bypassed. Backend-only writes are therefore essential.
- Coordinated changes can escape detection, such as replacing JSON, checksum, and RDF together. Keep a copy of the checksums outside GraphDB.
- An open transaction blocks other writes, including during provisional Explorer queries. A write can still be applied after its client times out, so confirm the outcome before reporting a failure or retrying.
- GraphDB cannot execute a stored `SELECT` by name or IRI. SPARQL Templates accept only updates, and Saved Queries only store text. The backend must retrieve the query text and send it. This worked inside the provisional transaction, with two conditions:
  - Pass the selected graphs as `named-graph-uri`. `VALUES` misses newly staged graphs, and an unscoped query also reads unapproved versions.
  - Compare parameters in an explicit `FILTER`. Binding a variable that first occurs in an `OPTIONAL` returned false rows.

The prototype rechecks every stored version against the current pipeline. Production must limit that check to new versions, as described under **Historical validity**.

**Not yet verified:** recording the validation context and component revisions, synchronizing Saved Queries from Git, backend-only access control, reopening a stored version in the Builder, concurrent writers, and backup and restore of versions and metadata.

## Pillar 3 — Query & Exploration

**Implemented · Initial exploration.** The Explorer lists all twelve original CQs. CQ1, CQ2, CQ5, CQ6, CQ7, CQ8, CQ9, CQ10, and CQ11 run against explicitly selected scenario named graphs with inference disabled. CQ3, CQ4, and CQ12 await scientific clarification or ontology development and cannot execute. Results retain source scenarios and use the existing ontology and HINT reference graphs for labels.

Cross-scenario concept search covers capabilities, team and context constraints, execution methods, and evaluation and experiment metrics. Comparison pairs selected provisional or shared sources, including at least one provisional scenario, and matches exact HINT concept identifiers within each category. GraphDB checks overlap before limiting the displayed relationship rows. Common concepts retain their distinct relationships and source evidence. The result expresses recorded vocabulary overlap and differences in the available representations. Missing assertions and scientific equivalence require researcher interpretation.

The Builder stays open in the browser while the researcher explores. After successful technical validation, the researcher explicitly adds a snapshot to the Explorer's provisional session collection. The snapshot captures the validated canonical payload. Later edits invalidate the Builder's validation result and preserve earlier snapshots. Multiple additions receive distinct session source identities even when canonical scenario IDs match.

Validated canonical or complete Pillar 1 draft JSON uploads join that same collection. Researchers select session entries and authorized shared knowledge for queries and comparisons. FastAPI revalidates selected entries through the canonical RDF/HINT/SHACL pipeline, then stages them in fresh named graphs within an uncommitted GraphDB transaction and rolls back after the request. Session entries stay in browser memory and can be removed or deselected. Their canonical entity identities remain intact, so repeated copies of one use case do not establish the distinct use cases required by CQ10.

The operator supplies the IDs of saved graphs with an explicit scientific approval decision. If no such graph is available, the Explorer stages the bundled S1–S7 reference scenarios in the query transaction and labels them as experimental. Future review and publication metadata belongs to Pillar 2.

**Planned.** The Explorer selects approved versions from the Pillar 2 metadata, replacing the configured list. It never uses the current version as a substitute, since that can be an unapproved draft.

**Planned.** Git remains the source of truth for predefined queries. GraphDB Workbench Saved Queries will hold deployed copies for scientific inspection.

**Later.** More competency questions, SPARQL exploration, and LLM explanations grounded in query results.

## Persistence

**Planned.** One GraphDB repository holds scenario graphs, version metadata, and JSON snapshots, including drafts without RDF. Scenario storage needs no separate database. FastAPI registers each scenario once for review and exploration, and tracks its identity, owner, status, and history.

## Open engineering decisions

- **Workspace lifecycle and access.** Decide draft retention, researcher identification, and workspace permissions.
- **Revision history.** Decide which intermediate revisions to retain and how to keep the review handoff simple.
- **Component versions.** Only the HI ontology and the API declare a version today. Decide how to identify the `Scenario` schema, HINT, RDF mapping, and SHACL shapes, and how to detect altered historical graphs without rebuilding them through a newer pipeline.
- **Existing scenarios.** Decide how to migrate saved graphs that have no version or original JSON.
- **Query synchronization.** Decide in [Issue 27](https://github.com/CharalamposGiannakis/hi-project/issues/56) how Saved Queries are deployed from Git and kept in step with it.
- **Issue clustering.** Decide how to represent and group issues and whether LLM assistance is useful.

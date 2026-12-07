# Architecture decision records

This project is a prototype harness for an LLM app, built with open-source tools. It keeps changing. Each record here covers one phase of the build and shows the system as it stood when the phase closed.

Records 10-17 to 11-10 have a decision, a diagnosis, guiding policies, coherent actions, a build-buy-adopt call, a staffing rule, what would change the decision, evidence, and limits, in a standard engineering strategy shape. Records 11-29 and 12-01 have a direction, then for each step its decision, the blueprint searched, the options, and what would make it wrong, then an outcome. Record 12-01 calls its steps parts, and several add a "Why now". A record opened after ADR 12-01 takes the decision-record shape in `CONTRIBUTING.md` ("Writing the docs"); earlier records keep the shape they were accepted in.

Records are append-only: a later phase adds a record and does not edit a closed one. The one exception, on 2026-11-26, added to records 10-17 to 11-10 what their people own. A record's versions are its git history (`git log --follow -- docs/adr/<record>`): no version or date of last change is written into the file, and a commit that changes what a record says names it. Records 10-17 to 10-26 were written on 2026-10-29, after their phases closed, from the day notes, the changelog and the decision log. Since Day 7 each record is written step by step while its phase runs and gets its Outcome in the commit that closes the phase.

Day 5 was rebuilt after ADR 10-26 was accepted, so ADR 11-09 records the rebuilt phase and 10-26 keeps its own text and picture. Records up to 11-29 are named by the date their phase closed, and 12-01 by the date it was opened; each diagram carries its record's name. The diagrams for ADRs 10-17 to 11-10 are frozen files checked by hash: 10-17 to 10-25 were drawn from the page's earlier one-lane layout, 10-26 shows the eval gate as first built inside the app, and the architecture page they come from stays frozen at its last phase. From ADR 11-29 on, `tools/diagram.py` draws each diagram from its spec in `docs/adr/fig/`, with the frozen page's icons (`make adr-snapshot`). A test fails if a frozen file changes, or if a picture differs from a fresh render of its spec.

| ADR | Phase | Decision | Code at close |
|---|---|---|---|
| [10-17](10-17-router.md) | Day 1 | Route on a small model first and distrust its confidence | `853532b` |
| [10-20](10-20-contract.md) | Day 2 | Validate every model output and every tool argument | `5262b5b` |
| [10-21](10-21-memory.md) | Day 3 | Store incident memory in Postgres with pgvector | `21b4c4a` |
| [10-25](10-25-retrieval.md) | Day 4 | Retrieve with hybrid search and a reranker | `cd9283d` |
| [10-26](10-26-eval-gate.md) | Day 5 | Gate releases on measured answer quality | `1e7f27a` |
| [11-09](11-09-attestation.md) | Day 5, rebuilt | The eval gate is a harness component, attested in CI | `6f9e3ee` |
| [11-10](11-10-tracing.md) | Day 6 | Every run is an OpenTelemetry trace in a self-hosted backend | the commit that adds it |
| [11-29](11-29-trust-boundary.md) | Day 7 | The trust boundary, on the incident flow: the model proposes, the harness checks, signs, verifies and undoes | the commit that adds its Outcome |
| [12-01](12-01-agent-boundary.md) | Day 8 | Cost in the event log, one gateway for every model call, an agent that holds no authority, and code that answers first | the commit that adds its Outcome |

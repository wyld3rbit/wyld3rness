# Changelog

Notable changes to wyld3rness and its example app. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions will follow [Semantic Versioning](https://semver.org/) once releases begin. Each entry links the decision record that explains it.

## Unreleased

### Harness

- **The loop and its trust boundary.** `wyld3rness.loop.run`, `policy` and `budget`: one incident, at most three tries of observe, decide, check against a policy that reads the live system, sign each action for one use, apply, verify on the user stream, then keep or undo and retry with the history; otherwise the safe state and a hand-over. Every step is in the event log, and a restart never sends an act again. The journal can abandon an unfinished step. ([ADR 0008](docs/adr/0008-the-trust-boundary-on-the-incident-flow.md), step 5)
- **Gather first.** `wyld3rness.gather`: every source an incident needs is read before the model, each as its own step in the event log; a source that fails is recorded and named in the case, never dropped, and the others are still read. The Prometheus text parser moves here from simprod's recorder. ([ADR 0008](docs/adr/0008-the-trust-boundary-on-the-incident-flow.md), step 4)
- **Event log.** `wyld3rness.record`: every step of an incident is a typed event in a SQLite log, the incident's state is a fold over its events, and a crashed run resumes from them; a finished step is never run again, a step that started and never ended runs again only when the agent declares that harmless, and a second writer on one incident is refused. ([ADR 0008](docs/adr/0008-the-trust-boundary-on-the-incident-flow.md), step 3)
- **The validated contract moves into the harness.** `wyld3rness.contract`: a typed reply with one retry that carries the validation error, for any agent; FindyFixy calls it unchanged.
- **A second agent.** `examples/tinyagent`, outside the workspace, installs the harness wheel alone (`make harness-install`) and resumes to the same end when killed after any of its events.
- **Labels-only grading.** An app declares the judge metrics its cases use (`Session.metrics`, all four by default). With none, no judge runs, the cases are graded on their labels by exact match, and the gate's floors are on the label matches; a labels-only baseline is never compared with a judged run. ([ADR 0008](docs/adr/0008-the-trust-boundary-on-the-incident-flow.md), step 2)
- **Alert and severity rule.** `code/src/wyld3rness/loop/impact.py`: an incident starts when users fail five times faster than the SLO allows, and its severity is the share of user requests that failed (SEV1 over half, SEV2 over a tenth, SEV3 below), written down before any run.
- **Eval gate.** Runs an app on golden cases with known answers. Labels such as severity are matched exactly, and a judge model scores faithfulness, response relevancy, context recall and action quality. Each run is compared with a frozen baseline, with seeded bootstrap intervals, and fails on a measured regression or a judge failure rate above its cap. A negative control can never become a baseline. ([ADR 0005](docs/adr/0005-gate-releases-on-measured-answer-quality.md))
- **One interface for any app.** `SystemUnderTest` (`describe`, `answer`, `summarise`) separates the harness from the app. A test fails if the harness imports anything but the standard library, its declared dependencies and itself. ([ADR 0006](docs/adr/0006-eval-gate-as-harness-component-attested-in-ci.md))
- **Attested CI gate.** A full, clean, passing run writes an attestation: the hash of every answer-affecting file, found from the eval's import closure plus declared data, lock and compose files. CI recomputes the hashes in its own job and fails a change no passing run covers. ([ADR 0006](docs/adr/0006-eval-gate-as-harness-component-attested-in-ci.md))
- **Eval gate at every commit.** The pre-commit hook exports exactly the staged tree, gives it its own environment, refuses an import that escapes it, runs the eval gate there and adds the attestation to the same commit; a failed gate refuses the commit. A case whose judge inputs (question, reference, contexts, answer, proposed action, judge model and digest, prompts, judge code, embedder, lock) are identical to the attested run's keeps that run's score, which it names; `--no-reuse` judges every case. The pre-push hook checks each pushed commit's attestation, which merges and rebases would otherwise skip. `git commit <path>` is refused. This ends the old deadlock: an attested file could not be committed, because the gate refused an uncommitted tree. (`code/src/wyld3rness/eval/staged.py`, `reuse.py`)
- **Tracing.** Every run, eval case and command is an OpenTelemetry trace in a self-hosted Langfuse, with a span per step, eval scores on their case, and a cost on each model call from a committed reference price table. Export is batched on its own thread, so a slow or stopped backend does not slow a run. ([ADR 0007](docs/adr/0007-every-run-is-a-trace-in-a-self-hosted-backend.md))

### Example app: FindyFixy

- **On call.** `findyfixy.oncall`: FindyFixy's environment over simprod (each typed fix as the exact request its service runs, amounts set by the environment, the undo from the service's answer), its policy rules and two deciders, the triage graph with a budget on every model call and a runbook with none. simprod's storm driver gains a `loop` arm (`make oncall`) that runs the loop as its own process and judges it with its own scraper. ([ADR 0008](docs/adr/0008-the-trust-boundary-on-the-incident-flow.md), step 5)
- **A live path from an alert to a diagnosis.** `make diagnose` gathers simprod's metrics and deploy log into the event log, then the triage graph gives the typed diagnosis; it acts on nothing. A rerun resumes from the log, and with no source read no model is asked. The golden set's questions are now built by the same gather on each recorded snapshot, byte-identical to before. ([ADR 0008](docs/adr/0008-the-trust-boundary-on-the-incident-flow.md), step 4)
- **Judged on cause and fix.** FindyFixy's memory and golden set are now the incidents recorded from simprod (`make import-incidents`, `make ingest`, `make golden`): 113 incidents, 40 golden cases, 5 per cause. The eval gate grades its diagnosis, the cause (one of the eight fault kinds) and the fix (typed actions with their targets), by exact match; severity left its answer, since the harness computes it. Each action is its own shape in the schema the model server compiles into the grammar, so a target can only be given to the actions that take one. Two no-model baselines run on the same cases (`make eval-baselines`): the nearest past incident and a runbook of rules. The synthetic corpus and golden set are frozen as history. ([ADR 0008](docs/adr/0008-the-trust-boundary-on-the-incident-flow.md), step 2)
- **Small model first.** A small model answers, and a larger one takes the case when the answer is invalid after one retry or its confidence is low. ([ADR 0001](docs/adr/0001-route-small-model-first.md))
- **Output contract and tools.** Every answer is a validated record with one retry that carries the validation error. Tool arguments are validated inside the tool, and the deploy tool runs both directly and over MCP. ([ADR 0002](docs/adr/0002-validate-outputs-and-tool-arguments.md))
- **Incident memory.** Synthetic past incidents are chunked, embedded and stored in Postgres with pgvector by an ingestion job that is safe to re-run. ([ADR 0003](docs/adr/0003-incident-memory-in-postgres.md))
- **Hybrid retrieval.** Keyword and vector search fused by reciprocal rank, then a cross-encoder reranker, returning incidents rather than chunks. ([ADR 0004](docs/adr/0004-hybrid-retrieval-with-reranker.md))
- **Console.** A local page that runs a triage or an eval and shows each step on the live architecture diagram.

### Simulated production: simprod

- **Eight fault kinds and a recorder.** Five kinds join the three: a bad config push, a slow dependency, an expired credential, pool exhaustion and a full disk, each with its fix, its undo and the deployed setting it needs; the gateway gains a deploy log, a connection pool, queued notifications and a rotatable ledger credential, the ledger credential checks and disk quotas. `make record-incidents` writes one incident per seeded storm with the alert, the signals, the deploys, the true cause, the fix, the impact and the severity. The pilot of the eight kinds set WAIT 20 s and HOLD 30 s. It also found that a small connection pool ends a retry storm by itself (a bulkhead caps the writes waiting on the ledger), so the gateway ships with an effectively unbounded pool and only the pool storm deploys a small one; a caller that hangs up is counted (`http_client_gone_total`) instead of logged. Fault version 4 adds a partial slow dependency (the latency injected into 6% to 9% of notification calls), so small, SEV3 incidents are recorded too (`PARTIAL=1`); a lower-intensity hot shard was tried and still failed 17%, so it was left out. The default draws are unchanged.
- **simprod.** Three services under generated customer traffic, seeded faults that hurt them and typed actions that fix them, behind an allow-list edge, with a one-time signed pass per action from OpenBao. `make sim-up` starts it; `make load-test` and `make controls` test it. The harness gains the recovery rule, the action type and the pass it relies on (`code/src/wyld3rness/loop/`).

### Tooling and security

- Locked dependencies with a 7-day release cooldown, `make audit` for known vulnerabilities and unexpected startup hooks, and container images pinned by digest and scanned with Grype before first use.
- A privacy scanner in the pre-commit and pre-push hooks blocks personal data and secrets in files and commit metadata.
- Ruff and mypy in the hooks and in CI. CI runs with a read-only token and no secrets, with actions pinned by commit.
- `make check` covers documentation drift, the repository tools' tests and the privacy scan.
- Decision diagrams are drawn from a spec by `tools/diagram.py` with the console page's icons; the page's boxes carry their icons again.
- Every guide is in `docs/`, with the design and strategy in one document, `docs/design.md`. The root README is written for the user, `AGENTS.md` is for coding agents, and each package keeps a short README of its own.

### Known issues

- Linux installs pull PyTorch's GPU libraries although nothing uses a GPU, which slows CI. CPU-only wheels are planned with the service image.
- The model names come from an untracked `.env` file, so a model swap changes answers without failing CI. Only the judge is pinned, through the baseline.
- The stale-database check catches a changed embedding model name, not a new revision of the same model.
- The golden set is small and synthetic, and it has not yet exercised escalation.

## History

The step-by-step build log up to 2026-11-13, including the image scans and exceptions that earlier records cite, is preserved at [this commit](https://github.com/wyld3rbit/wyld3rness/blob/19f5c7a73ff58bfb98ad0afcb98374b1e8c360bd/code/CHANGELOG.md).

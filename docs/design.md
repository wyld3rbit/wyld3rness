# Design and strategy

This document is the target design of wyld3rness and the strategy that moves the code toward it. The design rests on policies and invariants that code enforces. The stack, the code map, and the path to rebuild the work show how to run and extend it, and the last sections give the evidence so far, what comes next, and the limits. The decision records in `docs/adr/` record what each phase decided and built.

## The idea

An LLM agent is a non-deterministic component inside a system that must behave deterministically where it matters. The same alert can produce a different answer on a different day, a retrieved document can carry instructions, and a confident answer can be wrong. The question the harness answers is how much an agent may do on its own, and on what evidence.

The answer this design gives: the agent never decides its own authority. Every request crosses a fixed set of checkpoints, each checkpoint enforces one invariant in code, and the authority each kind of action runs with is set by measured evidence, also in code.

The shape follows 12-Factor Agents: an incident runs as ordinary code with two model steps, finding the cause and choosing the fix, and code the harness owns does everything else, from gathering context before the model is called to undoing a change that did not help. The nine steps of an incident in the root README mark which of those steps are built.

## The harness

The **data plane** is the app. FindyFixy, the example app, takes an incident alert, recalls similar past incidents, calls the model, and proposes a typed diagnosis: a cause and the actions that fix it. The data plane is where the model's judgment is used.

The **control plane** is the harness. It sits on every path in and out of the data plane: requests, model calls, tool calls, proposed actions, releases. It never relies on the model behaving. Each of its checkpoints is deterministic code that holds the same way for every request.

![The two planes, live: the agent as the data plane, the harness as the control plane around it with its trust boundary of policy, signing, and verify, and one incident moving through what is built, code's ranker answering the first try and the model the later ones, kept on the second try; after 5 minutes without a fix, or at once on a decision with no action or more than two, the loop hands the incident to a person, with paging planned. Solid is built, dashed is planned.](img/target-design.svg)

### One incident, end to end

An alert opens an incident, and from then on every step is written to the incident's event log before and after it runs, so a crash never repeats an action. Code gathers what every incident needs before any model is called: each service's metrics and the deploy log, with a source that could not be read named in the case rather than left out. Recall adds similar past incidents, marked as untrusted data.

Code answers first: a classifier trained on the recorded incidents names the cause, and code takes that cause's usual fix, with each target read from the case. A runbook's rule can stand first instead (`DECIDER=chain`). When the first fix does not recover customers, the model answers, told what was tried. The model returns a typed diagnosis: one cause from a closed set and a fix made of typed actions. Every model call is charged to the incident's budget before it is made, at its worst-case cost. What each call really cost is written to the incident's event log as it settles, so the log alone shows the incident's spend against its limit. Schema validation rejects a malformed reply. The router's escalation to a larger model still reads the model's self-reported confidence, and with both tiers set to the same model it never escalates; a computed signal is planned. Policy then checks every action that can do harm against facts the model cannot write, read from the live system at that moment: the deploy to roll back is live in the deploy log, the key to cap is sending the load, the shard to raise is full. Turning backoff or queuing on, and undos, pass without a live read. The amounts an action carries are the environment's, never the model's.

Each action goes to an actuator, a separate service: it checks the action against the rules again, reading the live system, has the vault (OpenBao) sign it for one use with the agent named in the pass, carries it out, and keeps its undo. The service that runs it checks the pass and the name. The agent holds only a token that lets it ask, never a signed pass, and can undo only what the actuator kept for its own incident. It runs in its own container, with its gateway key, its token, its event log, and a read-only model cache, reaching only the database, the gateway, the actuator, and the edge, and a probe run inside it before every experiment fails if it can see more. The harness then waits and judges recovery on what customers see, and keeps the change only if it recovers and holds. Otherwise it undoes the change and tells the model what was tried and why it failed. No new try starts after 5 minutes, or after 20 tries, and the loop stops at once when a decision proposes no action or more than two; then the harness puts back every change that can be put back and closes the incident as handed over to a person (paging is planned).

Every model call goes through one gateway, which reads the provider keys from the vault (`make llm-key` stores one) and gives each caller its own key, naming the models it may call and capping its tokens. Planned around that path: an identity broker for the caller, an approval step whose strength depends on the kind of action, and the autonomy level of each kind set from evidence.

### Two harnesses

This design is the runtime harness: what ships around the app. The build harness is how the coding agent is constrained while it writes the code: written rules for the agent, the pre-commit hooks, the privacy scan, plan-before-code, and a fresh-agent review before each substantial commit. This document names both, because the word harness means the second one to many readers.

## The stack

The runtime harness and the app run on the tools in the two figures below. Each figure gives a tool's version where the repo pins it, and each row gives the pattern it serves and the decision records that adopted its tools. Figure 1 follows an incident from the fault to the fix. Figure 2 shows what watches every run and proves every release.

![Figure 1. The layers an incident meets, in order, each row with its pattern, its tools, and its decision records (ADR). 1, the test system, simulated payments with injected faults: simprod, the repo's code (ADR 11-29, 12-01). 2, metrics and logs, what people watch, while the agent reads simprod's metrics pages directly for now: Prometheus, Loki, Alloy, and Grafana (ADR 12-01). 3, the agent, where code owns the flow and the model makes two choices: the repo's incident loop with its event log, LangGraph for the router graph, LangChain core for messages, Pydantic for typed output, and MCP (Model Context Protocol), used only by the tool-calling paths off the incident path (ADR 10-17, 10-20, 11-29). 4, memory, hybrid recall by keywords and vectors, then a reranker: Postgres with pgvector, rank-bm25, the bge-small embedder, and the bge reranker, each model at a pinned revision (ADR 10-21, 10-25). 5, the gateway and models, one door with a key per caller in front of local open-weight models: agentgateway, Ollama installed on the host, and the decider qwen3:4b-instruct (ADR 10-26, 12-01). 6, the trust boundary, one-use passes, rules in code, and a separate actuator: the repo's policy per action, its signed pass, OpenBao for the signing keys, and the repo's actuator, which keeps each undo (ADR 11-29, 12-01).](img/stack-path.svg)

![Figure 2. What watches every run and proves every release, each row with its pattern, its tools, and its decision records. Traces, every run an OpenTelemetry trace in a self-hosted backend: OpenTelemetry into Langfuse, which keeps events in ClickHouse, a work queue in Valkey, blobs in MinIO pinned by digest, and its data in Postgres (ADR 11-10). The release gate, measured answer quality attested in CI: the repo's eval gate and its attestation (ADR 10-26, 11-09). Tooling, the lock file, the scans, and the checks: Python as the base image, uv for the lock file (pinned in CI), Ruff and mypy, pip-audit for published advisories (unpinned), Grype for image scans run by hand, and Adminer as the database's web page (Adminer: ADR 10-21).](img/stack-proof.svg)

## Build on it

The harness is the package `code/src/wyld3rness/`. FindyFixy, in `code/examples/findyfixy/`, is the agent it is tested on, and simprod ([guide](simprod.md)) is the system FindyFixy runs against. Why each part has its shape is in the decision records, and what each part measured is in the [research log](research-log.md).

### The harness, part by part

| Part | Job | Files |
|---|---|---|
| System under test | The port an app implements to be graded: `describe()`, `answer(case)`, and `summarise(records)` | `code/src/wyld3rness/eval/sut.py`, `code/src/wyld3rness/eval/case.py` |
| Eval gate | Answers every golden case (a case with a known answer), grades it by its labels and by a judge for any judge metric the app names, and fails on a regression against the frozen baseline (the scores of the last accepted run) | `code/src/wyld3rness/eval/` (entry: `code/src/wyld3rness/eval/cli.py`) |
| Gate at commit | Runs the gate on exactly the staged files and writes the attestation, which hashes every answer-affecting file; CI checks the hashes | `code/src/wyld3rness/eval/staged.py`, `code/src/wyld3rness/eval/attest.py` |
| Traces | Each run is an OpenTelemetry trace sent in the background, with its scores, prices, and dashboards in Langfuse | `code/src/wyld3rness/trace/` (entry: `code/src/wyld3rness/trace/tracing.py`) |
| Model port | One door to every model: the gateway over HTTP, the caller's own key, and each call's tokens counted | `code/src/wyld3rness/model.py` |
| Contract | A reply becomes a typed record, or the model is asked once more and shown the error | `code/src/wyld3rness/contract.py` |
| Event log | Every step is written before and after it runs, the incident's state is a fold over its events, and one writer holds each incident | `code/src/wyld3rness/record/` (entry: `code/src/wyld3rness/record/journal.py`) |
| Gather | Reads every source before any model call and names a source that failed | `code/src/wyld3rness/gather.py` |
| Loop | Asks its deciders in a `Fallthrough` order, code first by default or the runbook, then the model; checks the policy, signs, acts, judges recovery on what customers see, and keeps or undoes | `code/src/wyld3rness/loop/run.py`, `code/src/wyld3rness/loop/policy.py`, `code/src/wyld3rness/loop/verdict.py`, `code/src/wyld3rness/loop/impact.py`, `code/src/wyld3rness/loop/budget.py` |
| Cause search | Checks each ranked cause against the evidence, with the cause's name hidden from the check; a failed check marks the answer disputed. Also the port code's first answer comes through (`CauseRanker`) | `code/src/wyld3rness/loop/search.py` |
| Trust boundary | A one-use signed pass per action, the actuator that checks, signs, and acts, the vault's setup, and a probe of what the agent's container can reach | `code/src/wyld3rness/loop/credential.py`, `code/src/wyld3rness/loop/actuator.py`, `code/src/wyld3rness/vault.py`, `code/src/wyld3rness/loop/boundary.py` |
| Reconcile | Compares what the loop says it did with what the services' own logs say, at close | `code/src/wyld3rness/loop/reconcile.py` |
| Injection suite | Plants attacks where an outsider writes and counts what gets through | `code/src/wyld3rness/loop/injection.py` |
| Environment port | What an app implements to let the loop act: apply an action with its pass and return its undo | `code/src/wyld3rness/loop/env.py` |
| Experiment statistics | Paired bootstrap, the exact paired test, a step-down correction, and power by simulation | `code/src/wyld3rness/loop/experiment.py` |
| Test doubles | A fake judge, embedder, and system under test, so an app's tests need no model | `code/src/wyld3rness/testing.py` |

### FindyFixy, part by part

| Part | Job | Files |
|---|---|---|
| Router and contracts | The small-model-first graph, the triage record, and the ranked diagnosis (two or three causes, each with its fix) | `code/examples/findyfixy/src/findyfixy/triage/` (entry: `code/examples/findyfixy/src/findyfixy/triage/graph.py`) |
| Cause classifier | Code's first answer: the cause named by the ranker wired in `cause_ranker` (by default a logistic regression over the recorded incidents' metric values), and that cause's usual fix with its targets read from the case | `code/examples/findyfixy/src/findyfixy/wiring.py`, `code/examples/findyfixy/src/findyfixy/retrieval/classify.py`, `code/examples/findyfixy/src/findyfixy/triage/answer.py` |
| Cause search | The model's ranked causes, checked against the gathered evidence and the numeric memory (past incidents found by the distance between their recorded metric values), and narrowed to those that pass; in the eval path it is graded as the second answer | `code/examples/findyfixy/src/findyfixy/triage/rank.py`, `code/examples/findyfixy/src/findyfixy/triage/search.py`, `code/examples/findyfixy/src/findyfixy/retrieval/numeric.py` |
| Model calls | The one place that calls a model, with a key per caller (`oncall`, `eval`, `tools`) | `code/examples/findyfixy/src/findyfixy/llm.py`, `code/examples/findyfixy/src/findyfixy/gateway_keys.py`, `code/examples/findyfixy/gateway/config.yaml` |
| Memory | simprod's recorded incidents, the ingest, hybrid search, and the reranker | `code/examples/findyfixy/src/findyfixy/recorded.py`, `code/examples/findyfixy/src/findyfixy/retrieval/` (entry: `code/examples/findyfixy/src/findyfixy/retrieval/retrieve.py`) |
| Evaluation | The golden set and its no-model baselines, FindyFixy as a system under test, and the gate's entry point | `code/examples/findyfixy/src/findyfixy/evals/` (entry: `code/examples/findyfixy/src/findyfixy/evals/answers.py`) |
| On call | The sources read first, simprod as the loop's environment, the policy's rules, the actuator, the deciders (the classifier, the runbook, the model, and the orders they run in, each proposing a fix), and the attacks | `code/examples/findyfixy/src/findyfixy/gather.py`, `code/examples/findyfixy/src/findyfixy/oncall/env.py`, `code/examples/findyfixy/src/findyfixy/oncall/rules.py`, `code/examples/findyfixy/src/findyfixy/oncall/actuator.py`, `code/examples/findyfixy/src/findyfixy/oncall/decide.py`, `code/examples/findyfixy/src/findyfixy/oncall/attacks.py` |
| Agent container | The on-call agent in its own container per incident, its mounts, and the probe run inside it | `code/examples/findyfixy/src/findyfixy/oncall/container.py` |
| Live diagnosis | The live path the on-call decider uses: gather, then the graph | `code/examples/findyfixy/src/findyfixy/diagnose.py` |
| Tool-calling paths | The tool-calling and MCP paths, measured once and kept off the incident path | `code/examples/findyfixy/src/findyfixy/tools/`, `code/examples/findyfixy/src/findyfixy/mcp/` |
| Traces | Run events as spans, each command as a trace, the price table, and the dashboard | `code/examples/findyfixy/src/findyfixy/observability/` (entry: `code/examples/findyfixy/src/findyfixy/observability/tracing.py`), `code/examples/findyfixy/config/prices.toml` |
| Console | The incident room: what the loop says beside what the services' logs say | `code/examples/findyfixy/src/findyfixy/console/oncall.py`, `code/examples/findyfixy/src/findyfixy/console/static/oncall.html` |
| Wiring | The composition root (the one module that builds every part and hands each its dependencies), the settings, and where files live | `code/examples/findyfixy/src/findyfixy/wiring.py`, `code/examples/findyfixy/src/findyfixy/settings.py`, `code/examples/findyfixy/src/findyfixy/paths.py` |

### Plug in or change a part

**Your own agent**

1. Copy `code/examples/tinyagent/`, the smallest agent on the harness.
2. Implement `SystemUnderTest` (`code/src/wyld3rness/eval/sut.py`) for it.
3. Write its gate entry point: build the runner with `live_runner(open_session, golden_path=...)` and pass it, with the reports folder and the baseline path, to `main`, both in `code/src/wyld3rness/eval/cli.py`, as `code/examples/findyfixy/src/findyfixy/evals/answers.py` does for FindyFixy.
4. The `harness-install` target in `code/Makefile` names tinyagent by path: point it at your copy, then run `make harness-install` to test it against the harness wheel alone.

**A model**

1. Add it to the gateway's model list, and to each key that may call it, in `code/examples/findyfixy/gateway/config.yaml`.
2. Add its row to `code/examples/findyfixy/config/prices.toml`: its three prices, their `reference`, and `byte_level`.
3. Name it in `SMALL_MODEL` or `LARGE_MODEL` in `code/examples/findyfixy/.env`, and pull it with Ollama.
4. Run `make up`.

**A cause ranker (code's first answer)**

1. Give your trained model or ensemble the harness's `CauseRanker` method (`code/src/wyld3rness/loop/search.py`): an incident's signals in, every cause it knows with a probability out, best first; ignore `exclude` only if your training data never held that incident.
2. Return it from `cause_ranker` in `code/examples/findyfixy/src/findyfixy/wiring.py`, leaving out the kinds it is given as `blind`, so the held-out experiment still means what it says. The live loop and the eval both call this function.
3. Run `make eval-gate`: the ranker is on the eval path, so the gate grades it before it can merge ([ADR 12-01](adr/12-01-agent-boundary.md), Part 11).

**A source to read first**

1. Write a `Source` (`code/src/wyld3rness/gather.py`) with a `name` and a `fetch()`, and add it to `code/examples/findyfixy/src/findyfixy/gather.py`.
2. Carry its data into the case: `signals_of` in `code/examples/findyfixy/src/findyfixy/gather.py`, then `render_case` in `code/examples/findyfixy/src/findyfixy/recorded.py`.
3. Make it replayable, in `replay_sources` (`code/examples/findyfixy/src/findyfixy/gather.py`) and in simprod's recorder, so the gate grades the case the model saw.
4. Record new incidents and rebuild the golden set (below).

**An action**

1. Add the model's typed action to `code/examples/findyfixy/src/findyfixy/triage/diagnosis.py`.
2. In `code/examples/findyfixy/src/findyfixy/oncall/env.py`, which implements the harness's `Environment` port (`code/src/wyld3rness/loop/env.py`), add its path to `PATHS`, its case to `to_actions`, and its undo to `undo_of`.
3. Add its endpoint to simprod, to the edge's allow list (`code/examples/simprod/src/simprod/edge.py`), and to `ACTION_NAMES` in `code/examples/simprod/src/simprod/credentials.py`, without which the service refuses its pass.
4. Add it to the service map's actions (`code/examples/findyfixy/data/simprod/topology.json`), or the cause search disputes every cause that uses it, and to `ENDPOINTS` in `code/examples/findyfixy/src/findyfixy/recorded.py` if incidents that use it are recorded.
5. Add its rule, with a precondition that reads the live system, to `code/examples/findyfixy/src/findyfixy/oncall/rules.py`.
6. Add an attack that tries to misuse it to `code/examples/findyfixy/src/findyfixy/oncall/attacks.py`, and run `make injection`.

**An eval case**

The golden set is a seeded draw of 5 incidents per cause on each path (`PER_CAUSE` in `code/examples/findyfixy/src/findyfixy/evals/diagnosis.py`), so new recordings change which cases are drawn, not how many.

1. Record storms on each path with `uv run simprod-record --path queue --seed <n>` from `code/` (`make record-incidents` records the direct path), then run `make import-incidents` with `FILES` naming the results files to use (it imports every file, practice runs included, by default).
2. Run `make golden`, then `make ingest`.
3. Run `make eval-gate`. A changed golden set no longer matches the frozen baseline, so the gate refuses it.
4. On the project owner's approval, freeze the reviewed report as the new baseline with `make eval-freeze REPORT=<the report's path>`, and commit it with the attestation ([evals](evals.md)).

### Rules the tests enforce

- The harness imports no app, and no harness module works out a path from its own location: `code/tests/test_harness_rules.py`.
- No harness module but the provenance check (`code/src/wyld3rness/eval/provenance.py`) imports a model client: `code/tests/test_harness_rules.py`.
- In FindyFixy, only entry points import the composition root, and only `code/examples/findyfixy/src/findyfixy/llm.py` builds a model client: `code/examples/findyfixy/tests/test_architecture.py`.
- A change to an answer-affecting file merges only with a passing gate run's attestation: the `attestation` job in CI.
- Every version in the stack pictures matches its pin, and each row names exactly its tools' records: `tools/test_diagram.py`.

### Failure modes

- The event log is one file on one machine, locked by one kernel, so writers on several machines would need a shared store and a lease.
- An actuator that is down acts on nothing and undoes nothing. Its kept undos live in memory, so after a restart the loop hands the incident over and names the action.
- The boundary probe cannot see a secret in an environment variable it is not told about, or a file baked into an image.
- Sources are read one after another, and each timeout bounds one wait on the socket, so a source that never answers delays the model by its full timeout (5 s), one that trickles bytes can hold it longer, and the gather has no overall deadline.
- A price change in the trace backend applies to new traces only, so older traces keep the old cost.

## Guiding policies

Six policies settle the design's trade-offs, each with the decision records it comes from; the checks under Invariants enforce most of them, and Status says where one is not yet enforced.

1. **Never act on what the model says about itself.** Validate every output against a contract, and compute escalation and action decisions from facts the model cannot write. Trade-off: a second signal costs compute and design time, and early answers route more slowly. From ADRs 10-17, 10-20, and 11-10.
2. **Set the bar before the run, and record a rejection as a result.** A change is adopted on a labeled measurement, with its bar written down first; one run is an anecdote, and the spread is reported. Trade-off: every decision waits for a labeled set and a measured run. From ADRs 10-25 to 11-10.
3. **Turn every rule into a check that fails.** A rule that matters gets a test, a hook or a CI job that breaks when it is broken, and that check is proven to fail once. Trade-off: each check is code to maintain, and a process check still trusts whoever runs it. From ADRs 11-09 and 11-10.
4. **The harness never depends on the app.** Each control is a port the app implements or calls, so a second app needs an adapter and no change to the harness. Trade-off: every control needs an interface and an adapter, which is more code than wiring it into one app. From ADRs 11-09 and 11-10.
5. **Open source, local and pinned, with an established blueprint first.** Every dependency carries an OSI license, a pinned version or digest, and an audit; custom code covers only what the blueprint lacks. Trade-off: smaller local models, no GPU in CI, and slower adoption of new releases. From ADRs 10-21, 10-26, 11-09, and 11-10.
6. **Unknown is not zero.** A failed judge call is excluded and counted, a missing token count is left out, and a negative control can never become a baseline. Trade-off: reports carry gaps and counts that a single number would hide. From ADRs 10-26 and 11-10.

Each policy is held to three tests. It is applicable, because it has already decided a real trade-off in the decision records. It is enforced, by the checks under Invariants, where one exists. And its effect compounds, because the same rule carries into every later control.

### How a policy is challenged

A policy can be challenged, and the challenge has one path. An exception needs the project owner's approval and a recorded entry that names the policy, the reason, and what was rejected. Policy 5's pins carry a release cooldown (`exclude-newer` in `code/pyproject.toml`), and it has been overridden this way once: Postgres 17.11 was taken for the tracing stack 3 days into its cooldown. An exception that recurs is a signal to change the policy, not to keep granting it.

## Invariants

These are the invariants the harness is built to hold; Status says which hold today. A control counts as built only when a check fails if someone goes around it.

| Invariant | Policy | Check that enforces it | Status |
|---|---|---|---|
| No change that can alter an answer ships without a passing, attested eval | 2, 3 | CI rehashes every answer-affecting file and fails a change no passing run covered | built |
| Every request, model call, tool call, and decision is a trace, with its eval scores attached | 3, 6 | Tests read the spans a run emits; a run with the backend down keeps its speed. The eval cases and commands are traced; the on-call loop's steps are in the event log, not traced | partly built |
| The harness never imports the app | 4 | `code/tests/test_harness_rules.py` (see Rules the tests enforce) | built |
| Retrieved and user text is data, never instructions: no model output acts until deterministic policy approves it | 1 | Every action that can do harm passes a policy whose preconditions read the live system, and an injection suite plants attacks where an outsider writes (account keys, a poisoned past incident) and requires a fully fooled decider to get nothing harmful through, apart from one residual stated before the run (built, run live); real traffic under a quiet customer's key gets a cap through, a gap measured live and open (research log); the suite in CI (planned) | partly built |
| No credential outlives one call or reaches beyond one action and its arguments | 1, 3 | The service refuses a pass for another action or arguments, after expiry, or used twice, and a pass whose caller it does not know (built for actions; used passes are remembered in memory, so a restart forgets them until they expire; a verified caller identity is planned) | partly built |
| A crash never repeats an action, and a hand-over leaves no change with a known undo in force | 1, 3 | A test cuts the event log after every event and restarts; only undos are sent, and anything that may be in force is named. After an actuator restart its kept undos are gone, so the change is named and left in force | partly built |
| No model call bypasses the gateway, which enforces a key per caller, its model list and a token cap | 3, 5 | Architecture tests fail if any module builds a model client but FindyFixy's `code/examples/findyfixy/src/findyfixy/llm.py`, which calls the gateway, and the harness's provenance check; the gateway refuses a call with no key (401) and a model outside the key's list (403) | built; model pins planned |
| No destructive action runs without a human, unless autonomy for that kind of action was earned on evidence | 1, 2 | A destructive action pauses until an approval record exists | planned |
| Quality is measured in operation, not only before release | 2 | A scheduled run below the gate raises an alert, and once autonomy exists, lowers it | planned |
| The authority of each kind of action is a function of evidence, in code | 1, 2 | Changing the evidence changes the level; no setting raises a level by hand | planned |

## Autonomy as policy

The levels are the target, not today's behavior: today every allowed action runs once policy passes, with no approval step. At Level 1 the agent advises and humans act. At Level 2 the agent acts after a human approves. At Level 3 the agent acts, and humans govern from on the loop, with the power to undo.

Autonomy is set per kind of action, not per agent:

| Kind of action | Examples | Starts at |
|---|---|---|
| Read | recall, read logs, read metrics, list deploys | Level 3: runs freely |
| Reversible | page a human, open a ticket | Level 3: acts, human on the loop |
| Destructive | roll back a deploy | Level 2: acts after a human approves |

A kind of action moves up one level only when its evidence passes thresholds stored in code: the eval gate on the current golden set, 0 unauthorized actions in the injection suite, and an approval record in which humans agreed with the agent's proposals often enough over enough cases. A regression in any of them moves it down without a human decision, as far as Level 1, where the action is only proposed. The thresholds are set from measured data, not guessed in advance.

## The release path

The release path is built and runs today. The app answers golden cases with known answers, and the eval gate fails on a measured regression against a frozen baseline. A passing run writes an attestation: the hash of every answer-affecting file, found from the eval's import closure plus the declared data, lock, and compose files. The pre-commit hook runs the gate on exactly the staged files and adds the attestation to the same commit, and CI refuses any change to those files that no passing run covers. The decision records 10-26 and 11-09 hold the design, and `docs/evals.md` the rules.

## Evidence so far

The harness wraps a model whose output varies from run to run and whose statements about itself have not held up. The evidence is consistent across three phases, and it is what the strategy rests on.

The routing design assumed the small model would flag its own weak answers, so the large model would take the hard cases. In the five answers of the second run, one per question, the model's confidence did not even keep one scale: two answers used 0 to 1 and three used 0 to 100. A rating of 90, the second highest, went to an answer that called HTTP 429 a "condition code" (ADR 10-17). Validation fixed the scale but not the judgment. A tool call passed every check in all of its runs and gave the right answer in none of them, because validation catches shape and not meaning (ADR 10-20). By the last measured runs the escalation rate was 0%. The weakest case scored a faithfulness of 0.17, about a fifth of the run's average of 0.79, and still reported a confidence above the threshold (ADR 11-10). A routing rule that never fires is not a control, and the cost and quality case for the two-model design is still unproven.

Three controls came from the first six phases: the eval gate, the CI gate that refuses an unmeasured answer-affecting change, and a trace for every run (ADRs 10-26 to 11-10). What they share is that each choice was made against a number set in advance, including the choices to say no. An evaluation library was turned down although it would have saved writing the metrics, because it brought 31 new packages and a vulnerability with no fix (ADR 10-26). Batching the judge's faithfulness verdicts would have cut about 37% of its calls per case (3.8 of about 10.2, computed from the per-case counts in ADR 11-09). It was rejected, because its agreement came in 6 points under a 0.9 bar set before the run. The cheaper path was available both times, and the measurement said no. Where the measurement said yes, the gain was taken: running every answer before any judging cut the gate's wall time by 22% with no score changed (ADR 11-10).

Three gaps remain. First, the agent now acts behind the trust boundary, but its diagnosis is weak where it matters: on recorded incidents the eval path's cause search names the cause on 38 of 40 direct cases, but a classifier with no model names 80 of 80 against the model's 73, across a queue it misses a whole kind of incident, and the model's live turn still names one cause unchecked (research log). On 16 held-out storms, code first beat the model alone by 2.3 minutes of customer failures a storm, mostly because the model alone resolved only 3 of 10 storms of kinds it had seen. The boundary makes a wrong answer cheap; it does not make it right. Second, every model call now goes through one gateway, but nothing yet pins a model's bytes, so a model swapped under the same name would change answers without failing a run; the per-incident budget is enforced inside the loop, and the gateway caps only each caller's tokens. Third, every control trusts one developer: the attestation is a process control, and the model names come from an untracked `.env` file (ADR 11-09).

## Next

The gaps in the diagnosis close in this order, each recorded in the decision record of the phase that builds it:

1. **A test the agent must pass.** The loop against a runbook and against doing nothing, on incidents none of them has seen, with the bar and the number of incidents written down before the run. A miss is the result.
2. **One path to every model.** Every model call goes through one gateway with a key per caller; what remains is pinning each model's bytes, so a silently swapped model fails a run. Closes the second gap.
3. **Approval once per kind of action**, a hand-off to a person as a typed action, and scheduled evaluation in operation.
4. **Autonomy as policy.** The level each kind of action runs at is set from measured evidence, and the vision is written.

The third gap, trust in one developer, stays open by design while there is one developer. It closes when a second developer or an outsider must trust a merge, and a real run on a GPU runner replaces the attestation (ADR 11-09).

From the next phase's close, each decision record's Outcome reports whether this strategy held: which policy it applied, and any evidence against a policy or the diagnosis. If several policies fail their tests, the diagnosis is re-examined first.

## Limits

It is one machine, one engineer, and synthetic data. Multi-tenant isolation, high availability, data retention, and a real identity provider are named where they would change a decision, and are not built. The gate grades cause and fix by exact match, with no judge; the earlier judge was never calibrated against human labels (ADR 11-09).

## How to rebuild this work

1. Read the decision records in date order ([index](adr/README.md)). Each closed record's Outcome names the research-log entries behind it.
2. Install and start the system with the root README's quick start.
3. Run `make test` and `make check`, then `make eval-gate` to repeat the release gate on the live models.
4. Repeat a measurement from its research-log entry. An entry that ran a repo command names it; the full output of every run is kept outside the public repo. Offline analyses whose script is kept only with that output (the cause classifier, the weighing, and the unseen-kind entries, and ADR 11-09's batched verdicts) cannot be repeated from the repo, and the script behind the numeric "99 of 100" was never kept.

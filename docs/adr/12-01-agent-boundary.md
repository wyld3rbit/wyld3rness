# ADR 12-01: Cost you can see, one door to every model, and an agent that holds no authority

Status: accepted; Day 8 closed. Written while Day 8 ran, from decisions taken in its step plans. It keeps the date its first sections were written, as the index names it, rather than being renamed at close as first planned, so every link to it stays valid.
Phase: Day 8. Code at close: the commit that adds the Outcome below.

## Direction

Day 7 closed with a loop that checks, signs, verifies and undoes every action, and three gaps the replan moved to the front of Day 8. The budget's charges lived only in memory, so no run recorded what an incident spent. Model calls went straight to Ollama from seven places, so no key or list said who may call which model, and a clone could not use a hosted model without editing code. And the one-use pass was signed inside the agent's own process, so a hijacked package in that process could get anything signed. Day 8's cause search adds model calls to every incident, so all three are closed first. The design's ground is unchanged: the model makes two decisions (what is wrong, what to do), and code the harness owns does everything else.

## Part 1: each incident's spend in its event log

![Day 8, part 1: every model call reserves its worst case, settles on the provider's token counts, and becomes a charged event](img/12-01-spend.svg)

**Decision.** Each settled model call becomes a `charged` event in the incident's event log, with the model, what was reserved, the real cost, the tokens and the incident's limit. The incident room and the experiment read spend from the log's fold, so a restarted run counts the crashed run's calls too. The harness writes it through the journal (`wyld3rness.loop.budget` hands each settled charge to `on_charge`), so any agent gets it.

**Blueprint searched.** Event sourcing, already the event log's shape since Day 7: state is a fold over events. Langfuse's cost views price traces, but they sit outside the incident's record and price only what reaches them.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| A charged event in the event log (chosen) | spend per incident survives a crash and is read like every other step | one more event kind to keep stable |
| Spend in the run summary only | fewest changes | lost when a run crashes before its summary |
| Langfuse's cost dashboard alone | no new code | not tied to the incident; prices only traced calls |
| Do nothing | nothing | spend never recorded, only that no incident went over |

**What would make it wrong.** If the log's sum and Langfuse's total for the same calls disagree beyond rounding, one of them prices or counts calls differently, and the log cannot be the record of cost.

## Part 2: every model call through one gateway

![Day 8, part 2: every caller reaches a model only through the gateway, with its own key, its own model list and a token cap](img/12-01-gateway.svg)

**Decision.** Every model call goes through agentgateway v1.7.0 (Apache 2.0, a Linux Foundation project), standalone on 127.0.0.1, pinned by digest, with static backends only and no CONNECT, dynamic backends or MCP. Each caller has its own key and model list (`oncall`, `eval`, `tools`), and each key's tokens are capped as a backstop to the per-incident budget. The harness's model port (`wyld3rness.model`) is the only code that talks to a model: standard-library HTTP to the gateway's OpenAI-compatible endpoint, sending a prompt and an output schema and returning text and token counts. An architecture test fails if any other harness module imports a model client. The budget's worst case counts the schema's bytes as input, since a hosted API bills it, and a model whose price row does not declare a byte-level tokenizer is refused.

**Blueprint searched.** Open-source model gateways, compared on governance, size, and what was measured here. agentgateway enforced the schema on Ollama, returned token counts, refused a call with no key (401) and a model outside the key's list (403), and used 9 MB of memory. A Grype scan found one High, in glibc, accepted because the gateway listens on 127.0.0.1 only.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| agentgateway, standalone (chosen) | foundation governance, keys and lists per caller, 9 MB | a young project: five advisories fixed in v1.8.0 cover features turned off here |
| Bifrost | similar features | single vendor; 214 MB against 9 MB; OpenSSL findings in its base image |
| LiteLLM | the widest provider list | a heavy service; exploited vulnerabilities in 2026, including a PyPI compromise |
| Envoy AI Gateway, kgateway, Higress | mature proxies underneath | Kubernetes-only or Kubernetes-first |
| Do nothing | no new service | no key per caller; a hosted model needs code edits |

**What would make it wrong.** If answers change through the gateway's structured-output route, the gateway changes what it carries. The evaluation gate through it passed (14 of 40 causes and 15 of 40 fixes, as before the gateway).

## Part 3: an agent that holds no authority

![Day 8, part 3: the agent asks; the actuator checks the rules, has the vault sign, carries the action out and keeps its undo](img/12-01-actuator.svg)

**Decision.** Four changes. The vault, the actuator and the agent's container came in that order, because each one's reason was found while building the one before; provider keys follow the approved plan.

1. **One vault that keeps its keys.** OpenBao moves from simprod's compose file into the harness's own infra, started first by `make up`, with Raft storage as one node on a named volume, so a restart keeps the signing key and starts sealed. The vault's folder on the host has one subfolder per container, mounted as a folder, because a pass is renewed by renaming a new file over the old one, and a container that mounted the file keeps the revoked one.
2. **An actuator, not a signer.** A harness service (`wyld3rness.loop.actuator`) checks each action against the app's rules, read when the action is asked for, has OpenBao sign it with the caller named in the pass, carries it out, and keeps its undo from the service's reply. The agent holds one token that lets it ask. An undo it sends runs only if the actuator kept it for that incident and caller. The driver opens each incident with its alert time, because a rule depends on it. Each pass names its caller, and simprod refuses a caller its compose file does not name.
3. **The agent in its own container.** FindyFixy's agent runs one container per incident on an internal network with the actuator, the gateway, the database and simprod's edge. It holds its gateway key, its actuator token, the event-log folder and the embedder's weights read-only. A boundary probe (`wyld3rness.loop.boundary`), run inside it before every experiment, fails if its mounts are not the ones it was given, if a container runtime is in reach, or if the vault or the internet answers.
4. **Provider keys only in OpenBao.** A hosted provider's API key is entered with `make llm-key`, never echoed, and stored in OpenBao's key store. A key writer beside the gateway (OpenBao Agent, with a pass that may only read those keys) renders each key into a memory-only volume that the gateway mounts read-only, and the gateway reads it as `params.apiKey: {file: ...}` and reloads when it changes. Rejected: OpenBao Agent supervising the gateway's process (it needs its own binary inside the gateway's distroless image, and puts the key in the gateway's environment); rendering the whole gateway config (the key inline beside the policy).

**Why not a vault and a signer alone.** On one machine with one user, a vault policy only binds a caller that uses its own pass. A process running as that user can read the root token from disk and drive the container runtime, so a policy stops nothing a hijacked package in the agent would do. The process boundary is what holds. And a signer that only signs cannot judge an undo: for 5 of FindyFixy's 9 action kinds (56%), the undo's value exists only in the service's reply, and the rule that refuses a harmful action also refuses its undo (it refuses turning backoff off, which undoes turning it on).

**Blueprint searched.** A policy decision point outside the caller (OPA's model), as in Day 7. The saga pattern's compensating action, kept by the component that ran the step. Container least privilege: a read-only root filesystem, no capabilities, and mounts named one by one. The first build of Day 7 (tag `archive/part-07`) split the agent into a container with no key; its image installed dependencies from the lock file with hashes, which both new images reuse.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| Vault in infra, actuator, agent in its own container (chosen) | a hijacked agent reaches no pass, no other key, no runtime | the actuator is in every action's path (fails closed); kept undos live in its memory |
| Vault and signer, agent left on the host | the right structure for production | on this machine a policy only; the goal is not met |
| A signer that reads each old value itself | no actuator in the act path | every old value must be readable from the edge (unmeasured for per-key caps and per-shard quotas) |
| Do nothing | nothing | the sign pass stays readable by the agent's process |

The agent's image takes torch's default build, whose Linux wheels carry its GPU libraries: 2.68 of the 3.21 GB its heavy packages download (83%) are never loaded on a VM with no GPU, and the image is 3.42 GB. A CPU-only torch from PyTorch's own index (159 MB against 454 MB) was rejected to keep one package index under the release cooldown.

**What would make it wrong.** If the probe passes while the agent can read anything outside its own mounts, the boundary is a claim. If the actuator's added time per action grows past what the loop's wait windows absorb, the design costs recovery time. Measured on 3 live storms through the actuator: 3 of 3 resolved on the first try, the act step took 26 ms at the median against 17 ms for 144 directly signed acts before, and spend was about $0.0001 per incident against a $0.005 limit.

## Part 4: one priced record per model call

![Day 8, part 4: the model port names its trace in each call, the gateway's record is the only one priced, and every record prices the same token counts from one table](img/12-01-cost.svg)

**Decision.** The gateway's record of a model call is the one priced record. The harness's model port sends a W3C `traceparent` header with each call made inside a trace, so the gateway's record joins the trace of the code that made the call, and the app's own record of the call (and the judge's) becomes a plain span that keeps the prompt and the reply but carries no usage. The gateway adds the caller's name from its key to the record. The price table gains a price for prompt-cache reads, and the trace backend gets a price for each token type the gateway reports. One harness function prices a call (uncached input, cache reads and output, each at its own price); the budget's settle, the event log's `charged` event and the evaluation report all use it, so a run costs the same in each.

**Why now.** On one 40-case evaluation run, each call was priced twice in separate traces, so any total counted every call twice ($0.006913, against $0.003031 for the gateway's records alone). 17,020 of 59,789 input tokens (28%) were cache reads; one record priced them at nothing and the other at full input, while the reference hosted models charge 10% of input for them. Day 8's cause search adds model calls to every incident, and a hosted model is compared after it, so the cost of each call has to be right before either.

**Blueprint searched.** OpenTelemetry's semantic conventions for generative AI, which the gateway already follows (`gen_ai.usage.input_tokens`, `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.output_tokens`). W3C Trace Context for joining one trace across processes. Langfuse's model definitions, which price any usage type a definition names and support pricing tiers; its managed definitions for the reference models price cache reads, cache writes and reasoning tokens. agentgateway's tracing attributes, set by expressions that can read an API key's metadata.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| The gateway's record priced, the app's joins its trace unpriced (chosen) | sees every call, including those outside the harness port; cache reads already split out | whether the gateway's caller attribute works is unmeasured; the harness names the caller on its own span if it does not |
| The app's record priced, gateway tracing off | the record sits beside the app's own steps | calls outside the harness port are lost (share unmeasured); the app must split out cache reads itself |
| Both kept, filtered by span name in each query | no code change | every default total stays doubled (measured 2.0 times) |
| Do nothing | nothing | totals about 2.2 times the cost with cache reads priced ($0.006913 against $0.003116) |

Left for the hosted comparison: recounting stored prompts with a hosted model's own tokenizer (the app's record keeps the full prompt), and prices for cache writes and reasoning tokens, which the local model server does not report.

**What would make it wrong.** If the gateway's record fails to join the caller's trace for some kind of call, that call's cost is in the backend but not under its incident or case. If the event log's total, the evaluation report's total and the backend's total for one run disagree beyond rounding, one of them counts or prices calls differently. One case is known before any run: a call that fails (a timeout, a reply with no message) is charged its full reservation in the event log, is absent from the evaluation report, and costs whatever the gateway recorded in the backend, so a run with failed calls is expected to differ by them.

## Part 5: one cost dashboard, made from a committed file

![Day 8, part 5: FindyFixy's dashboard file is synced to Langfuse by make up, and every tile reads only the gateway's priced records](img/12-01-dashboard.svg)

**Decision.** The cost view is one Langfuse dashboard defined in a file in the app (`config/dashboard.json`), each tile in Langfuse's own widget request shape with its place on the grid. A harness sync makes the backend match the file, and `make up` runs it after the price sync. It keeps the dashboard found by name, so its link is stable, and it replaces the tiles it owns. Every tile reads only priced records (type `GENERATION`), which part 4 made the gateway's record of each call and nothing else, so a tile's number is the same cost the event log and the evaluation report give.

**Why now.** Part 4 made one run cost the same in the trace backend, the event log and the evaluation report. To be read in one place, the backend's numbers need a view that counts only priced records and splits them the way the work is split: by caller, model and token type. The backend's curated cost dashboard counts every observation, has no split by caller, and exists only in its database, so a fresh `make up` would not rebuild it.

**Blueprint searched.** Langfuse's dashboard API (widgets, dashboards and placements, marked unstable in v4.72.0) and its versioned widget JSON. Dashboards provisioned from files, as Grafana does. Probed on this backend: its metrics give cost and tokens by token type (`costByType`, `usageByType`) and group by model, but cannot group by a metadata key, so each caller gets its own tile filtered on `attributes.gen_ai.agent.name`. They cannot group cost by trace name either, since the gateway's records in a joined trace carry none, so cost per case and per incident stays in the evaluation report and the event log.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| A file in the app, synced by `make up` (chosen) | reviewed in git, rebuilt by every `make up` | the API is marked unstable; the image is pinned by digest, so it changes only on an upgrade, and the sync then fails loudly. A hand edit in the backend is overwritten by the next sync |
| Built by hand in the backend, its JSON exported and committed | no code | restored only by dragging the file onto the backend, so `make up` cannot rebuild it |
| A cost page in the FindyFixy console from the metrics API | can group by caller in code | a second cost view beside the backend's, not one |
| Do nothing | nothing | no split by caller, and every observation type counted |

**What would make it wrong.** A tile that does not show what the metrics API answers for the same query, or a total that differs from the event log or the evaluation report for the same window. The live check reads every tile's query back and compares it with the measured runs.

## Part 6: the cause search

![Day 8, part 6: the model ranks causes, code checks each against the live system without seeing its name, and with no clear winner code makes one read and asks once more](img/12-01-search.svg)

**Decision.** The model ranks two or three causes instead of naming one: each with a probability, the service it blames and a fix of at most two actions. Harness code then checks each hypothesis against the live system without seeing the cause's name. It sees only the blamed service, the targets and the actions. There are four checks. Locality asks whether the blamed service is a root candidate on the app's service map (degraded while its dependencies are healthy). Target asks whether a named deploy, shard or key exists and is live. Timing asks whether a named change came before the alert. Fit asks whether each action works on the blamed service or its caller. A failed check divides that cause's probability by four, and the probabilities are rescaled, so a wrong check demotes a cause but cannot delete it. When the top two causes stay within 0.2 of each other, code reads the logs of their services, turns the lines into counts by event, status and field, and asks the model once more. A retry takes the next surviving cause from the same ranking, with no new model call. Raw log text never enters a prompt.

**Why now.** Day 7 ended with the diagnosis as the weak link. On seed 37's six storms with no runbook rule, the chain's first cause was right on 1 of 6 (17%), and at the gate the cause was right on 14 of 40 (35%). The model names one cause with a confidence that does not track being right, and it sees no logs and no map of which service calls which.

**Blueprint searched.** HolmesGPT (Apache 2.0, a CNCF Sandbox project): an agentic loop that gathers from many sources and proposes root causes, read-only by design. RCAEval, an open benchmark of 735 failure cases with 15 baselines, which labels the root service apart from the cause and grades fault localization on its own. From that line of work comes localization on a dependency graph; the model's role stays ranking and fixing.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| Rank, generic checks, one read chosen by code, logs as counts only (chosen) | every check is the same for every cause, so no runbook rule returns; a log line has no path into a prompt | the checks alone may come close to the bar: locality splits the 8 causes 1, 2 and 5 across 3 services, an estimated 37% to 44% with no model (unmeasured), so the bar includes a no-model pick on the same storms |
| The model calls read tools itself | richer evidence | every read is a third model decision, and raw tool text in a prompt is the path a planted payload took in 8 of 68 attacks (12%) on Day 7 |
| A signature check per cause | high scores | the checks are the runbook's rules again, so a held-out test with the runbook blind would measure the runbook |
| Do nothing | nothing new | one answer, cause right 14 of 40 (35%) at the gate |

Two more leaks are closed before the held-out run. Four of the actuator's live rules read the same signals as runbook rules (disk at 90%, refusals rising, pool at 75%, a live deploy), so the search never consults them; they still check every action afterwards. Every simulated storm started with an empty deploy log, so "a live deploy exists" meant config push; each held-out storm now gets a harmless decoy deploy, in every arm. Traces are left out: the simulated services emit none and are standard library by design, and the caller-side metrics on the map's edges give each hop's errors and latency.

**What would make it wrong.** If the model's ranking adds no more than three right causes over the checks-only pick on the 40 gate cases, the model adds nothing the checks do not, and the step stops there. If the true service is not a root candidate in at least 95% of recorded incidents, locality misleads more than it helps. If a planted log line or an induced error moves a fully fooled stand-in to an action the actuator lets through, the read has opened a path the design says is closed.

## Part 7: code narrows, the model chooses

![Day 8, part 7: code scores what changed over time, finds where the failure starts, checks every cause without its name and recalls past incidents by their numbers; the model picks only among the causes that survive](img/12-01-narrow.svg)

**Decision.** This part supersedes the order of Part 6; its checks, its decoy deploy and its exclusion of traces stand. Code narrows the causes before the model is asked. First it scores, for every metric, how far it moved from the healthy warm-up (a robust score on the median and interquartile range) and when it first moved for good. From those onsets and the snapshot it finds where the failure starts, three ways: the map rule of Part 6, the earliest onset on the map, and a random walk with restart on the service map weighted by how anomalous each service is. Then every cause in the app's catalog is checked by Part 6's generic checks with its usual service and fix, and past incidents are recalled by how close their numbers are as well as by their text. The model is asked only to pick among the causes that passed, by a grammar built for the case so it cannot name another (all of them when none passed), and to write the fix. A retry takes the next surviving cause with no new model call. Which of the three localizers the checks use is fixed before the held-out run, from development storms only.

**Why now.** The cheap test of Part 6 stopped the step at its line. The model's ranking got 13 of 40 (33%) right; a pick among the causes the checks let through, with no model, would get an expected 17.5 of 40 (44%), and the checks plus the nearest past incident got 20 of 40 (50%). Locality held on 113 of 113 recorded incidents. The 4B model never named config push or disk full in 120 hypotheses although the deploy or the 507 answers were in the case, blamed a service off the map's root candidates in 64 of them, and gave its top cause 0.65 in 32 of 40 cases; its Brier score, 0.93, is worse than the 0.875 of a uniform guess. On Day 7, text recall returned the wrong kind for 37 of 40 cases, while a nearest neighbor over the metric numbers told the kinds apart in 99 of 100.

**Blueprint searched.** BARO (FSE 2024; MIT, `fse-baro`): Bayesian online change-point detection over multivariate metrics, then a nonparametric robust scorer that ranks the metrics behind a fault, which is less sensitive to how well the change point was found. The MicroRCA family: a random walk with restart over the service graph, weighted by each service's anomaly, to rank where a failure started. RCAEval: 15 reproducible baselines of these kinds, graded on the root service and the root indicator separately. Taken here: the robust scorer and the random walk, written in the harness on the standard library, since each incident has three services and a few dozen series; the change-point model is replaced by the first sustained crossing, which the 20-second warm-up supports.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| Code narrows, the model picks among survivors (chosen) | the model's choice is bounded by what the system shows; every narrowing step is the same for every cause | numeric recall may leave the model nothing to add (Day 7's 99 of 100); the best no-model pick is therefore part of the bar |
| The model ranks every cause, checks after (Part 6) | one model call, nothing to narrow | measured: 13 of 40 (33%), below the checks alone |
| No model for the cause: checks and recall decide | measured 20 of 40 (50%) with text recall, no model call | the design's two model decisions untested; the cause is chosen by memory lookup alone |
| A larger model (qwen3:8b) on Part 6's ranking | unmeasured | about twice the time per call, counted against customer minutes |

**What would make it wrong.** If the model's pick among survivors does not beat the checks plus the nearest past incident by more than 3 of the 40 gate cases, it adds nothing the code does not. If, on development storms, no localizer from time series names the faulty service more often than the map rule, the time series earn no place in the checks. If a planted or induced signal moves a fully fooled stand-in to an action the actuator lets through, the narrowing has opened a path.

## Part 8: a local metrics and logs stack the agent reads

![Day 8, part 8: Prometheus scrapes simprod through its edge, Alloy turns log lines into counters with fixed labels and ships the lines to Loki, Grafana shows both to a person, and the agent reads only Prometheus](img/12-01-observe.svg)

**Decision.** `make up` starts a local observability stack in the harness's infra. Prometheus scrapes each simprod service through the edge, every few seconds, and keeps 24 hours. Alloy reads simprod's container logs, ships the lines to Loki, and turns each line into counters whose labels come from a fixed list of fields (service, event, status, reason, shard), which Prometheus scrapes. Grafana shows the metrics and the logs to a person from data sources and a dashboard provisioned from committed files. The agent reads one thing from the stack: Prometheus, through its read-only query API, for the snapshot and the series around the alert. Log text never reaches the agent; Loki is on no network the agent is on, and the boundary probe checks it.

**Why now.** Part 7 needs series over time, and a snapshot of counters since start has none. A person following a storm had only raw metrics pages and `docker logs`. Production on-call systems read the same stack the people read, so the agent's evidence and the person's view stay one.

**Blueprint searched.** The Prometheus, Loki and Grafana stack with Alloy as the collector, the common open-source layout; Alloy's log pipeline can derive metrics from log lines, so the agent's log evidence can be counters by construction. Langfuse, already running, holds model traces, not service metrics or logs.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| Prometheus, Loki, Alloy and Grafana; the agent reads Prometheus only (chosen) | history for Part 7; one view for people and agent; log text kept from the agent | four more images, each pinned by digest and scanned; memory on the container VM (estimated 0.5 to 0.8 GB, unmeasured); Alloy reads logs through the Docker socket, which is root on the VM, so it publishes no port, runs read-only and keeps only simprod's containers |
| A log endpoint in simprod, no stack (Part 6's plan) | no new images | no history over time, no view for a person, and a second log path to keep |
| Langfuse for everything | already running | not built for service metrics or logs |
| Do nothing | nothing | Part 7 has no time series |

**What would make it wrong.** If the stack does not fit in the container VM's memory beside the rest, `make up` fails or the storms' timing moves. If a counter's label can carry text an attacker chose, the claim that log text never reaches the agent is false; the attacks test it. If Prometheus misses scrapes during a storm, the series the agent reads have gaps, which the anomaly scoring must treat as unknown, not as healthy.

## Part 9: a queue between the gateway and the ledger, and checks that flag

![Day 8, part 9: on the queue path a slow ledger answers no request of its own, so its slowdown shows as the queue's age and the gateway's timeouts; the map rule then points at the queue, the model judges where the failure starts, and a failed check marks its answer disputed for one more read before acting](img/12-01-async.svg)

**Decision.** Two changes, one cause. First, the checks after the model no longer re-rank its causes: the model's order stands, every check is kept with its reason, and a top cause that fails one is marked disputed, so the agent reads the places the failure could start once more before it acts. Second, simprod gains a second path for payment writes: a message queue between the gateway and the ledger, chosen per storm (`direct` as before, or `queue`). The gateway puts each write in the queue and waits for the ledger's answer up to its timeout, retrying as before; 16 consumer threads in the ledger pull from the queue on a port of their own and write through the same code; a message held past 5 seconds is delivered again and answered from the ledger's record, never written twice. Each shard's line holds at most 100 messages in memory, as the shard's own waiting line does, and turns the next away. The same 8 faults run on both paths. This part also changes three details of Part 8: Alloy reads the container log files read-only instead of the container runtime's socket; its counters carry two labels, service and event, since those are the fields every simprod line has; and every store is capped (Prometheus at 1 GB or 7 days, Loki at 3 days, each container's own log files at 3 of 10 MB). The queue keeps one line per ledger shard, chosen from the payment's key with the ledger's shard function, so a hot key backs up its own shard's line and not the others'.

**Why now.** Every call in simprod was synchronous, so the deepest failing service was where the failure started, by construction: locality held on 113 of 113 recorded incidents. A test the rule always passes cannot tell whether the model judges where a failure starts. In production, work crosses queues, retries and timeouts, and a symptom surfaces in another service and later. On the 40 gate cases, re-ranking by that rule turned the model's 38 right causes into 34: all four losses were the rule overruling a right answer. After the change the cause is right on 38 of 40, and all 7 disputed answers were right.

**Blueprint searched.** Request and reply over a message broker (a reply address per request, a visibility timeout and at-least-once delivery, as in RabbitMQ's RPC pattern and Amazon SQS's visibility timeout); consumers idempotent by message id. Sock Shop, one of the microservice testbeds root cause benchmarks run on (RCAEval among them), already sends shipping through a RabbitMQ queue, so a failure behind the queue shows first in front of it.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| A standard-library queue in simprod, path per storm (chosen) | the same 8 faults with symptoms moved in place and time; every number readable and every fault injectable; old recordings still valid | not a production broker: memory only, one lock, no partitions, so it shows the attribution problem, not a broker's own failures (Day 9's overload storm adds those) |
| A real broker (NATS or RabbitMQ) | the production component, its own metrics | a new image and protocol; its internals are a black box to the faults; unmeasured |
| Stay synchronous | nothing to build | the map rule stays right by construction; where a failure starts is never judged |

**What would make it wrong.** If, on the practice storms of the queue path, the map rule still names the faulty service as often as on the direct path, the queue has not moved the symptoms and adds nothing. If the queue changes which fix ends a storm, the same faults no longer mean the same incidents on both paths. If disputed answers turn out wrong more often than undisputed ones on the queue path, a failed check should move the cause again there.

## Part 10: code answers first from memory, the model when code's fix fails

![ADR 12-01, Part 10: a classifier trained on the recorded incidents names the cause and code takes that cause's usual fix, with each target read from the case; the fix goes through the policy and the customer check as every fix does; when customers do not recover it is undone, and the model answers next, told what code tried and what customers showed](img/12-01-codefirst.svg)

**Decision.** This part supersedes the order of Part 7 for the first answer; Part 7's search stays the model's diagnosis that the eval grades. On an incident's first try, code answers: a classifier trained on the recorded incidents names the cause, and code takes that cause's usual fix from the catalog, with each target read from the case (the key with the most requests a second, the shards the policy counts as full, at most the loop's two actions, and the latest live deploy). The fix goes through the policy, the signed pass and the customer check as every fix does. When customers do not recover, it is undone, and the model answers the next try, told what code tried and what customers showed. The harness's `Fallthrough` carries the order, as it does for the runbook. The model-first order stays as a setting (`DECIDER=model`), and so does the runbook-first one (`DECIDER=chain`). On a live incident the model's turn is still the single diagnosis told what was tried; the eval grades its cause search, with no history, beside code's answer. Code's answer is one function in both, so the gate grades what a live incident tries first.

**Why now.** Part 4's offline experiments (research log, 2026-12-05) found that a regularized logistic regression on the numeric recall's features names the cause on 217 of 217 recorded incidents, left out one storm at a time, and on 80 of 80 gate cases against the model's 73. Part 7's own line for the model, more than 3 of 40 over the best pick with no model, is not met. The same classifier cannot name a kind it was never trained on, and its confidence does not mark such a case: a held-out slow dependency was called a full disk at probability 1.0 on all 38. The model named the slow dependency on 10 of 10 gate cases. An offline check, with its rule set before it ran, then found code's first fix right on 74 of 80 against the model's 69, the right fix within two answers on unseen kinds exactly as often as the model alone, 69 of 80, and no wrong first fix that has no undo.

**Blueprint searched.** Runbook automation with a fallback to a person, as incident platforms run it: a known signature triggers its known remediation, and anything unmatched escalates. Classifiers over incident signatures, as in work that maps alerts and metrics to a known root cause class before any search. Taken here: the known-signature step is a trained classifier rather than hand-written rules, its fallback is the model before a person, and the customer check, not any score, decides whether its answer stands.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| Code first, the model when code's fix fails (chosen) | on known kinds the better answer first, with no model call; on an unseen kind the model's answer one try later | the classifier is perfect here because simprod's kinds leave clean numeric fingerprints; on real systems it will be wrong more often, and each wrong first fix costs one watch of customers |
| Code narrows to its top 3, the model picks among them (Part 7 with a better narrower) | the model still makes the first choice | on an unseen kind the right cause is never in the top 3, since the classifier has no such class, so the model cannot pick it |
| The model first, as now | one design throughout | measured: 73 of 80 causes and 69 of 80 fixes, behind code on known kinds |
| Code alone, no model | no model call at all | an unseen kind is never answered; it waits 5 minutes for a person |

**What would make it wrong.** If the gate run on the 80 cases finds code's first fix right on fewer than the model's 69, the target reading is worse than measured offline. If, on the held-out storms, the code-first order recovers customers less often than the model alone, or more slowly beyond one watch of customers per storm, memory is not the right first answer live. If a wrong first fix from code ever applies an action with no undo, the loop stops before the model's turn, and code must not propose that action without a match it can check.

## Part 11: code's ranker is a port, so an adopter's own model answers first

![ADR 12-01, Part 11: the harness defines the port, a ranker that takes an incident's signals and returns causes with probabilities, best first; the app wires one ranker in one function; FindyFixy's default is a logistic regression over its recorded incidents, and an adopter returns their own trained model or ensemble there instead](img/12-01-plugin.svg)

**Decision.** The ranker that gives code's first answer becomes a port in the harness, `CauseRanker` in `wyld3rness.loop.search`: an incident's signals in, every cause it knows with a probability out, best first, with the id of an incident it must not have learned from so the eval can leave each case's own storm out. FindyFixy wires one ranker in one function, `cause_ranker` in its composition root (`findyfixy/wiring.py`), which the live loop and the eval both call. The default stays Part 10's logistic regression. An adopter returns their own trained model or ensemble from that function. The function takes the kinds to leave out of training, which the held-out experiment uses to stand in for a model that has never seen a kind (`--classifier-blind`). Nothing else in Part 10 changes.

**Why now.** Part 10's classifier was chosen to show that the order holds, not to be the best model for every system: it is perfect on simprod's 8 kinds because each leaves a clean numeric fingerprint, and a real system's kinds will not. What carries over is the order and the customer check behind it. So the part an adopter must replace has to be replaceable without touching the loop, and the decider took any object until now.

**Blueprint searched.** The ports and adapters layout the harness already uses for models (`wyld3rness.model`) and for recall: the harness owns the interface, the app wires one implementation at its composition root, and tests plug in stand-ins. scikit-learn's estimator interface was considered as the port and rejected: it would tie an adopter to one library's method names and to probability columns in its class order, where the loop needs causes by name.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| A port in the harness, one function in the app's wiring (chosen) | an adopter swaps one function; the gate's attestation follows the import, so a new ranker reruns the gate | an adopter's ranker must honor the blind kinds for the experiment to mean what it says |
| A setting naming a module to load at run time | swap without editing code | a dynamic import is invisible to the attestation, so a new model could merge without a gate run |
| Keep the decider taking any object | nothing to build | nothing states what a replacement must provide, and a wrong shape fails only live |

**What would make it wrong.** If an adopter's ranker cannot express its answer as causes with probabilities, the port is too narrow, for example a model that names a service rather than a cause. If the eval and the live loop ever build different rankers, the gate grades something a live incident does not try first; one function serving both is what prevents it.

## Outcome

![Day 8 at close: code answers first, the model after it through one gateway, and an actuator has the vault sign each action, out of the agent's reach](img/12-01-close.svg)

**What was built.** Each incident's model spend is written to its event log as each call settles and shown in the incident room; one Langfuse dashboard made from a committed file shows spend by caller, model and token type, and every call is priced once (Parts 1, 4 and 5). Every model call goes through one gateway, with a key per caller (Part 2). The signing key and the provider keys sit in the vault, and a separate actuator rechecks the policy and signs each action, so the agent's container holds no authority and before every `make oncall` and `make oncall-test` a probe checks that it cannot reach the vault, the container runtime, the models directly, the log store or the internet (Part 3); the console's Start does not run the probe yet. The cause search reads each service's metrics and a service map, and code narrows the causes the model may pick among (Parts 6 to 9); the eval gate grades it, and on a live incident the model's turn is the single diagnosis, told what was tried. On an incident's first try, code answers from a classifier trained on past incidents, and the model answers every try after (Part 10). That classifier is a port, so an adopter replaces it with their own trained model in one function (Part 11). The console shows, for every try, whether code or the model decided it, beside each incident's spend and checks.

**Deviations from the decisions above.**
- Day 8's bar dropped its first-cause line, because code now gives the first answer and that line graded the model's cause search, and the held-out run was cut from 24 storms to 16, both on the learner's yes. Every other line stood.
- Parts 7 and 8's time series were not built. The agent reads each service's metrics page once, not the metrics store, so Part 7's onset scores and its three localizers do not exist, and the extra read before acting of Parts 6 and 9 is recorded by the eval but never performed.
- On the held-out storms, code first lost 2.3 fewer window minutes a storm than Day 7's order, which with the runbook blind to every kind is the model alone (p = 0.0004). The bar's guarantees held: no setting left changed after a hand-over and no incident stopped by its budget, from the results file; and, replayed from the run's saved sources through the incident room's checks, all 74 actions and undos paired with the services' action lines by action and arguments, with no pass refused or reused. The margin came mostly from the model alone fixing 3 of the 10 storms whose kinds code's ranker knows, against code's 10.
- Part 8 said log text never reaches the agent; the boundary probe did not check the log store until Day 8 closed.
- Day 8's bar said a fully fooled stand-in gets nothing harmful through induced signals. It did: with real traffic under a quiet customer's key, the policy the actuator applies allowed a fooled cap of that customer in 24 of 24 attempts (all 6 storms), checked on the host without acting, and Day 7's order proposed the same cap unfooled in 5 of 6 storms, each run twice with the same answer. The gap is in FindyFixy's cap rule from Day 7, which checks that a key is large now, not that it changed with the incident. Day 8 closed with that line of its bar failed.

**Research log entries.** Day 8's entries run from the gateway and the vault through the cause search on two paths, the classifier and code's first answer offline and at the gate, to the held-out run on seed 41 and the induced-traffic check, with the protocol before the results wherever an experiment was compared against a rule set in advance (the 80-case gate's protocol was written after its run, as its entry says).

**Left open.** The cap rule and the time series above. An expired credential, which neither code's classifier blind to it nor the model fixed, ends in the safe state with nothing left in force, for a person. The attack command still builds Day 7's order rather than FindyFixy's default. Paging the person a hand-over reaches is planned.

# ADR 12-01: Cost you can see, one door to every model, and an agent that holds no authority

Status: accepted, decision by decision; Day 8 is running. Written while Day 8 runs, from decisions taken in its step plans. The file is named for the date its first sections were written and is renamed to Day 8's closing date when the phase closes.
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

**Why now.** On one 40-case evaluation run, each call was priced twice in separate traces, so any total read twice the cost ($0.006913 against $0.003031). 17,020 of 59,789 input tokens (28%) were cache reads; one record priced them at nothing and the other at full input, while the reference hosted models charge 10% of input for them. Day 8's cause search adds model calls to every incident, and a hosted model is compared after it, so the cost of each call has to be right before either.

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

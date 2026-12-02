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

# ADR 0008: The trust boundary, on the incident flow

Status: direction accepted; steps 1 and 2 accepted. Written as Day 7 runs; each step's section is added before its code.
Phase: Day 7. Code at close: not yet.

## Direction

Day 7 builds the trust boundary on what Days 1 to 6 left running: FindyFixy's triage path (a small model first, recall from memory, a validated contract), the eval gate with attestation, and a trace for every run. The design's ground is the incident flow of 12-Factor Agents, shown in the root README: an incident runs as ordinary code with two model steps, finding the cause and choosing the fix, and code the harness owns does everything else.

Two problems come first. The harness is still a library inside the agent's workspace, and FindyFixy's labels cannot be trusted: the synthetic corpus drew severity at random for 12 of its 20 kinds, and 6 of the 7 golden misses fell in those kinds, whatever the model size. So the steps are, in order: incidents recorded from simprod with labels computed by code (step 1); a new memory and golden set from them, judged on cause and fix (step 2); the harness as its own package with an event log (step 3); context gathered by code and a typed action out (step 4); the trust boundary around it (step 5).

## Step 1: incidents recorded from simprod

![Day 7, step 1: a seeded fault becomes one recorded incident](img/0008-step1-incidents.svg)

**Decision.** Five fault kinds join simprod's three, each on the existing services with one correct fix and its undo: a bad config push (a recorded deploy sets the gateway's ledger timeout too low; fix: roll it back), a slow dependency (notifications answer slowly and the gateway waits; fix: stop waiting on them), an expired credential (the gateway's ledger key expires; fix: issue a new one), connection pool exhaustion (leaked connections leave the gateway's ledger pool nearly empty; fix: raise the pool size) and a full disk on one shard (one ledger shard refuses writes; fix: raise its quota). An alert in the harness starts the incident from customer failures, a severity rule in the harness sets the level from the share of customer requests that failed in the incident (SEV1 over half, SEV2 over a tenth, SEV3 below), and a recorder writes one incident per seeded run: the alert, the signals, recent deploys, the true cause, the fix, the impact and the severity.

**Blueprint searched.** Fault kinds follow the catalogues of the open-source chaos tools (LitmusChaos and Chaos Mesh: latency, HTTP faults, resource exhaustion, disk fill). Severity ladders in published incident practice are keyed on the share of users affected, with no universal thresholds, so the thresholds here are written down before any run. The alert follows the error-budget burn-rate pattern: it fires on the rate of customer failures, not on a service's own health.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| Five new kinds on the existing services (chosen) | 8 kinds whose signals differ, so cause can be learned from data | the kinds may look alike in the signals; a pilot of every kind runs before the overnight run to check |
| Vary only the three existing kinds | quicker | 3 patterns to learn; cause and fix are near-trivial |
| Severity set by the model, as before | no new code | it is the defect being fixed |
| Do nothing | no cost | step 2 has no data with measured labels |

**What would make it wrong.** If two kinds leave the same signals, the agent cannot tell their causes apart and the golden set would grade a guess. The pilot reports, per kind, the signals at the alert; kinds that match are merged or redesigned before the overnight run.

## Step 2: FindyFixy judged on cause and fix

![Day 7, step 2: each recorded incident is a case; the agent and two baselines name its cause and fix](img/0008-step2-cause-and-fix.svg)

**Decision.** The recorded incidents become FindyFixy's memory and its golden set, and the synthetic corpus and its golden set are frozen as history. A case is what a responder has when the fix goes in: the alert, every service's metrics and the deploy log, rendered as text by one renderer that step 4 reuses for live signals. The answer contract changes from severity, component and next action to the two decisions of the incident flow: `cause`, one of the eight fault kinds, and `fix`, the typed actions with their targets (which key to cap, which deploy to roll back, which shards to raise). Severity leaves the answer: the harness computes it. The golden set is 40 cases, 5 per cause, drawn by seed, with the partial slow dependencies among them; each case's own incident is held out of memory while it is graded. Both labels are graded by exact match, with no model judge. Two baselines run on the same cases before the agent: a nearest-neighbour lookup that copies the closest past incident's cause and fix, and a runbook of rules on the signals.

**The bar, set before any run.** Cause right on at least 36 of 40 cases and the fix exactly right on at least 32 of 40. The baselines are reported beside it, never folded into it.

**Blueprint searched.** Open-source benchmarks for root-cause analysis on microservices grade the fault type and the faulty component by exact match (top-1 accuracy) and judge mitigation by whether the system recovered, not by text similarity. The harness's eval already scores any named label by exact match, but it always ran its four judge metrics; it gains one switch, the judge metrics an app's cases use, and none means graded on the labels alone, with the gate's bar on the label matches.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| Exact match on cause and on the fix with its targets (chosen) | a deterministic grade on the two decisions; no judge noise, no judge minutes | a closed set cannot grade a cause outside the eight kinds; a later step widens it |
| Keep the model judge on free-text root cause and remediation | answers in prose | the judge is close to repeatable, not guaranteed (3 cases fail one metric on every run, card `judge-question-count`) |
| Cause only | half the work | the fix targets, the part a lookup cannot copy, go untested |
| Do nothing | no cost | the gate keeps grading severities that were drawn at random |

**What would make it wrong.** The nearest-neighbour baseline may already be near perfect on cause: on the 100 incidents it named the right kind for 99, leaving each out in turn. Then the agent's worth is in the fix targets, which differ in every incident, or nowhere, and the result says that memory does the work and the model adds cost. That result is kept.

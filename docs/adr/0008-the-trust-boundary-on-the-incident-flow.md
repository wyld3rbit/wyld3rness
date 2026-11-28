# ADR 0008: The trust boundary, on the incident flow

Status: direction accepted; step 1 accepted. Written as Day 7 runs; each step's section is added before its code.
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

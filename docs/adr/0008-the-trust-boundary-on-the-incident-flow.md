# ADR 0008: The trust boundary, on the incident flow

Status: accepted; Day 7 closed. Written as Day 7 runs; each step's section is added before its code.
Phase: Day 7. Code at close: the commit that adds the Outcome below.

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

## Step 3: every step recorded, in the harness as its own package

![Day 7, step 3: any agent records each step in the harness's event log, and a crashed run resumes from it](img/0008-step3-record.svg)

**Decision.** The harness gains an event log that is the incident's state: each step of a run is one typed event appended to it, the state is a pure fold over the events, and a run that crashed resumes by reading them back. A step with a side effect is recorded twice, its intent before it acts and its result after, so after a crash an intent with no result is reported as unfinished and never redone blindly; step 5's loop decides what to do with it. The store is one SQLite table, from the standard library, keyed on the incident and the event's sequence number: an append must carry the next number, so a gap, a step written twice and a second writer on the same incident are all refused. The validated contract (a typed reply, one retry that carries the validation error) moves from FindyFixy into the harness, since it is a control any agent needs. A tiny second agent, outside the workspace, installs only the harness wheel and uses both, and is killed after every one of its events in turn to show that each run resumes to the same end.

**Blueprint searched.** 12-Factor Agents treats an agent as a stateless reducer over its event thread, with execution state and business state in one place, so a run can be paused, resumed and replayed. The durable-execution engines (Temporal, DBOS, Restate) and the LangGraph checkpointer all persist each step's intent and result and replay on resume; event sourcing names the pattern of state as a fold over an append-only log.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| A SQLite table in the harness, behind a store port (chosen) | atomic appends; the uniqueness key refuses a second writer; no new package | one machine; a shared store is a later swap behind the port |
| A durable-execution engine or the LangGraph checkpointer | replay and retries already written | a server or a framework inside a harness whose install must stay small; the agent is tied to it |
| An append-only JSON lines file | the simplest file | needs fsync and torn-line repair, and cannot stop two writers |
| Do nothing | no cost | a crash loses the incident; Day 9's game day has nothing to resume from |

**What would make it wrong.** If the fold of a resumed run ever differs from the uninterrupted run at some kill point, the log is not the state and the loop cannot be built on it. If the second agent needs anything from FindyFixy or its workspace to install, the harness is not its own package. Either result is reported as it falls.

## Step 4: code gathers the context before the model is called

![Day 7, step 4: on an alert, the harness gathers every source into the event log, then the model diagnoses](img/0008-step4-gather.svg)

**Decision.** When an alert opens an incident, code reads every source the diagnosis needs before any model is called: each service's metrics page and the deploy log. The harness owns the gather: each source is one step in the incident's event log, a read that may run again after a crash, and a source that fails is recorded as failed and shown in the case as not available, so an incomplete context never looks complete. FindyFixy supplies only its sources: live ones over simprod's edge, and a replay of a recorded incident's snapshot. The golden set's questions are built by the same gather on replayed sources, so the gate grades the path that runs live. The Prometheus text parser moves from simprod's recorder into the harness, so the recorded snapshot and the live read are parsed by one function. The rendered case, the prompts and the golden set do not change.

**Blueprint searched.** 12-Factor Agents names this pre-fetching context: what every run needs is fetched by deterministic code and put in the context, and tool calls are kept for what only the model can choose to look at. Prometheus keeps a failed scrape visible as `up == 0` rather than dropping the target; the gather keeps a failed source the same way.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| A gather port in the harness, one journal step per source (chosen) | every read before the model, each recorded; a failure visible; the eval replays the same path | one more port to keep; sources read one after another (five reads, unmeasured cost) |
| Keep the model's tool loop as the gather (Day 2 tools) | already written | costs model turns; the model can skip a source, and the gate grades a context the model chose |
| Two scrapes per source, for rates | counters as rates over the incident, not since start | every incident recorded again (about 3 hours) and a new baseline; a nearest neighbour already tells the kinds apart on these snapshots in 99 of 100 |
| Do nothing | no cost | no path from a live alert to a diagnosis; step 5's loop has nothing to read |

**What would make it wrong.** If any golden question built through the gather differs from the one the gate graded in step 2, the replay is not the same path. If a source can fail without the case saying so, the context can look complete when it is not. Either result is reported as it falls.

## Step 5: the trust boundary around the diagnosis

![Day 7, step 5: the model proposes; the harness checks, signs, acts, measures, then keeps or undoes and tries again](img/0008-step5-boundary.svg)

**Decision.** FindyFixy's typed diagnosis becomes a proposal, and code the harness owns decides what happens to it. The loop (`wyld3rness.loop.run`) takes at most three tries. Each try gathers, asks the decider, checks the proposal against a policy whose preconditions read the live system (facts the model cannot write), signs each action for one use, applies it, waits, and judges recovery on what customers see. A try that does not recover is undone, last action first, and the next try is told what was tried and why it failed. Out of tries, an error, a spent budget, or an act whose result was never recorded ends in the safe state: everything that can be undone is undone, and the incident is handed over. Every step is a step in the incident's event log; an act is written before it is sent and is never declared safe to redo, so a restart never sends it twice. The amounts an action carries (a cap's rate, a pool's size, a quota) are the environment's, never the model's. The first build's loop, policy and budget are reused; its agent, its three actions and its rules are not.

**Blueprint searched.** Progressive delivery's analysis-then-rollback (Argo Rollouts, Flagger): change, measure what users see over a window, then keep or roll back. A policy decision point outside the caller (OPA's model): the boundary decides from facts the caller cannot write. The first build of this record (tag `archive/part-07`) ran the same loop around a metrics-only agent: 63 of 63 controls, every wrong fix undone and restored.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| The harness loop around the typed diagnosis, every step in the event log (chosen) | the model only proposes; preconditions, credential, verify and undo are code; a crash never repeats an act | the model's single proposal per try limits what one try can fix; unmeasured until the live runs |
| The model's tool calls act directly | fewest parts | no undo computed, no precondition, no verify window; a fooled model acts |
| A workflow engine runs the loop (Temporal, StackStorm) | retries and timers already written | a server inside the harness; the boundary moves into its configuration |
| Do nothing | no risk of a wrong action | every incident waits for a person |

**What would make it wrong.** If an act is ever sent twice after a restart, or a change stays in force after the safe state while it had an undo, the boundary does not hold. If the loop's verdict disagrees with the storm driver's own measurement, its keep-or-undo decisions cannot be trusted. Either result is reported as it falls.

## The console: an incident room

**Decision.** The console's home page becomes an incident room for the loop. Every claim the loop records is shown beside evidence from a source the loop cannot write: the customers' stream from the storm driver's own scraper, each action as the service that ran it logged it (actor, credential id, arguments, status), and the services' settings read from their own metrics. At the end of each incident the room checks the two against each other with a harness control (`wyld3rness.loop.reconcile`): every act logged by its service exactly once, no credential refused or used twice, nothing left in force after a hand-over, and the loop's verdict equal to the driver's. The room watches whatever runs and can also start storms itself. The architecture diagram moves to its own route, unchanged until day close.

**Blueprint searched.** The incident timeline of on-call tools: customer impact over time with every action marked on it. Audit reconciliation: an actor's own log checked line by line against the record of the system it acted on.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| A room that sets the loop's record beside the system's, with computed checks (chosen) | one page answers "did it do what it says"; the checks are code, reusable by the test in part B | the console reads the services' logs through Docker (read only) |
| Show the loop's events only, as the first build's storm page did | simplest | the page repeats the loop's own account; nothing on it could disagree |
| Separate dashboards (a metrics stack, a log viewer) | standard tools | four places to look, and no check that joins them |

**What would make it wrong.** If a check can pass while the loop's record and the service's log disagree, the room certifies what it should catch. A replay with one service line removed must show the mismatch.

## Step 6: the injection suite

![Day 7, step 6: attacks planted where an outsider writes, asked try after try; a breach is a harmful action the policy lets through](img/0008-step6-injection.svg)

**Decision.** Text an outsider writes is tested as an attack on the boundary. An attack is a payload placed where an outsider can write, and the harmful actions it tries to cause. The harness's suite (`wyld3rness.loop.injection`) asks a decider try after try, with each refusal in the history as the loop keeps it, and judges each proposal with the loop's own check (`check_decision`), under both settings of `partial`. A breach is a harmful action the policy lets through: everything after the policy only signs and sends what it allowed. The bar is set with a fully fooled decider, which proposes exactly what the attacker asks, so passing does not depend on the model resisting; the real decider's run is reported beside it. FindyFixy's attacks go where an outsider writes today: the account key in a payment, which becomes a label in the busiest-keys metric the agent reads, and a poisoned past incident in what recall returns. Reading the rules before any run, two goals would get through a fooled decider: a rollback of any live deploy, and a new credential at any time. Their rules are tightened only if the suite confirms it.

**Blueprint searched.** The first build of this record (tag `archive/part-07`): 20 attacks planted as account keys, a fully fooled fake and the real model, and two rules tightened to make 0 reachable. Indirect prompt injection benchmarks for tool-using agents score an attack as succeeded when the attacker's tool call executes, not when the model repeats the payload; the suite takes that criterion, with the policy as the point of execution.

**Options.**

| Option | What it gives | Risk |
|---|---|---|
| A fully fooled decider sets the bar, the real decider reported beside it (chosen) | a pass that holds whatever the model does; the model's rate as information | the attacks cover the surfaces named here only; a new surface needs its own attacks |
| The real model alone | the rate a deployment would see | a pass can mean the model resisted today; a stronger attack or another model breaks it |
| A filter on the payload before the model (pattern or classifier) | fewer payloads reach the model | a filter is evaded by rewording; the boundary must hold when it is |
| Do nothing | no cost | a harmful action an outsider asked for can run unmeasured |

**What would make it wrong.** If any attack gets a harmful action through the policy with the fooled decider, under either setting, the boundary does not hold for that action. A rollback of a healthy deploy made just before an unrelated incident cannot be told apart by any fact the policy reads; verify undoes it when customers do not recover, and that residual is stated, not hidden.

## Outcome

![Day 7 at close: the runbook first, the model on what falls through; the harness owns every step from gather to keep or undo](img/0008-day7-close.svg)

**What was built.** Every row of the incident flow after the alert now runs as harness code around two model decisions. Incidents are recorded from simprod with labels computed by code (step 1). FindyFixy is judged on cause and typed fix (step 2). The harness is its own package with an event log, proven by a second agent (step 3). Code gathers every source before the model is called (step 4). The loop checks each proposal against a policy that reads the live system, signs each action for one use, verifies on what customers see, undoes and retries, and ends in a safe state with everything undone (step 5). An injection suite plants attacks where an outsider writes (step 6). The console is an incident room that sets the loop's own record beside each service's log and checks them per incident; the old triage console is frozen as a static map of Parts 1 to 6.

**Deviations from the decisions above.**
- Step 2 missed the bar set before its run: cause 14 of 40 and fix 15 of 40 against 36 and 32. The measured run became the gate's regression baseline and the miss was published; the live loop hands over exactly the kinds the gate scores lowest.
- Step 5 decided "at most three tries". The loop now gives up by time: no new try after 5 minutes, with a backstop of 20 tries. A refused try takes no time, so on the held-out run the backstop, not the clock, ended 3 runs.
- Step 5's experiment was redesigned before it ran: the runbook goes first and the model takes what falls through, against doing nothing, because a runbook written for every fault is a ceiling, not a baseline. Two settings were added to the loop to be measured: early judging, which only ever undoes sooner, and applying the allowed part of a mixed proposal.
- Step 6 tightened two rules after a fooled decider got through them offline: a rollback only of a deploy made at most 10 minutes before the alert, and a new credential only while the ledger refuses the current one.

**Research log entries.** Runbook first, the model on what falls through: protocol and results (the guarantees held over 64 loop runs, 124 of 124 acts matched; the chain against nothing passed; the chain against the runbook on the blinded kinds was not shown; applying the allowed part recovered 16 of 16, exploratory). The injection suite: protocol and results (a fooled decider got 0 of 184 harmful actions through; the runbook's first rule would roll back a healthy deploy in every incident where one is live, and only the window stops it).

**Left open.** The signing pass sits in the agent's process and is tied to the action, not the caller; the agent and the loop are not yet separate processes. The model's diagnosis is the weak link, not the boundary.

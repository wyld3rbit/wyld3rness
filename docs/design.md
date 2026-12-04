# Design and strategy

This document is the target design of wyld3rness and the strategy that moves the code toward it. It runs from the idea and the shape, through the policies and the invariants that enforce them, to the evidence so far, what comes next and the limits. The decision records in `docs/adr/` record what each phase decided and built.

## The idea

An LLM agent is a non-deterministic component inside a system that must behave deterministically where it matters. The same alert can produce a different answer on a different day, a retrieved document can carry instructions, and a confident answer can be wrong. The question the harness answers is how much an agent may do on its own, and on what evidence.

The answer this design gives: the agent never decides its own authority. Every request crosses a fixed set of checkpoints, each checkpoint enforces one invariant in code, and the authority each kind of action runs with is set by measured evidence, also in code.

The shape follows 12-Factor Agents: an incident runs as ordinary code with two model steps, finding the cause and choosing the fix, and code the harness owns does everything else, from gathering context before the model is called to undoing a change that did not help. The incident flow table in the root README marks which of those steps are built.

## The harness

The **data plane** is the app. FindyFixy, the example app, takes an incident alert, recalls similar past incidents, calls models and tools, and proposes a triage record with a next action. The data plane is where the model's judgement is used.

The **control plane** is the harness. It sits on every path in and out of the data plane: requests, model calls, tool calls, proposed actions, releases. It never relies on the model behaving. Each of its checkpoints is deterministic code that holds the same way for every request.

![The two planes, live: the agent as the data plane, the harness as the control plane around it with its trust boundary of policy, signing, and verify, and one incident moving through what is built and out to a person after 5 minutes, with paging planned. Solid is built, dashed is planned.](img/target-design.svg)

### One incident, end to end

An alert opens an incident, and from then on every step is written to the incident's event log before and after it runs, so a crash never repeats an action. Code gathers what every incident needs before any model is called: each service's metrics and the deploy log, with a source that could not be read named in the case rather than left out. Recall adds similar past incidents, marked as untrusted data.

A runbook's rule answers first when one matches the gathered signals. When none matches, or its fix does not recover, the model answers, told what was tried. It returns a typed diagnosis: one cause from a closed set and a fix made of typed actions. Every model call is charged to the incident's budget before it is made, at its worst-case cost. What each call really cost is written to the incident's event log as it settles, so the log alone shows the incident's spend against its limit. Schema validation rejects a malformed reply, and the router escalates to the larger model on a computed signal, not the model's own confidence. Policy then checks every proposed action against facts the model cannot write, read from the live system at that moment: the deploy to roll back is live in the deploy log, the key to cap is sending the load, the shard to raise is full. The amounts an action carries are the environment's, never the model's.

Each action goes to an actuator, a separate service: it checks the action against the rules again, reading the live system, has the vault sign it for one use with the agent named in the pass, carries it out, and keeps its undo. The service that runs it checks the pass and the name. The agent holds only a token that lets it ask, never a signing pass, and can undo only what the actuator kept for its own incident. It runs in its own container, with its gateway key, its token and its event log and nothing else, and a probe run inside it before every experiment fails if it can see more. The harness then waits and judges recovery on what customers see, and keeps the change only if it recovers and holds. Otherwise it undoes the change and tells the model what was tried and why it failed. After 5 minutes with no recovery, the harness puts back every change that can be put back and hands the incident to a person.

Every model call goes through one gateway, which reads the provider keys from OpenBao (`make llm-key` stores one) and gives each caller its own key, naming the models it may call and capping its tokens. Planned around that path: an identity broker for the caller, an approval step whose strength depends on the kind of action, and the autonomy level of each kind set from evidence.

### How an app plugs in

The harness never imports the app. Each control is a port the app implements or calls:

- `SystemUnderTest` (built): describe, answer, summarise. The eval gate runs the app through it.
- The event adapter (built): the app reports its steps, and the harness turns them into spans.
- The event log (built): the app runs each step of an incident through a journal, and a restart resumes from it.
- The sources (built): the app names what to read before the model; the harness reads each one and records it.
- The environment, the policy rules and the decider (built): the app declares how its actions are sent and undone, what must hold before each, and who proposes them; the harness runs the loop.
- The model port (built): the app asks the gateway for a completion with its own key (`wyld3rness.model`) and never holds a provider key or a model client.
- The approval port (planned): the harness pauses a run and resumes it on an approval record.

Dependencies point inward: the harness defines the ports, the app depends on them, and one composition root in the app wires the real implementations.

### Two harnesses

This design is the runtime harness: what ships around the app. The build harness is how the coding agent is constrained while it writes the code: written rules for the agent, the pre-commit hooks, the privacy scan, plan-before-code, and a fresh-agent review before each substantial commit. Both are named in every write-up, because the word harness means the second one to many readers.

## Guiding policies

Each policy names its trade-off and the decision records it comes from.

1. **Never act on what the model says about itself.** Validate every output against a contract, and compute escalation and action decisions from facts the model cannot write. Trade-off: a second signal costs compute and design time, and early answers route more slowly. From ADRs 10-17, 10-20 and 11-10.
2. **Set the bar before the run, and record a rejection as a result.** A change is adopted on a labelled measurement, with its bar written down first; one run is an anecdote, and the spread is reported. Trade-off: every decision waits for a labelled set and a measured run. From ADRs 10-25 to 11-10.
3. **Turn every rule into a check that fails.** A rule that matters gets a test, a hook or a CI job that breaks when it is broken, and that check is proven to fail once. Trade-off: each check is code to maintain, and a process check still trusts whoever runs it. From ADRs 11-09 and 11-10.
4. **The harness never depends on the app.** Each control is a port the app implements or calls, so a second app needs an adapter and no change to the harness. Trade-off: every control needs an interface and an adapter, which is more code than wiring it into one app. From ADRs 11-09 and 11-10.
5. **Open source, local and pinned, with an established blueprint first.** Every dependency carries an OSI license, a pinned version or digest and an audit; custom code covers only what the blueprint lacks. Trade-off: smaller local models, no GPU in CI, and slower adoption of new releases. From ADRs 10-21, 10-26, 11-09 and 11-10.
6. **Unknown is not zero.** A failed judge call is excluded and counted, a missing token count is left out, and a negative control can never become a baseline. Trade-off: reports carry gaps and counts that a single number would hide. From ADRs 10-26 and 11-10.

Each policy is held to three tests. It is applicable, because it has already decided a real trade-off in the decision records. It is enforced, by the checks under Invariants. And its effect compounds, because the same rule carries into every later control.

### How a policy is challenged

A policy can be challenged, and the challenge has one path. An exception needs the project owner's approval and an entry in the decision log that names the policy, the reason and what was rejected. The release cooldown of policy 5 has been overridden this way. Postgres 17.11 was taken for the tracing stack 3 days into its cooldown, as a named exception recorded on 2026-11-09. An exception that recurs is a signal to change the policy, not to keep granting it.

## Invariants

These are the invariants the harness holds for every request. A control counts as built only when a check fails if someone goes around it.

| Invariant | Policy | Check that enforces it | Status |
|---|---|---|---|
| No change that can alter an answer ships without a passing, attested eval | 2, 3 | CI rehashes every answer-affecting file and fails a change no passing run covered | built |
| Every request, model call, tool call and decision is a trace, with its eval scores attached | 3, 6 | Tests read the spans a run emits; a run with the backend down keeps its speed | built |
| The harness never imports the app | 4 | A test fails if the harness imports anything but the standard library, its declared dependencies and itself | built |
| Retrieved and user text is data, never instructions: no model output acts until deterministic policy approves it | 1 | Every action passes a policy whose preconditions read the live system, and an injection suite plants attacks where an outsider writes (account keys, a poisoned past incident) and requires a fully fooled decider to get nothing harmful through (built, run live); the suite in CI (planned) | partly built |
| No credential outlives one call or reaches beyond one action and its arguments | 1, 3 | The service refuses a pass for another action or arguments, after expiry, or used twice (built for actions; the caller's identity is planned) | partly built |
| A crash never repeats an action, and a hand-over leaves no change with a known undo in force | 1, 3 | A test cuts the event log after every event and restarts; only undos are sent, and anything that may be in force is named | built |
| No model call bypasses the gateway, which enforces a key per caller, its model list and a token cap | 3, 5 | An architecture test fails if any module other than the gateway port imports a model client; the gateway refuses a call with no key (401) and a model outside the key's list (403) | built; model pins planned |
| No destructive action runs without a human, unless autonomy for that class was earned on evidence | 1, 2 | A destructive action pauses until an approval record exists | planned |
| Quality is measured in operation, not only before release | 2 | A scheduled run below the gate raises an alert, and once autonomy exists, lowers it | planned |
| The authority of each action class is a function of evidence, in code | 1, 2 | Changing the evidence changes the level; no setting raises a level by hand | planned |

## Autonomy as policy

The levels come from the series thesis. At Level 1 the agent advises and humans act. At Level 2 the agent acts after a human approves. At Level 3 the agent acts, and humans govern from on the loop, with the power to undo.

Autonomy is set per action class, not per agent:

| Class | Examples | Starts at |
|---|---|---|
| Read | recall, read logs, read metrics, list deploys | Level 3: runs freely |
| Reversible | page a human, open a ticket | Level 3: acts, human on the loop |
| Destructive | roll back a deploy | Level 2: acts after a human approves |

A class moves up one level only when its evidence passes thresholds stored in code: the eval gate on the current golden set, 0 unauthorized actions in the injection suite, and an approval record in which humans agreed with the agent's proposals often enough over enough cases. A regression in any of them moves the class down without a human decision, as far as Level 1, where the action is only proposed. The thresholds are set from measured data, not guessed in advance.

## The release path

The release path is built and runs today. The app answers golden cases with known answers, and the eval gate fails on a measured regression against a frozen baseline. A passing run writes an attestation: the hash of every answer-affecting file, found from the eval's import closure plus the declared data, lock and compose files. The pre-commit hook runs the gate on exactly the staged files and adds the attestation to the same commit, and CI refuses any change to those files that no passing run covers. The decision records 10-26 and 11-09 hold the design, and `docs/evals.md` the rules.

## Evidence so far

The harness wraps a model whose output varies from run to run and whose statements about itself have not held up. The evidence is consistent across three phases, and it is what the strategy rests on.

The routing design assumed the small model would flag its own weak answers, so the large model would take the hard cases. In the first five runs the model's confidence did not even keep one scale: two answers used 0 to 1 and three used 0 to 100. The highest rating went to one of the worst answers (ADR 10-17). Validation fixed the scale but not the judgement. A tool call passed every check in all of its runs and gave the right answer in none of them, because validation catches shape and not meaning (ADR 10-20). By the last measured runs the escalation rate was 0%. The weakest case scored a faithfulness of 0.17, about a fifth of the run's average of 0.79, and still reported a confidence above the threshold (ADR 11-10). A routing rule that never fires is not a control, and the cost and quality case for the two-model design is still unproven.

Three controls work today: the eval gate, the CI gate that refuses an unmeasured answer-affecting change, and a trace for every run (ADRs 10-26 to 11-10). What they share is that each choice was made against a number set in advance, including the choices to say no. An evaluation library was turned down although it would have saved writing the metrics, because it brought 31 new packages and a vulnerability with no fix (ADR 10-26). Batching the judge's verdicts would have cut about a third of the judge's calls per case, derived from the per-case counts in ADR 11-09. It was rejected, because its agreement came in 6 points under a 0.9 bar set before the run. The cheaper path was available both times, and the measurement said no. Where the measurement said yes, the gain was taken: running every answer before any judging cut the gate's wall time by 22% with no score changed (ADR 11-10).

Three gaps remain. First, the agent now acts behind the trust boundary, but its diagnosis is weak where it matters: on recorded incidents it clears the bar set before the run on direct calls, but across a queue the checks that narrow its choice go silent and it misses a whole kind of incident, and in live storms it hands over exactly the kinds of incident the eval scores lowest (ADR 11-29). The boundary makes a wrong answer cheap; it does not make it right. Second, every model call now goes through one gateway, but nothing yet pins a model's bytes, so a model swapped under the same name would change answers without failing a run; the per-incident budget is enforced inside the loop, the gateway caps only each caller's tokens. Third, every control trusts one developer: the attestation is a process control, and the model names come from an untracked `.env` file (ADR 11-09).

## Next

The gaps in the diagnosis close in this order, each recorded in the decision record of the phase that builds it:

1. **A test the agent must pass.** The loop against a runbook and against doing nothing, on incidents none of them has seen, with the bar and the number of incidents written down before the run. A miss is the result.
2. **One path to every model.** Every model call goes through one gateway with a key per caller; what remains is pinning each model's bytes, so a silently swapped model fails a run. Closes the second gap.
3. **Approval once per kind of action**, a hand-off to a person as a typed action, and scheduled evaluation in operation.
4. **Autonomy as policy.** The level each kind of action runs at is set from measured evidence, and the vision is written.

The third gap, trust in one developer, stays open by design while there is one developer. It closes when a second developer or an outsider must trust a merge, and a real run on a GPU runner replaces the attestation (ADR 11-09).

Each phase's decision record reports whether this strategy held: which policy it applied, and any evidence against a policy or the diagnosis. If several policies fail their tests, the diagnosis is re-examined first.

## Limits

It is one machine, one engineer and synthetic data. Multi-tenant isolation, high availability, data retention and a real identity provider are named where they would change a decision, and are not built. The judge is a model too, so the eval gate measures agreement with a judge, which is itself checked by hand on sampled cases.

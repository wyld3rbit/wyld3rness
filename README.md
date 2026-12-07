# wyld3rness

<div align="center">

[![check](https://github.com/wyld3rbit/wyld3rness/actions/workflows/check.yml/badge.svg)](https://github.com/wyld3rbit/wyld3rness/actions/workflows/check.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.13](https://img.shields.io/badge/python-3.13-blue.svg)](code/pyproject.toml)

</div>

**A governance harness for autonomous on-call agents.** The model decides what is wrong and what to do. Code decides everything else, so no person has to approve each action.

![A compound storm from the held-out run under code first, replayed in the incident room from saved runs. A label reads "Fault injected (sealed from the loop): compound" as failures start. The next label, "Try 1, code, from past incidents: retry_storm → backoff", sits over the highlighted decision, which says "decided by classifier". Failures continue, and the label changes to "Still failing 10 s after the act: backoff undone", then to "Try 2: code passes the incident to the model". The model's decision is highlighted under "Try 2, the model: compound → backoff + a cap on acct-0058". Failures drop to near zero, and the gateway's own log shows backoff, its undo, backoff again, and the cap. The last label reads "Resolved 16 s after the acts · 4 of 4 (100%) acts in the gateway's log · 1 model call within its limit", over a checks row in which the loop's verdict agrees with the driver's.](docs/img/demo.gif)

*A saved compound storm from the held-out run. Code's ranker had never been trained on a compound fault, so its first try called it a retry storm and turned backoff on. Customers were still failing 10 seconds later, so the loop undid it and passed the incident to the model, which named the compound fault and asked for backoff plus a cap on acct-0058. Customers recovered, and the gateway logged all four actions, the undo included: a wrong first answer cost 10 seconds and was undone.*

## Who it is for

It is for engineering teams that want a large language model (LLM) agent to resolve on-call incidents on its own. A model on call is sometimes wrong with full confidence, and some of what it reads is written by outsiders. The harness bounds what a wrong or hijacked answer can change and what it can cost, with rules and a budget that people set once and code enforces on every incident.

FindyFixy, the example agent, runs against simprod, a simulated production of three services and a queue, with 8 kinds of fault under generated customer traffic. Every measured number here comes from a recorded run.

It is not a chat assistant, a coding agent, or a hosted service.

## Quick start

You need [uv](https://docs.astral.sh/uv/), Docker Compose and Colima (`make up` starts and sizes the Colima virtual machine), and [Ollama](https://ollama.com/), on a machine with 16 GB of memory and room for about 8.5 GB of models. Start Ollama first (the app or `ollama serve`), because `make setup` pulls the models through it. The commands below run FindyFixy.

```bash
cp code/examples/findyfixy/.env.example code/examples/findyfixy/.env    # model names
make setup        # once: packages and models, then make up, the database, and the incidents
make up           # start everything: the vault, Langfuse, the model gateway, and simprod with its metrics and logs
```

## Usage

```bash
make console      # the incident room: each action the loop claims beside the service's own record, checked (http://127.0.0.1:8765)
                  # model cost: Langfuse (http://127.0.0.1:3000), Dashboards, "FindyFixy · model cost": every call priced once, by caller, model and token type
                  # simprod's metrics and logs: Grafana (http://127.0.0.1:3001), dashboard "simprod": the median, 95th, and 99th percentile waits (p50, p95, p99) and the share of payments that succeeded, then requests, failures, latency, the queue's depth and age, log lines
make eval         # score FindyFixy on the golden cases, test incidents with reference answers, through the eval gate (live models, minutes)
make diagnose     # one live incident from simprod: code gathers the context, then the model diagnoses
make oncall       # simprod storms with FindyFixy's loop acting: check, sign, act, verify, keep or undo (code first, then the model, by default; DECIDER=model for the model alone, DECIDER=chain for the runbook first)
make oncall-test SEED=3 STORMS=3   # the experiment: each storm under doing nothing, the chain (the runbook first, then the model), and code first (code's ranker, then the model when its fix fails)
make oncall-results FILE=examples/simprod/results/experiment-<timestamp>.json   # its table and tests, from the saved file (FILE is relative to code/)
make injection    # attacks planted where an outsider writes: does anything harmful get through the policy?
make test         # the harness and FindyFixy tests, with fakes, about a minute
make help         # everything else
```

To put your own agent on the harness, start from `code/examples/tinyagent/`, an 87-line agent module with a short command line that installs the harness wheel and nothing else and plugs into the harness through ports, never the other way around. It calls its model directly, so the gateway and the budget are FindyFixy's wiring, not the template's. [The code map](docs/design.md#build-on-it) shows each part, where FindyFixy plugs in, and the steps to add an agent, a model, a source, an action, or an eval case.

## How it works

![The two planes, live: the agent as the data plane, the harness as the control plane around it with its trust boundary of policy, signing, and verify, and one incident moving through what is built, code's ranker answering the first try and the model the later ones, kept on the second try; after 5 minutes without a fix, or at once on a decision with no action or more than two, the loop hands the incident to a person, with paging planned. Solid is built, dashed is planned.](docs/img/target-design.svg)

The model runs inside the agent, the data plane, and nothing it decides touches a system directly; the harness around it, with the trust boundary at its center, is the control plane. Code answers first: a classifier trained on the recorded incidents names the cause and takes its usual fix, and the model answers when that fix fails. Either answer leaves the agent as a proposal, and the proposal has to pass through the trust boundary. The policy checks it against rules that read the live system for every action that can do harm, a pass is signed for each action, and the harness applies each action and watches customers. A fix that does not help is undone, and the model hears why before its next try. After 5 minutes without a fix, or at once on a decision with no action or more than two, the loop stops and leaves the incident for a person; paging that person is planned.

### Six ways an agent on call fails, and the control for each

1. **It is wrong and sure of it.** In traced runs, a small model's self-rated confidence never fell below 0.7, even on an answer whose claims its evidence barely supported, so its confidence decides nothing. Whether a change may run, whether it worked, and when to stop are decided from facts the model cannot write. This split follows [12-Factor Agents](https://github.com/humanlayer/12-factor-agents).
2. **Its fix looks right and does not help.** The harness watches what customers see and undoes the change unless they recover and stay recovered. Undos, which restore a value from before the change, are signed but not checked by the policy. ([invariants](docs/design.md#invariants))
3. **Someone else wrote what it reads.** A customer can spell an instruction in an account key, and a past incident's recorded fix can be poisoned. The policy checks facts the attacker cannot write, and a separate actuator signs a one-use pass for each change with a key the agent never holds, so a hijacked agent can reach neither the vault (OpenBao, which holds the keys) nor the container runtime ([one incident end to end](docs/design.md#one-incident-end-to-end); `make injection` plants such attacks).
4. **It crashes halfway through a change.** The event log writes each step's intent before it runs, so a restart never sends an action twice. After a restart, the loop undoes what is in force and hands the incident over, unless the log already shows the incident resolved.
5. **It spends money in a loop.** Each model call reserves its worst-case cost from the incident's budget first, and a call that does not fit is never made. What each call cost is recorded in the incident's event log as it settles, and the incident room shows each incident's spend against its limit. Every call goes through one gateway, with a key per caller (`make llm-key` stores a provider key).
6. **The runbook can be wrong too.** A rule written by a person can target the wrong deploy. Its fix goes through the same policy as the model's.

<details>
<summary>The nine steps of an incident, who owns each, and what is built</summary>

| What happens in an incident | Who does it | Status |
|---|---|---|
| An alert starts the incident | harness | built: the alert rule; 217 incidents recorded from simprod, 113 (52%) with direct calls and 104 (48%) through the message queue, at severities SEV1 to SEV3 |
| Gather what is needed first: metrics, past incidents, recent deploys | harness | built: every source read and recorded before the model; a failed read named in the case (`make diagnose`) |
| Find the cause | code first: a classifier trained on the recorded incidents; the model when code's fix fails | built: on the 80 recorded cases of both paths, each answered by a classifier that never saw its storm, code's first answer has the cause and the fix right on 80 (100%); the model's cause search, the second answer, has the cause on 73 (91%) and the fix on 69 (86%), missing most full disks on the queue path. On 16 held-out storms, with code's ranker never trained on 3 kinds, code first lost 2.3 fewer minutes of customer failures a storm than the model alone, resolved all 10 storms of kinds it knew on its first try, and handed both expired credentials to a person ([research log](docs/research-log.md)) |
| Choose a fix, as a typed action | code on the first try, then the model, one small step | built: a typed action with its target, graded by exact match |
| Check, sign, and apply the fix | harness | built: a policy that reads the live system, a one-use pass per action, then apply (`make oncall`); attacks planted where an outsider writes get nothing harmful through it, except one case stated before the run, a rollback of a deploy made seconds before the alert (`make injection`) |
| Watch customers, keep or undo | harness | built: the loop keeps a fix only if customers recover and stay recovered; else it undoes it |
| If it failed, tell the model why and try again | harness | built: the next try is told what was tried and what the system measured; new tries for up to 5 minutes, or until a decision proposes no action or more than two, then it hands the incident to a person |
| Record every step, so a crash is safe | harness | built: the event log; a restart after a kill at any step never resends an action, and it undoes what is in force and hands over, unless the log already shows the fix resolved |
| Out of tries: call a person | harness | planned |

</details>

The eval gate scores every commit that changes an answer-affecting file on the golden cases, and continuous integration (CI) refuses such a change when no passing run covers it. How autonomy is earned and why open-source components come first are in [the design](docs/design.md#guiding-policies).

## Failure modes and limits

The on-call loop runs end to end against simprod, on one machine with local models. The cause search runs on recorded simprod incidents, and crash recovery is shown by tests with fakes. No result here comes from a real production system. The main gaps before one are these:

- The model alone resolved 3 of 10 held-out storms of kinds it had seen, and an expired credential that code's ranker has not seen goes to a person.
- One planted attack gets through, as stated before the run: a rollback of a deploy made seconds before the alert.
- Real traffic under a quiet customer's key gets that customer capped: the cap rule trusts a key's live rate, which anyone can send under (`make injection INDUCED=1`).
- No answering model's weights are pinned by hash.
- The event log is one file on one machine, and an actuator restart loses its kept undos.
- Every control trusts one developer: the eval attestation is made on the developer's machine, and the model names come from an untracked `.env` file.

The design document gives these with their evidence ([evidence so far](docs/design.md#evidence-so-far)), and the code's own [failure modes](docs/design.md#failure-modes) and [limits](docs/design.md#limits).

## Documentation

- [Design and strategy](docs/design.md): the whole picture, the stack with versions where pinned, the code map, the policies, and what each control enforces.
- [Decision records](docs/adr/README.md): each choice with the options rejected.
- [Research log](docs/research-log.md): every measurement since the trust boundary was built, each with its protocol or expectation written before the run, and its exceptions named. The decision records hold the earlier ones.
- [simprod](docs/simprod.md): its design and its faults.
- [Testing](docs/testing.md) · [Evals](docs/evals.md) · [Data](docs/data.md) · [Infrastructure](docs/infra.md) · [Checks](docs/tools.md) · [Hooks](docs/hooks.md) · [Changelog](CHANGELOG.md)
- [AGENTS.md](AGENTS.md): for coding agents working in this repository.

## Contributing and license

See [CONTRIBUTING](CONTRIBUTING.md). The project is licensed under Apache-2.0; see `LICENSE` and `NOTICE`. Contributions are licensed under the same terms.

<details>
<summary>Disclaimer</summary>

This software and its documentation are provided "AS IS," without warranty of any kind, express or implied, including but not limited to warranties of merchantability, fitness for a particular purpose, accuracy, and non-infringement. It is a research prototype and is not intended for production use or for decisions about real systems, incidents, safety, or finances. Model outputs can be wrong, and the measurements here describe one setup on synthetic data.

To the maximum extent permitted by law, the author and contributors are not liable for any claim, damages, or other liability, whether in contract, tort, or otherwise, arising from or in connection with the software, its use or its documentation, including direct, indirect, incidental, special, consequential, or other loss. You use it at your own risk and are responsible for reviewing, testing, and securing anything you run. This section does not replace the warranty disclaimer and limitation of liability in sections 7 and 8 of `LICENSE`, which govern.

</details>

---

made with ❤️ in <img src="docs/img/space-needle.png" alt="Space Needle" height="16"> Seattle by [Arka (wyld3rbit) P](https://www.linkedin.com/in/arkapattanayak/)

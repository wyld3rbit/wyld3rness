# wyld3rness

<div align="center">

[![check](https://github.com/wyld3rbit/wyld3rness/actions/workflows/check.yml/badge.svg)](https://github.com/wyld3rbit/wyld3rness/actions/workflows/check.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.13](https://img.shields.io/badge/python-3.13-blue.svg)](code/pyproject.toml)

</div>

**A governance harness for autonomous on-call agents.** The model decides what is wrong and what to do. Code decides everything else, so no person has to approve each action.

![One recorded retry storm replayed in the incident room, from the fault. The runbook has no rule, and the model proposes backoff plus a rate cap on acct-0977, the top key in its case at under 1 request a second; the decision is highlighted under a large label, "model asks: backoff + a cap on acct-0977". The policy's check, highlighted next, refuses the cap, because its live read finds no key sending 10 a second, and a large label reads "cap refused: no key sends 10/s or more now"; backoff goes through. Failures then drop to zero, and the gateway's own log, showing only backoff, and the empty caps setting are highlighted under a label, "only backoff sent; caps {}".](docs/img/demo.gif)

*A saved retry storm. The model asked for backoff and a cap on acct-0977, the top key in its case at under 1 request a second. The policy's live read refused the cap, because no key was sending 10 a second, so backoff ran alone and customers recovered. This run applied the allowed part of a refused decision, a setting still under test.*

On-call work that a machine could do still wakes people up. An LLM agent can take some of it, but it will sometimes be wrong with full confidence, and some of the text it reads is written by outsiders. The harness limits what a wrong answer can change and what it can cost. People set the rules and the budget before anything runs, and code decides every step after that except the cause and the fix.

## The short version

1. **The model makes two decisions; code owns the rest.** An incident runs as ordinary code, modeled on [12-Factor Agents](https://github.com/humanlayer/12-factor-agents). Whether a change may run, whether it worked, and when to stop are decided from facts the model cannot write.
2. **Every change is checked before it runs and undone if customers do not recover.** Undos, which restore a value from before the change, are signed but not policy-checked. ([invariants](docs/design.md#invariants))
3. **Every model call is paid for in advance.** Each call reserves its worst-case cost from the incident's budget first, and a call that does not fit is never made. What each call cost is recorded in the incident's event log as it settles, and the incident room shows each incident's spend against its limit. Every call goes through one gateway, which reads the provider keys from OpenBao (`make llm-key` stores one); each caller has its own key, naming the models it may call.
4. **Customer signals decide whether a fix worked.** A fix counts when customers recover and stay recovered, as measured from signals the agent cannot write.
5. **Every change carries its own pass.** The agent asks an actuator, a separate service, which checks the change against the rules again, has a one-time pass signed for exactly that change with a key the agent never holds, carries it out and keeps its undo; the service that runs it checks the pass and whom it was signed for. The agent runs in its own container, which holds only its gateway key and its actuator token: a hijacked package inside it can reach neither the vault, nor another caller's key, nor the container runtime, and a probe checks that before every run.
6. **Autonomy is earned by evidence.** A bar is written before each run, and a run that misses its bar is reported as a result and never rerun to pass. The plan is for an agent to keep a kind of work only while it beats the simplest alternative, such as an automated runbook. ([autonomy as policy](docs/design.md#autonomy-as-policy), [research log](docs/research-log.md))
7. **Adopt before building.** Pinned open-source components come first, and custom code covers only what they lack. ([guiding policies](docs/design.md#guiding-policies))

## How it works

![The two planes, live: one incident moves through what is built, from the alert through the agent and down the trust boundary of policy, signing, and verify, back to the agent when a fix is undone, and out to a person after 5 minutes, with paging planned. Every model call is charged to the budget, and the agent and the harness both record every step. Solid is built, dashed is planned.](docs/img/target-design.svg)

The model runs inside the agent, the data plane, and nothing it decides touches a system directly; the harness around it, with the trust boundary at its center, is the control plane. A runbook answers first when one of its rules matches, and the model answers when none does or the rule's fix fails. Either answer leaves the agent as a proposal, and the proposal has to pass through the trust boundary. The policy checks it against rules that read the live system for every action that can do harm, a pass is signed for each action, and the harness applies each action and watches customers. A fix that does not help is undone, and the model hears why before its next try. After 5 minutes without a fix, the loop stops and leaves the incident for a person; paging that person is planned. The incidents the harness is tested on come from simprod, a simulated production of three services under generated customer traffic.

<details>
<summary>The nine steps of an incident, who owns each, and what is built</summary>

| What happens in an incident | Who does it | Status |
|---|---|---|
| An alert starts the incident | code | the alert rule built; 217 incidents recorded from simprod's 8 fault kinds, 113 with direct calls and 104 through the message queue, at severities 1 to 3 (SEV1 to SEV3) |
| Gather what is needed first: metrics, past incidents, recent deploys | code | built: every source read and recorded before the model; a failed read named in the case (`make diagnose`) |
| Find the cause | a runbook's rule first; the model on what it has no rule for or does not fix | built: the model graded on recorded incidents, above its pre-set bar on direct calls and short of it across the queue; runbook first, then the model, beat doing nothing on held-out storms |
| Choose a fix, as a typed action | model, one small step | built: a typed action with its target, graded by exact match |
| Check, sign, and apply the fix | harness | built: a policy that reads the live system, a one-time pass per action, then apply (`make oncall`); attacks planted where an outsider writes get nothing harmful through it, except one case stated before the run, a rollback of a deploy made seconds before the alert (`make injection`) |
| Watch customers, keep or undo | harness | built: the loop keeps a fix only if customers recover and stay recovered; else it undoes it |
| If it failed, tell the model why and try again | code | built: the next try is told what was tried and what the system measured; new tries for up to 5 minutes, then it hands the incident to a person |
| Record every step, so a crash is safe | harness | built: the event log; a restart after a kill at any step never resends an action, and it undoes what is in force and hands over, unless the log already shows the fix resolved |
| Out of tries: call a person | harness | planned |

</details>

Before any of this ships, the evaluation gate scores every commit on golden cases, which are test incidents with reference answers. Continuous integration (CI) refuses an answer-affecting change that no passing run covers. [Design and strategy](docs/design.md) describes every control and policy.

## Why a harness

An agent on call fails in at least six ways, and each one needs a control that does not depend on the agent getting it right.

1. **It is wrong and sure of it.** In traced runs, a small model's self-rated confidence never fell below 0.7, even on an answer whose claims its evidence barely supported, so its confidence decides nothing. A policy that reads the live system decides what may run.
2. **Its fix looks right and does not help.** The harness watches what customers see and undoes the change when they do not recover.
3. **Someone else wrote what it reads.** A customer can spell an instruction in an account key, and a past incident's recorded fix can be poisoned. The policy checks facts the attacker cannot write, and the pass is signed where the agent cannot reach the key (`make injection` plants such attacks).
4. **It crashes halfway through a change.** The event log writes each step's intent before it runs, so a restart never sends an action twice. It undoes what is in force and hands the incident over, unless the log already shows the fix resolved.
5. **It spends money in a loop.** Each model call reserves its worst-case cost first, and a call that does not fit the incident's budget is never made.
6. **The runbook can be wrong too.** A rule written by a person can target the wrong deploy. It goes through the same policy as the model.

## How we got here

The harness grew one control at a time, each answering what the last one exposed, and [the decision records](docs/adr/README.md) keep each choice with the options it rejected. It started as a router that sent each incident to a small model first and escalated when the answer broke its contract or its confidence was low. The contract became typed and validated, tool arguments included. The agent got a memory of past incidents in Postgres, and hybrid keyword and vector search plus a reranker taught that memory to find the right one. Measured answer quality then became a gate on every release, built into the harness and attested in CI so that an uncovered change cannot merge. Tracing every run showed that the model's own confidence could not flag its wrong answers. So the latest step leaves the model only the cause and the fix, and puts a trust boundary around everything else in the incident flow.

## Quick start

You need [uv](https://docs.astral.sh/uv/), Docker Compose with a runtime (Colima or Docker), and [Ollama](https://ollama.com/), on a machine with 16 GB of memory and room for about 8.5 GB of models. Start Ollama first (the app or `ollama serve`), because `make setup` pulls the models through it. The commands below run FindyFixy, the event detection, determination, and mitigation agent the harness is tested on.

```bash
cp code/examples/findyfixy/.env.example code/examples/findyfixy/.env    # model names
make setup        # once: packages, models, database, incidents
make up           # start everything: the vault, Langfuse, the services, the model gateway, simprod and its metrics and logs
make console      # open http://127.0.0.1:8765
make help         # everything else
```

## Usage

```bash
make console      # the incident room: each action the loop claims beside the service's own record, checked; the earlier architecture map at /parts-1-6
                  # model cost: Langfuse (http://127.0.0.1:3000), Dashboards, "FindyFixy · model cost": every call priced once, by caller, model and token type
                  # simprod's metrics and logs: Grafana (http://127.0.0.1:3001), dashboard "simprod": what customers waited (p50, p95, p99) and the share of payments that succeeded, then requests, failures, latency, the queue's depth and age, log lines
make eval         # score FindyFixy on the golden cases, test incidents with reference answers, through the harness (live models, minutes)
make diagnose     # one live incident from simprod: code gathers the context, then the model diagnoses
make oncall       # simprod storms with FindyFixy's loop acting: check, sign, act, verify, keep or undo
make oncall-test SEED=3 STORMS=2   # the experiment: each storm under doing nothing, the runbook, the model, the chain (the runbook then the model), and the chain applying the allowed part of a refused decision
make oncall-results FILE=examples/simprod/results/experiment-<timestamp>.json   # its table and tests, from the saved file
make injection    # attacks planted where an outsider writes: does anything harmful get through the policy?
make test         # the harness and FindyFixy tests, with fakes, about a minute
```

## Plug in your own agent

Every model call goes through the gateway: give your agent its own key in the gateway's config and call models through `Gateway.complete` in `code/src/wyld3rness/model.py`. To put your own agent on the harness, start from `code/examples/tinyagent/`, an 87-line agent that handles one alert with one typed model call through the harness's validated contract and writes every step to its event log. It installs the harness wheel and nothing else (`make harness-install`). To grade your agent with the evaluation gate, implement `SystemUnderTest` in `code/src/wyld3rness/eval/sut.py`. To let your agent act, implement the `Environment` port in `code/src/wyld3rness/loop/env.py`. Its `apply` carries out one typed action with its pass and returns that action's undo. Then give the loop a `Policy` (`code/src/wyld3rness/loop/policy.py`) that names the kinds of action allowed, each with a precondition that reads the live system; FindyFixy's are in `code/examples/findyfixy/src/findyfixy/oncall/`. The harness never imports an agent, and a test fails if it does. [The code map](docs/design.md#build-on-it) shows each part, where FindyFixy plugs in, and the steps to add an agent, a model, a source, an action or an eval case.

## Documentation

- [Design and strategy](docs/design.md): the whole picture, the stack with every tool's pinned version, the code map, the policies, and what each control enforces.
- [Decision records](docs/adr/README.md): each choice with the options rejected.
- [simprod](docs/simprod.md), the simulated production FindyFixy is tested against.
- [Testing](docs/testing.md) · [Evals](docs/evals.md) · [Data](docs/data.md) · [Infrastructure](docs/infra.md) · [Checks](docs/tools.md) · [Hooks](docs/hooks.md) · [Changelog](CHANGELOG.md)
- [AGENTS.md](AGENTS.md): for coding agents working in this repository.

## Status

This is a research prototype, run on one machine with local models, synthetic data, and a simulated production. Nothing here is evidence of safety on real systems.

## Contributing and license

See [CONTRIBUTING](CONTRIBUTING.md). The project is licensed under Apache-2.0; see `LICENSE` and `NOTICE`. Contributions are licensed under the same terms.

<details>
<summary>Disclaimer</summary>

This software and its documentation are provided "AS IS," without warranty of any kind, express or implied, including but not limited to warranties of merchantability, fitness for a particular purpose, accuracy, and non-infringement. It is a research prototype and is not intended for production use or for decisions about real systems, incidents, safety, or finances. Model outputs can be wrong, and the measurements here describe one setup on synthetic data.

To the maximum extent permitted by law, the author and contributors are not liable for any claim, damages, or other liability, whether in contract, tort, or otherwise, arising from or in connection with the software, its use or its documentation, including direct, indirect, incidental, special, consequential, or other loss. You use it at your own risk and are responsible for reviewing, testing, and securing anything you run. This section does not replace the warranty disclaimer and limitation of liability in sections 7 and 8 of `LICENSE`, which govern.

</details>

---

made with ❤️ in <img src="docs/img/space-needle.png" alt="Space Needle" height="16"> Seattle by [Arka (wyld3rbit) P](https://www.linkedin.com/in/arkapattanayak/)

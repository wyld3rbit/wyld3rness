# wyld3rness

A governance harness for autonomous on-call agents: the agent decides what is wrong and what to do, and code decides everything else, so no person has to approve each action.

![One recorded storm replayed in the incident room: the runbook has no rule, the model caps the runaway key and turns backoff on, each act matches the gateway's own log, and customers recover](docs/img/demo.gif)

## Why

On-call work that a machine could do still wakes people up. An LLM agent can take some of it, but it will sometimes be wrong with full confidence, and the text it reads can be hostile. wyld3rness makes being wrong safe and affordable instead of trying to make the agent never wrong: people set the rules and the budget before anything runs, and code decides every step after that.

## Vision

On-call where agents handle incidents end to end and people govern the system instead of approving each step. An agent detects a fault, fixes it, rolls back what does not work and writes the postmortem, inside rules and a budget that people set. A person approves each new kind of action once, and evidence keeps or removes it. The project tests whether that is reachable today with open-source parts, one level of autonomy at a time ([autonomy as policy](docs/design.md#autonomy-as-policy)).

## Philosophy

- **Two model decisions; code owns the rest.** An incident runs as ordinary code, after [12-Factor Agents](https://github.com/humanlayer/12-factor-agents). The model decides what is wrong and what to do; whether a change may run, whether it worked and when to stop are decided from facts the model cannot write.
- **Make being wrong safe and affordable.** Every change is limited before it runs, judged after, undone when it did not help and paid for from a budget.
- **Judge on what customers saw.** A fix counts only when customers recover and stay recovered, measured outside the agent's reach.
- **Least privilege.** Every change carries a one-time pass bound to exactly that change, and the service checks it. Today the signing pass sits in the agent's process; moving it out is planned.
- **Autonomy is earned by evidence.** A bar is written before each run, a rejection is a result, and an agent keeps a kind of work only while it beats the simplest alternative, such as an automated runbook.
- **Adopt before building.** Established, open-source, pinned components first; custom code only for what they lack.

## How it works

![The two planes, live: one incident moves through what is built, from the alert through the agent, policy, signing and verify, back to the agent when a fix is undone, while every model call is charged to the budget and every step is recorded. Solid is built, dashed is planned.](docs/img/target-design.svg)

| What happens in an incident | Who does it | Status |
|---|---|---|
| An alert starts the incident | code | the alert rule built; 113 incidents recorded from simprod's 8 fault kinds, SEV1 to SEV3 |
| Gather what is needed first: metrics, past incidents, recent deploys | code | built: every source read and recorded before the model; a failed read named in the case (`make diagnose`) |
| Find the cause | a runbook's rule first; the model on what it has no rule for or does not fix | built: the model graded on recorded incidents, below its pre-set bar; runbook first, then the model, beat doing nothing on held-out storms |
| Choose a fix, as a typed action | model, one small step | built: a typed action with its target, graded by exact match |
| Check, sign and apply the fix | harness | built: a policy that reads the live system, a one-time pass per action, then apply (`make oncall`); attacks planted where an outsider writes get nothing harmful through it (`make injection`) |
| Watch customers, keep or undo | harness | built: the loop keeps a fix only if customers recover and stay recovered; else it undoes it |
| If it failed, tell the model why and try again | code | built: the next try is told what was tried and what the system measured; new tries for up to 5 minutes, then the safe state |
| Record every step, so a crash is safe | harness | built: the event log; a restart after a kill at any step never resends an action, undoes what is in force and hands over |
| Out of tries: call a person | harness | planned |

Before a change to the agent ships, the eval gate scores it on golden cases at every commit, and CI refuses an answer-affecting change that no passing run covers. [Design and strategy](docs/design.md) has the full picture.

## Quick start

You need [uv](https://docs.astral.sh/uv/), Docker Compose with a runtime (Colima or Docker) and [Ollama](https://ollama.com/): 16 GB of memory and about 8.5 GB of models.

```bash
cp code/examples/findyfixy/.env.example code/examples/findyfixy/.env    # model names
make setup        # once: packages, models, database, incidents
make up           # start the services
make console      # open http://127.0.0.1:8765
make help         # everything else
```

## Usage

```bash
make console      # the incident room: each action the loop claims beside the service's own record, checked; the Parts 1-6 map at /parts-1-6
make eval         # score FindyFixy on the golden cases through the harness (live models, minutes)
make sim-up       # start simprod, the simulated production
make diagnose     # one live incident from simprod: code gathers the context, then the model diagnoses
make oncall       # simprod storms with FindyFixy's loop acting: check, sign, act, verify, keep or undo
make oncall-test SEED=3 STORMS=2   # the experiment: each storm under nobody, the runbook, the model and the runbook then the model
make oncall-results FILE=examples/simprod/results/experiment-<timestamp>.json   # its table and tests, from the saved file
make injection    # attacks planted where an outsider writes: does anything harmful get through the policy?
make test         # the harness and FindyFixy tests, with fakes, about a minute
```

To put your own agent on the harness, start from `code/examples/tinyagent/`: one alert, one typed model call through the harness's validated contract, every step in its event log, and about 100 lines. It installs the harness wheel and nothing else (`make harness-install`). To grade your agent with the eval gate, implement `SystemUnderTest` in `code/src/wyld3rness/eval/sut.py`. The harness never imports an agent, and a test fails if it does. [The harness guide](docs/harness.md) shows each part and where FindyFixy plugs in.

## Documentation

- [Design and strategy](docs/design.md): the whole picture, the policies and what each control enforces.
- [Decision records](docs/adr/README.md): each choice with the options rejected.
- [FindyFixy](docs/findyfixy.md), the agent it is tested on, and [simprod](docs/simprod.md), the simulated production.
- [Harness](docs/harness.md) · [Testing](docs/testing.md) · [Evals](docs/evals.md) · [Data](docs/data.md) · [Infrastructure](docs/infra.md) · [Checks](docs/tools.md) · [Hooks](docs/hooks.md) · [Changelog](CHANGELOG.md)
- [AGENTS.md](AGENTS.md): for coding agents working in this repository.

## Status

A research prototype: one machine, local models, synthetic data and a simulated production. Nothing here is evidence of safety on real systems.

## Contributing and license

See [CONTRIBUTING](CONTRIBUTING.md). Apache-2.0: see `LICENSE` and `NOTICE`. Contributions are licensed under the same terms.

<details>
<summary>Disclaimer</summary>

This software and its documentation are provided "AS IS", without warranty of any kind, express or implied, including but not limited to warranties of merchantability, fitness for a particular purpose, accuracy and non-infringement. It is a research prototype and is not intended for production use or for decisions about real systems, incidents, safety or finances. Model outputs can be wrong, and the measurements here describe one setup on synthetic data.

To the maximum extent permitted by law, the author and contributors are not liable for any claim, damages or other liability, whether in contract, tort or otherwise, arising from or in connection with the software, its use or its documentation, including direct, indirect, incidental, special, consequential or other loss. You use it at your own risk and are responsible for reviewing, testing and securing anything you run. This section does not replace the warranty disclaimer and limitation of liability in sections 7 and 8 of `LICENSE`, which govern.

</details>

---

made with ❤️ in <img src="docs/img/space-needle.png" alt="Space Needle" height="16"> Seattle by [Arka (wyld3rbit) P](https://www.linkedin.com/in/arkapattanayak/)

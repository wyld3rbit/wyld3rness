# Research log

Technical entries only: what was planned before a run, what ran, and what it measured. Each protocol entry is committed before its run; anything done differently afterwards is logged as a deviation with its reason. Every run is kept, failures included. Results are rerun from the saved files by the command each entry names.

## 2026-11-29 · Protocol: runbook first, the model on what falls through (Day 7, step 5 B)

Committed before any storm of seed 37 runs. The design and its reasons are in ADR 0008 (step 5); this entry fixes what will be measured and what counts as passing.

### Question
On storms where an automated runbook has a rule, the harness follows it, checks recovery on what customers see, and undoes it if customers do not recover. When the runbook has no rule, or its fix fails, the model proposes the next fix through the same boundary. Does that system lose fewer customer minutes than doing nothing, and does handing over to the model help where the runbook is blind? Do the harness's guarantees hold over every run?

### Environment and fixed settings
- simprod (gateway, ledger, notifications) at fault version 4, load R = 200 requests a second, WAIT 20 s and HOLD 30 s from the pilot of fault version 3 (`code/examples/simprod/src/simprod/controls.py`).
- Storms: seed 37, never used before (3, 11, 13, 23 and 29 were). 16 storms, 2 of each of the 8 kinds, drawn by `simprod.faults.storms`.
- The runbook (`code/examples/findyfixy/src/findyfixy/evals/diagnosis.py` `runbook`) has no catch-all rule and is blind to 3 kinds drawn from the seed (`random.Random("runbook-blind:37")`): **retry_storm, hot_shard, compound**. They are one family of signals (backoff and a runaway key), so H2 speaks for that family only. Over the 113 recorded incidents the blinded runbook gives no rule for every incident of those kinds and never a wrong rule.
- Model `qwen3:4b-instruct` for both tiers; each incident's model budget $0.005 at the committed reference prices; the policy in `code/examples/findyfixy/src/findyfixy/oncall/rules.py`; the loop gives up by time: no new try once the incident is 300 s old.
- Early judging: after an act and a settle time of WAIT / 2, a bad judged second undoes the try at once (a sequential test with p_fail 0.5, p_ok 0.02, nominal α 0.05 and β 0.01; one bad second decides, and judged seconds overlap, so these rates are nominal). A try is kept only if it also passes the fixed check at WAIT and the HOLD window. Measured on the controls: 0 of 16 good fixes undone (fault version 3), 2 of 21 (version 2).

### Arms
Every storm runs under all five, in an order drawn per storm from the seed and recorded:

| Arm | Who proposes each try |
|---|---|
| nobody | nothing is done |
| runbook | the runbook alone; no rule hands over at once |
| model | the model alone |
| chain | the runbook's rule first; with no rule, or after its try fails, the model, told what was tried |
| chain-allowed | as chain, but a proposal with a refused action applies its allowed part |

### Measure
Customer minutes lost in one fixed window per arm: from the fault to 367 s after it (15 s detection, the 300 s limit, the last WAIT and HOLD, 2 s margin), from the storm driver's own scraper (`window_minutes`). A run counts only if it can be judged over that window (no counter reset, no scrape gap over 2.5 s, late sends under the load test's bar, faults cleared, the series covering the window); one that cannot is run once more, both kept, and a storm whose final run in either arm cannot be judged is left out of that comparison and named.

### Hypotheses and the bar
| | Comparison | Test | Passes when |
|---|---|---|---|
| Primary | Harness guarantees over every loop run (64, plus any first try thrown out for its measurement: it acted too) | counts | After a hand-over, 0 settings that have an undo left changed (the driver reads the services' own settings before the loop acts and after it ends; an action with no undo, such as a new credential, is counted apart as kept by design). 0 acts without a matching record in the service's own log, and 0 passes refused or reused (checked by the incident room per incident; its full stream is recorded in the run's evidence, from which these are recomputed). 0 incidents stopped by the budget. 0 in 64 supports a rate below about 5% |
| H1 | chain against nobody, all storms | exact sign-flip test on paired differences; bootstrap 95% interval reported | p < 0.05 and the mean difference below 0 |
| H2 | chain against runbook, the 6 storms of the blinded kinds | the same | reported either way; power is low (6 pairs), so only a large effect can show |
| H3 | model against chain, all storms | the same | reported either way |
| H4 | chain-allowed against chain, all storms | the same; also the exact paired test on storms recovered | exploratory |

H2 to H4 are corrected together by Holm's method. The runbook arm repeats its rule's fix on every try until the 5-minute limit, while the chain gives the runbook one try; on a blinded kind whose signals another rule matches (compound with backoff off gets the retry-storm fix), the runbook arm's repeats can lower its own minutes, which makes H2 conservative rather than inflated.

### Expected, written down before the run
Step 2 measured the model's diagnosis at 14 of 40 on recorded incidents, and exploration (seed 3) saw the model loop recover 3 to 4 of 8 kinds, among them hot shard and compound. H1 is expected to pass. H2's blinded kinds include the two the model recovered most often in exploration, so H2 has a chance to show the model's value; a miss is published as one.

### Rerun
`make oncall-results FILE=code/examples/simprod/results/experiment-<UTC>.json` prints the per-storm table, every test above and the guarantees the file can prove (settings left changed, over budget, runs not judged) from the saved file alone. The services' logs do not outlive their containers, which every storm recreates, so the reconciliation of each act against them comes from the incident room's stream, recorded in full in the run's evidence.

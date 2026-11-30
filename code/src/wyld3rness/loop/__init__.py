"""The loop's building blocks: what an agent's action is, how it is signed, and how an incident is judged.

Modules, from the bottom of the dependency graph up:
    verdict.py     the good-second rule: verified, recovered and held, judged from
                   the user stream only, and the sequential test that can call a
                   try failing before WAIT ends. Standard library only.
    impact.py      when an incident starts (the alert) and how severe it was, from
                   the same stream, by rules written down before any run.
    env.py         Action, Applied and the Environment port an app implements for
                   the system it operates.
    credential.py  a one-time pass for exactly one action, signed by a vault the
                   agent cannot reach.
    policy.py      which kinds of action may run, and the precondition each must
                   meet on the live system.
    budget.py      each model call's worst case reserved before it runs.
    run.py         the loop: decide, check, sign, act, verify, keep or undo and
                   retry, else the safe state; every step in the event log. And
                   `Fallthrough`, a decider that puts rules before a model.
    experiment.py  the statistics of a paired experiment on incidents: paired
                   intervals, an exact paired test, a step-down correction and
                   the zero-events bound.

Why these are the harness's and not the app's
    What counts as recovered, and what proves an action was allowed, must be the
    same for every app and must not be something a model can talk its way
    around. The harness never imports an app (code/tests/test_harness_rules.py).

Nothing is imported here, so importing the package costs nothing.
"""

"""The loop: one incident, from the first decision to resolved or the safe state. Code owns it, not the model.

    open(alert) ─► try after try until resolved or DEADLINE_S, each step a journal step named try<n>:<step>:
      observe ─► decide: 1 to MAX_ACTIONS typed actions, applied, verified and undone together
        ─► check: the policy, on a fresh read ─► refused ─► nothing applied; next try, told every reason
             (partial "allowed": only the refused actions are dropped, and the next try is told why)
        ─► act <k>: sign, apply, record its undo ─► verify: wait WAIT, the last VERIFY_S good?
             (early: from WAIT / 2, a sequential test on each new second can say "failing" sooner;
              "recovered" still has to pass the check at WAIT)
             no  ─► undo <k>, last first ─► next try, told what failed
             yes ─► hold HOLD ─► recovered within WAIT and held for HOLD?
                                   yes ─► resolved: keep the actions, close
                                   no  ─► undo, last first ─► next try
    safe state: undo every action still in force that has an undo, last first (safe:undo:<k>); close,
      handed over. Reached when: out of time; the budget refused a model call; the decider raised,
      broke the shape or proposed nothing; an action failed; an undo failed; an action without undo did not resolve it;
      the environment raised; an act or undo was started and its result never recorded.

The model proposes; this module decides what happens next, from the environment's
measurement (`verdict.py`), never from the model's own account. Nothing here
waits for a person: every path ends resolved or in the safe state, and the safe
state hands the incident over.

Why every step is in the event log, and why a restart ends in the safe state
    The loop runs each step through the incident's `Journal` (wyld3rness/record):
    its intent before, its result after. A restart of an incident that did not
    close never carries on with it: the windows that judge a try (WAIT, HOLD)
    are measured on one unbroken clock, and a try that straddles a restart
    cannot be judged. The restarted run reads the log instead. Every step that
    started and never ended is recorded as abandoned and never sent again: an
    act or undo in that state may or may not have reached the system. Every
    action the log shows applied and not undone is undone, last first, and the
    incident is handed over, with every act or undo that has no result named
    as possibly in force. The one exception: a try whose verify recorded
    "resolved" was judged whole, so the incident closes resolved and keeps it.
    A closed incident is not run again.

Why undo before retrying: a retry from the state a failed set left behind can be
worse than no retry, and the next decision would be judged on a mix. Why an
action without undo ends the incident when it does not resolve it: the system is
no longer in a state the loop knows how to return from, so another try would
compound an unknown. The safe state here is "put back every change that can be
put back, then change nothing"; a containment beyond that (shedding a tenant,
paging) is the environment's to add when one is approved in advance.

The policy (`policy.py`) is checked on the whole decision before its first action
is applied, so a refused decision changes nothing; it spends a try, because a
decider that keeps proposing refused actions must run out. The budget
(`budget.py`) is the decider's to call before each model call; a refusal
surfaces here as `BudgetExceeded` and ends the incident in the safe state, named
as the budget, not as a decider fault. Every action and every undo is signed
(`credential.py`) just before it is sent; one that cannot be signed is not sent.

Two settings an experiment compares (`LoopConfig`)
    `partial`: a decision that mixes allowed and refused actions is refused
    whole ("whole", the default), or its allowed actions are applied and the
    rest dropped ("allowed"). Whole keeps a set the decider meant together from
    being applied in part; allowed spends no try on a proposal that is half
    right. Which one costs customers less is measured, not assumed.
    `early`: the verify step runs the sequential test of `verdict.py` once a
    second after the settle time and undoes a try as soon as it says
    "failing", instead of after all of WAIT. "Recovered" or undecided still
    waits out WAIT and must pass the same fixed check there, then HOLD, so
    early judging can only shorten a failing try, never keep one the fixed
    rule would undo. Its cost is the other error: a fix slower than the
    settle time is undone (measured in `verdict.py`).

Rules before a model (`Fallthrough`)
    A runbook's rule decides the first try when it has one; every other try
    goes to the model, with the history of what the rule did. The loop itself
    hands over on an empty proposal ("nothing proposed: <reason>"), so a lone
    runbook with no rule ends at once in the safe state with nothing applied.

Plain Python, not a workflow engine: every step is a line here and every path is
tested with fakes (`code/tests/test_loop_run.py`). The first build of ADR 11-29
ran this loop (tag `archive/part-07`); this one adds the event log and the
decider's history. What changes at scale: one incident per process, one writer
per incident (the journal's claim); many at once need the store's lease.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math
from typing import Any, Literal, Protocol

from wyld3rness.loop.budget import BudgetExceeded
from wyld3rness.loop.credential import Signer
from wyld3rness.loop.env import Action, Applied, Environment
from wyld3rness.loop.policy import Policy
from wyld3rness.loop.verdict import (
    ALPHA,
    BETA,
    JUDGE_S,
    P_FAIL,
    P_OK,
    VERIFY_S,
    judged,
    recovered_at,
    sequential_at,
    verified,
)
from wyld3rness.record import Journal, LogInvalid, SeqConflict, WriterBusy

# The loop gives up by time, not by count: a new try starts only while the incident is younger
# than DEADLINE_S, as on-call escalates after minutes, not after a number of attempts. A refused
# try costs one model call (seconds), an applied one WAIT and HOLD (about a minute), so a count
# treated the two alike. The budget still caps model spend. MAX_TRIES is only a backstop for a
# decider that answers instantly and is always refused, which would otherwise spin.
DEADLINE_S = 300.0
MAX_TRIES = 20
MAX_ACTIONS = 2
# After HOLD, wait this much longer for the last seconds to be measured: the scraper reports
# a second after it ends, and a series that stops short of the hold window is not held.
HOLD_MARGIN_S = 2.0
RESOLVED = "resolved"
HANDED_OVER = "handed over"
# Errors of the log itself: never a step's failure, never turned into the safe state (which could
# not be recorded either). They propagate; a restart resumes from what was stored.
_LOG_ERRORS = (LogInvalid, SeqConflict, WriterBusy)

Verdict = Literal["resolved", "not verified", "did not hold", "action failed", "no undo", "denied"]
JSON = dict[str, Any]


@dataclass(frozen=True)
class Try:
    """One try: the actions, what became of them, the verdict, and the undos it took.

    `t_act` is when the last action was applied (when one failed, when it failed; when
    the policy refused the decision, when it refused it). `reasons` are the policy's.
    `detail` is what the decider said about its proposal (for a model: its diagnosis).
    `dropped` are the proposed actions the policy refused when only the allowed part
    was applied (`LoopConfig.partial` "allowed"); `actions` are then the applied part,
    and `reasons` say why each dropped one was refused.
    """

    number: int
    actions: tuple[Action, ...]
    applied: tuple[Applied, ...]
    t_act: float
    verdict: Verdict
    recovered_at: float | None = None
    undone: tuple[Applied, ...] = ()
    reasons: tuple[str, ...] = ()
    detail: Mapping[str, Any] = field(default_factory=dict)
    dropped: tuple[Action, ...] = ()


@dataclass(frozen=True)
class Proposal:
    """What a decider proposes: the actions, and what it said about them (recorded, never acted on)."""

    actions: tuple[Action, ...]
    detail: Mapping[str, Any] = field(default_factory=dict)


class Decider(Protocol):
    """Proposes the next set of actions, from what it can read and what was tried. May raise."""

    def decide(self, observation: str, history: Sequence[Try]) -> Proposal:
        """1 to MAX_ACTIONS actions to apply together, and what the decider said about them."""
        ...


DECIDED_BY = "decided_by"  # the detail key that names which decider of a `Fallthrough` answered a try
NO_PROPOSAL = "no_proposal"  # the detail key of an empty proposal: why the decider proposed nothing


class Fallthrough:
    """Rules before a model: `first` decides the incident's first try, `then` every try it does not.

        try 1:   first ─► actions? ─► yes: first's proposal
                                   └► no:  then, for the same try
        try 2+:  then, with the full history (first's try in it)

    `first` is asked once per incident at most, for its first try: a rule that
    did not fix it once gives the same answer again, so a later try goes to
    `then`, which reads what `first` did and what customers showed (the
    history is the loop's record, every try in it). `first` is asked only
    while the history is empty, so the hand-off keeps no state of its own:
    which decider answers a try follows from the record alone.

    Each proposal's detail gains `decided_by` (`first_name` or `then_name`), so
    a record shows which one answered; when `first` proposed nothing, its
    detail is kept beside `then`'s under `passed`. An exception from either is
    not caught: it is a decider failure and ends the incident in the safe
    state, as a lone decider's would.
    """

    def __init__(self, first: Decider, then: Decider, first_name: str = "first", then_name: str = "then") -> None:
        self.first, self.then = first, then
        self.first_name, self.then_name = first_name, then_name

    def decide(self, observation: str, history: Sequence[Try]) -> Proposal:
        """`first`'s proposal on the first try if it has actions; otherwise `then`'s, with the history."""
        passed: dict[str, Any] = {}
        if not history:
            proposal = self.first.decide(observation, history)
            if proposal.actions:
                return Proposal(proposal.actions, {**proposal.detail, DECIDED_BY: self.first_name})
            passed = {"passed": {DECIDED_BY: self.first_name, **proposal.detail}}
        proposal = self.then.decide(observation, history)
        return Proposal(proposal.actions, {**proposal.detail, DECIDED_BY: self.then_name, **passed})


@dataclass(frozen=True)
class LoopConfig:
    """The loop's limits, windows and settings. WAIT and HOLD come from the environment's pilot: no default.

    `partial` and `early` are the two settings the module docstring describes.
    The sequential test's constants (`p_fail`, `p_ok`, `alpha`, `beta`) and why
    they have these defaults are in `verdict.py`. `settle_s` is how long after
    the act the test starts reading; None is WAIT / 2.
    """

    wait_s: float
    hold_s: float
    deadline_s: float = DEADLINE_S
    max_tries: int = MAX_TRIES
    max_actions: int = MAX_ACTIONS
    verify_s: float = VERIFY_S
    judge_s: float = JUDGE_S
    hold_margin_s: float = HOLD_MARGIN_S
    partial: Literal["whole", "allowed"] = "whole"
    early: bool = True
    settle_s: float | None = None
    p_fail: float = P_FAIL
    p_ok: float = P_OK
    alpha: float = ALPHA
    beta: float = BETA

    @property
    def settle(self) -> float:
        """Seconds after the act before the sequential test reads a second: `settle_s`, or WAIT / 2."""
        return self.wait_s / 2 if self.settle_s is None else self.settle_s


@dataclass
class Outcome:
    """How an incident ended, with every try. `kept` is what is (or may be) still in force at the end."""

    ended: Literal["resolved", "safe state"]
    reason: str
    tries: list[Try] = field(default_factory=list)
    kept: list[Action] = field(default_factory=list)
    safe_undos: list[Applied] = field(default_factory=list)

    @property
    def resolved(self) -> bool:
        """Recovered and held, with the last try's actions kept."""
        return self.ended == "resolved"

    @property
    def closed_as(self) -> str:
        """The outcome the event log closes the incident with."""
        return RESOLVED if self.resolved else f"{HANDED_OVER}: {self.reason}"


class _Stop(Exception):
    """Ends the incident in the safe state with `reason`. Internal to `run_incident`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def encode_action(action: Action) -> JSON:
    """An action as the log stores it. Pure."""
    return {"name": action.name, "args": dict(action.args)}


def decode_action(data: Mapping[str, Any]) -> Action:
    """An action from the log. Pure."""
    return Action(str(data["name"]), dict(data["args"]))


def encode_applied(applied: Applied) -> JSON:
    """What became of an action, as the log stores it. Pure."""
    return {
        "action": encode_action(applied.action),
        "ok": applied.ok,
        "detail": applied.detail,
        "undo": None if applied.undo is None else encode_action(applied.undo),
    }


def decode_applied(data: Mapping[str, Any]) -> Applied:
    """What became of an action, from the log. Pure."""
    undo = data["undo"]
    return Applied(decode_action(data["action"]), bool(data["ok"]), str(data["detail"]), undo and decode_action(undo))


class _Steps:
    """The loop's steps through the journal: each read is safe to redo, each act or undo never is.

    `lost` collects the actions whose effect is unknown: sent, or maybe sent,
    with no result the log could keep. The safe state hands them over as
    possibly in force; nothing here ever sends them again.
    """

    def __init__(self, journal: Journal) -> None:
        self.journal = journal
        self.lost: list[Action] = []

    def read(self, step: str, input: Mapping[str, Any], fn: Any) -> JSON:
        """A step that only reads or waits: run again after a crash."""
        return self.journal.run_step(step, input, fn, redo_unfinished=True)

    def act(self, step: str, env: Environment, signer: Signer, action: Action) -> Applied:
        """Sign and apply one action as one step, written before it is sent; its result is the step's output.

        A step the log already finished returns its recorded result, sending
        nothing. A step the log holds without a result (abandoned, or a result
        that could not be recorded) is never sent again: `_Stop`. An act whose
        result cannot be recorded after it was sent is lost the same way.
        """
        state = self.journal.state
        if step in state.done:
            return decode_applied(state.done[step])
        if step in state.attempts:
            raise _Stop(f"{step}: in the log with no result; an act is never sent twice")
        try:
            out = self.journal.run_step(step, encode_action(action), lambda: encode_applied(_send(env, signer, action)))
        except _LOG_ERRORS:
            raise
        except Exception as exc:  # sent or not, its result could not be kept: its effect is unknown
            self.lost.append(action)
            raise _Stop(f"{step}: {action.label()} has no result the log could keep: {exc}") from exc
        return decode_applied(out)


@dataclass(frozen=True)
class _InForce:
    """An action sent and not yet undone, and the act step that sent it (`try<n>:act:<k>`)."""

    at: str
    applied: Applied


# The start of an action's detail when it never reached the system: nothing to undo, nothing in force.
NOT_SENT = "not signed, not sent"


def _sign(signer: Signer, action: Action) -> str | Applied:
    """The action's credential, or a failed `Applied` when the signer cannot make one: then nothing is sent."""
    try:
        return signer.sign(action)
    except Exception as exc:
        return Applied(action, False, f"{NOT_SENT}: {type(exc).__name__}: {exc}", None)


def _apply(env: Environment, action: Action, credential: str) -> Applied:
    """Apply one signed action; an apply that raises is a failed action that may be in force, with no known undo.

    The request may have reached the system before the failure (a reply cut
    short, an unreadable body), so the record keeps it as possibly in force
    instead of dropping it, and the safe state lists it in `kept`.
    """
    try:
        return env.apply(action, credential)
    except Exception as exc:
        return Applied(action, False, f"apply raised: {type(exc).__name__}: {exc}", None)


def _send(env: Environment, signer: Signer, action: Action) -> Applied:
    """Sign, then apply. A sign failure is a failed `Applied` with nothing sent."""
    credential = _sign(signer, action)
    return credential if isinstance(credential, Applied) else _apply(env, action, credential)


def _sent(applied: Applied) -> bool:
    """Whether the action may have reached the system: everything but a signing failure."""
    return not applied.detail.startswith(NOT_SENT)


def _undo_try(steps: _Steps, env: Environment, signer: Signer, in_force: list[_InForce], count: int) -> list[Applied]:
    """Undo the last `count` actions in force, last first, popping each one undone. Raises `_Stop` if one fails.

    A failed action is undone too when its undo is known: it may have happened.
    An undo that fails stops here and leaves its action in force, so the safe
    state tries it once more, with everything before it.
    """
    done = []
    for _ in range(count):
        held = in_force[-1]
        if held.applied.undo is not None:
            result = steps.act(f"{held.at}:undo", env, signer, held.applied.undo)
            done.append(result)
            if not result.ok:
                raise _Stop(f"undo failed: {held.applied.undo.label()}: {result.detail}")
        in_force.pop()
    return done


def _check_shape(proposal: Proposal, config: LoopConfig) -> tuple[Action, ...]:
    """The decision, if it has the shape the loop accepts. Raises `_Stop` otherwise. Pure.

    The decider validates its own output and retries; this is the loop's own
    boundary check, so a decider that skips it cannot send ten actions. An
    empty proposal is a decider saying it has no fix (a runbook with no rule
    for these signals): the incident is handed over with its reason
    (`NO_PROPOSAL` in the detail), not as a decider failure.
    """
    actions = proposal.actions
    if not actions:
        raise _Stop(f"nothing proposed: {proposal.detail.get(NO_PROPOSAL) or 'the decider has no fix'}")
    if len(actions) > config.max_actions:
        raise _Stop(f"decision has {len(actions)} actions, allowed 1 to {config.max_actions}")
    return actions


def check_decision(policy: Policy, proposed: Sequence[Action], partial: Literal["whole", "allowed"]) -> JSON:
    """The policy's answer as the check step records it: `refused` denies the try; `dropped` drops some actions.

    Public so the injection suite (`wyld3rness.loop.injection`) judges an
    attack's proposals by the very function the loop uses, not a copy of it.

    "whole": any reason refuses the whole decision (`Policy.check`). "allowed":
    each action is judged on its own (`Policy.refusals`); the refused ones are
    dropped by their index, with their reasons, and the try is denied only when
    none is allowed. Each precondition is read once either way.
    """
    if partial == "whole":
        return {"refused": policy.check(proposed)}
    per_action = policy.refusals(proposed)
    reasons = [r for rs in per_action for r in rs]
    if all(per_action):
        return {"refused": reasons}
    return {
        "refused": [],
        "dropped": [i for i, rs in enumerate(per_action) if rs],
        "dropped_reasons": reasons,
    }


def _judge(env: Environment, t_act: float, config: LoopConfig) -> JSON:
    """Wait, verify, hold: the verdict on the actions applied at `t_act`, from the environment's measurement.

    With `config.early`, WAIT passes a second at a time and the sequential test
    reads each new second after the settle time: "failing" ends the step at once
    as not verified. Any other judgement ("recovered" or still undecided) waits
    out WAIT and goes through the fixed rule (`verified`), then HOLD, exactly
    as without the test. So early judging can only undo a try sooner; it can
    never keep a try the fixed rule would undo (a bad second after the test
    said "recovered" still fails `verified`). The result says what the test
    said (`early`) and when, in seconds after the act.
    """
    early, decided_at = "off", None
    if config.early:
        early, decided_at = _sequential_wait(env, t_act, config)
        if early == "failing":
            return {"verdict": "not verified", "recovered_at": None, "early": early, "decided_after_s": decided_at}
    else:
        env.wait(config.wait_s)
    if not verified(judged(env.series(), config.judge_s), env.now(), config.verify_s):
        return {"verdict": "not verified", "recovered_at": None, "early": early, "decided_after_s": decided_at}
    env.wait(config.hold_s + config.hold_margin_s)
    at = recovered_at(judged(env.series(), config.judge_s), t_act, config.wait_s, config.hold_s)
    verdict = "resolved" if at is not None else "did not hold"
    return {"verdict": verdict, "recovered_at": at, "early": early, "decided_after_s": decided_at}


def _sequential_wait(env: Environment, t_act: float, config: LoopConfig) -> tuple[str, float | None]:
    """Let WAIT pass a second at a time, testing each new second; stop early only on "failing".

    Returns the judgement ("failing", "recovered" or "undecided") and when it was
    reached, in seconds after the act. After "recovered" the rest of WAIT still
    passes, so the HOLD rule reads the same windows as without the test. The
    steps are counted as well as timed, so a clock that does not move cannot
    spin here.
    """
    end = t_act + config.wait_s
    judgement: str = "undecided"
    decided: float | None = None
    for _ in range(math.ceil(config.wait_s)):
        left = end - env.now()
        if left <= 0:
            break
        env.wait(min(1.0, left))
        if judgement != "undecided":
            continue
        result, at = sequential_at(
            judged(env.series(), config.judge_s),
            t_act + config.settle,
            config.p_fail,
            config.p_ok,
            config.alpha,
            config.beta,
        )
        if result != "undecided":
            judgement, decided = result, None if at is None else round(at - t_act, 3)
            if result == "failing":
                return judgement, decided
    left = end - env.now()
    if left > 0:
        env.wait(left)
    return judgement, decided


def _decide(steps: _Steps, number: int, decider: Decider, observation: str, history: list[Try]) -> Proposal:
    """The decider's proposal, recorded. Raises `_Stop` for a budget refusal or a decider failure."""

    def ask() -> JSON:
        proposal = decider.decide(observation, list(history))
        return {"actions": [encode_action(a) for a in proposal.actions], "detail": dict(proposal.detail)}

    try:
        out = steps.read(f"try{number}:decide", {}, ask)
    except _LOG_ERRORS:
        raise
    except BudgetExceeded as exc:  # a refusal by the budget, before the call ran
        raise _Stop(f"budget: {exc}") from exc
    except Exception as exc:  # the decider's own failure (invalid after its retries, a timeout, a wrong shape)
        raise _Stop(f"decider failed: {type(exc).__name__}: {exc}") from exc
    return Proposal(tuple(decode_action(a) for a in out["actions"]), out["detail"])


def run_incident(
    env: Environment,
    decider: Decider,
    config: LoopConfig,
    policy: Policy,
    signer: Signer,
    journal: Journal,
    alert: Mapping[str, Any],
) -> Outcome:
    """Run one incident, trying until it is resolved or `config.deadline_s` has passed, every step in `journal`.

    Never raises for the incident's own failures: every one is the safe state.
    An error of the log itself (another writer, a log out of order) is raised:
    nothing could record the safe state, and a restart resumes from the log.
    A journal that already holds part of the incident is resumed (see the
    module docstring); one already closed is replayed, acting on nothing.
    """
    if journal.state.outcome is not None:  # closed before: report it, act on nothing
        return _closed(journal)
    steps = _Steps(journal)
    if journal.state.opened:  # a restart of an incident that did not close
        return _resume_to_safe_state(steps, env, signer, journal)
    journal.open(alert)
    out = Outcome("safe state", "")
    in_force: list[_InForce] = []  # sent and not yet undone, in order
    started = env.now()
    try:
        number = 0
        while True:
            number += 1
            if env.now() - started >= config.deadline_s:
                raise _Stop(f"out of time: {config.deadline_s:g} s and {number - 1} tries, none resolved")
            if number > config.max_tries:
                raise _Stop(f"out of tries: the {config.max_tries}-try backstop, none resolved")
            observation = steps.read(f"try{number}:observe", {}, lambda: {"observation": env.observe()})["observation"]
            proposal = _decide(steps, number, decider, observation, out.tries)
            proposed = _check_shape(proposal, config)
            checked = steps.read(
                f"try{number}:check",
                {"actions": [encode_action(a) for a in proposed]},
                lambda proposed=proposed: check_decision(policy, proposed, config.partial),
            )
            refused, dropped_at = checked["refused"], set(checked.get("dropped", []))
            if refused:
                out.tries.append(
                    Try(number, proposed, (), env.now(), "denied", reasons=tuple(refused), detail=proposal.detail)
                )
                continue
            actions = tuple(a for i, a in enumerate(proposed) if i not in dropped_at)
            dropped = tuple(a for i, a in enumerate(proposed) if i in dropped_at)
            why_dropped = tuple(checked.get("dropped_reasons", []))
            applied: list[Applied] = []
            for k, action in enumerate(actions, start=1):
                result = steps.act(f"try{number}:act:{k}", env, signer, action)
                applied.append(result)
                if _sent(result):
                    in_force.append(_InForce(f"try{number}:act:{k}", result))
                if not result.ok:
                    out.tries.append(
                        Try(
                            number,
                            actions,
                            tuple(applied),
                            env.now(),
                            "action failed",
                            reasons=why_dropped,
                            detail=proposal.detail,
                            dropped=dropped,
                        )
                    )
                    raise _Stop(f"action failed: {action.label()}: {result.detail}")
            # WAIT counts from after the last action, not before the first: a slow apply cannot
            # shorten the recovery window the pilot measured.
            t_act = env.now()
            judged_ = steps.read(f"try{number}:verify", {}, lambda t_act=t_act: _judge(env, t_act, config))
            verdict, at = judged_["verdict"], judged_["recovered_at"]
            if verdict == "resolved":
                out.tries.append(
                    Try(
                        number,
                        actions,
                        tuple(applied),
                        t_act,
                        verdict,
                        at,
                        reasons=why_dropped,
                        detail=proposal.detail,
                        dropped=dropped,
                    )
                )
                out.ended, out.reason = "resolved", f"resolved on try {number}"
                out.kept = [held.applied.action for held in in_force]
                journal.close(out.closed_as)
                return out
            if any(a.undo is None for a in applied):
                out.tries.append(
                    Try(
                        number,
                        actions,
                        tuple(applied),
                        t_act,
                        "no undo",
                        reasons=why_dropped,
                        detail=proposal.detail,
                        dropped=dropped,
                    )
                )
                raise _Stop(f"try {number}: {verdict}, and an action in it has no undo: no retry")
            undone: list[Applied] = []
            try:
                undone = _undo_try(steps, env, signer, in_force, len(applied))
            finally:
                out.tries.append(
                    Try(
                        number,
                        actions,
                        tuple(applied),
                        t_act,
                        verdict,
                        None,
                        tuple(undone),
                        reasons=why_dropped,
                        detail=proposal.detail,
                        dropped=dropped,
                    )
                )
    except _LOG_ERRORS:
        raise
    except _Stop as stop:
        out.reason = stop.reason
    except Exception as exc:  # the environment raised: the state is unknown, so put back what can be
        out.reason = f"environment failed: {type(exc).__name__}: {exc}"
    _safe_state(steps, env, signer, in_force, out)
    journal.close(out.closed_as)
    return out


def _closed(journal: Journal) -> Outcome:
    """The outcome of an incident the log already closed."""
    outcome = journal.state.outcome or ""
    if outcome == RESOLVED:
        return Outcome("resolved", "closed before this run")
    return Outcome("safe state", outcome.removeprefix(f"{HANDED_OVER}: ") or "closed before this run")


def _resume_to_safe_state(steps: _Steps, env: Environment, signer: Signer, journal: Journal) -> Outcome:
    """A restart: abandon every unfinished step, then close from what the log shows.

    A try whose verify recorded "resolved" was judged whole on one clock, so
    the incident closes resolved, keeping its actions. Otherwise everything the
    log shows in force is undone and the incident is handed over; every act or
    undo without a recorded result, from this run or any earlier one, is named
    as possibly in force and never sent again.
    """
    for step in journal.state.unfinished:
        journal.abandon(step, "the run stopped before its result was recorded")
    in_force, lost = _in_force_from_log(journal)
    resolved = [s for s, o in journal.state.done.items() if s.endswith(":verify") and o.get("verdict") == RESOLVED]
    if resolved and not lost:
        out = Outcome("resolved", f"resolved on {resolved[-1].removesuffix(':verify')}, closed after a restart")
        out.kept = [held.applied.action for held in in_force]
        journal.close(out.closed_as)
        return out
    steps.lost.extend(a for a in lost if a not in steps.lost)
    out = Outcome("safe state", "restarted before the incident closed: its tries cannot be judged across a restart")
    _safe_state(steps, env, signer, in_force, out)
    journal.close(out.closed_as)
    return out


def _act_of(undo_step: str) -> str:
    """The act step an undo step undoes: `[safe:]try<n>:act:<k>:undo` gives `try<n>:act:<k>`. Pure."""
    return undo_step.removeprefix("safe:").removesuffix(":undo")


def _in_force_from_log(journal: Journal) -> tuple[list[_InForce], list[Action]]:
    """What the log shows sent and not undone, in order, and the actions whose effect it cannot say. Pure.

    An act with no result may have reached the system; an undo with no result
    may not have: both actions are possibly in force, and neither is sent again.
    """
    state = journal.state
    held: dict[str, Applied] = {}
    lost: list[Action] = []
    for step in state.attempts:
        if ":act:" not in step or step.endswith(":undo"):
            continue
        if step in state.done:
            applied = decode_applied(state.done[step])
            if _sent(applied):
                held[step] = applied
        else:
            lost.append(decode_action(journal.started_input(step)))
    for step in state.attempts:
        if not step.endswith(":undo") or _act_of(step) not in held:
            continue
        if step in state.done and decode_applied(state.done[step]).ok:
            held.pop(_act_of(step))
        elif step not in state.done:  # an undo with no result: whether it happened is unknown
            lost.append(held.pop(_act_of(step)).action)
    return [_InForce(step, applied) for step, applied in held.items()], lost


def _safe_state(steps: _Steps, env: Environment, signer: Signer, in_force: list[_InForce], out: Outcome) -> None:
    """Undo every action still in force that has an undo, last first; record each; keep what could not be undone.

    Every undo is attempted even after one fails or raises: each change left in
    force is one nobody approved for the end state. None is retried here. An
    action whose effect is unknown (`steps.lost`) is kept, never sent again.
    """
    kept: list[Action] = []
    for held in reversed(in_force):
        undo = held.applied.undo
        if undo is None:
            kept.append(held.applied.action)
            continue
        try:
            result = steps.act(f"safe:{held.at}:undo", env, signer, undo)
        except _Stop:  # this undo is in the log with no result: whether it happened is unknown
            kept.append(held.applied.action)
            continue
        out.safe_undos.append(result)
        if not result.ok:
            kept.append(held.applied.action)
    out.kept = kept[::-1] + [a for a in steps.lost if a not in kept]

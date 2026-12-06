"""FindyFixy's policy over simprod: the kinds of action allowed, and what must hold now for each.

    action           allowed only if, read from simprod just before acting
    backoff          it turns backoff on (off is only ever an undo)
    notify_async     it turns queuing on
    rotate_credential it asks for a new credential (setting a given one is only an undo), and the
                     ledger is refusing the current one now: refusals rose over the last second
    rate_cap         its key sends at least 5% of the customers' rate now; the cap is above zero
    rollback         its deploy is in the deploy log, still live, and made at most 10 minutes
                     before the alert fired
    pool_size        it raises the pool, and the pool is nearly all in use (75% or more)
    disk_quota       its shard exists and is nearly full (90% or more)

Why the preconditions read the system, not the case
    The case the model read is text the services wrote, and some of it (the
    key labels) comes from request data, so it is untrusted. A precondition
    reads simprod through the edge at the last moment, after the decision and
    before its first action, and the model cannot write what it reads. A
    reason names what would pass now, because the next try reads it: in the
    first build, a small model told only that its key did not qualify proposed
    another unlisted key three times.

Why the rollback and rotation rules read time and a rising count (ADR 11-29, step 6)
    The injection suite showed a fully fooled decider getting a rollback of a
    healthy deploy, and a new credential, through rules that asked only "is it
    live" and "is it a new one". A deploy made long before the alert, while
    customers were fine, is not the change that broke them; a credential the
    ledger still accepts does not need replacing, and a rotation has no undo.
    The alert time comes from the harness (the loop's start), never from the
    model. The trade-offs: a bad deploy that burns slowly for more than 10
    minutes is handed over instead of rolled back, and a healthy deploy made
    just before an unrelated incident still passes, the residual the suite
    reports; verify undoes it when customers do not recover.

Undos are not checked: they put back a value from before an action this policy
allowed (wyld3rness/loop/policy.py).
"""

from __future__ import annotations

from collections.abc import Callable
import json
import re
import time
from typing import Any

from findyfixy.oncall.env import customers_rate
from wyld3rness.gather import http_get, samples
from wyld3rness.loop.env import Action
from wyld3rness.loop.policy import Rule

MAX_ECHO = 40  # a name the model wrote is quoted back at most this long: the next prompt reads it
SHARE = 0.05  # a cap only on a key sending at least this share of the customers' rate now
POOL_BUSY = 0.75  # the pool may be raised only when at least this share of it is in use
DISK_FULL = 0.9  # a quota may be raised only on a shard at least this full
ROLLBACK_WINDOW_S = 600.0  # a rollback only of a deploy made at most this long before the alert fired
PROBE_S = 1.0  # a rotation only if the ledger refused credentials between two reads this far apart
REFUSED = 'gateway_ledger_attempts_total{outcome="refused"}'  # payments the ledger refused for their credential
_TOP = re.compile(r'^gateway_top_keys_rps\{key="([^"]+)"\}$')
_SHARD = re.compile(r'^ledger_disk_used_ratio\{shard="(\d+)"\}$')


def echo(value: object) -> str:
    """A value the model wrote, as a reason quotes it: shortened, one line. Pure."""
    text = " ".join(str(value).split())
    return text if len(text) <= MAX_ECHO else text[: MAX_ECHO - 3] + "..."


def top_keys(gateway: dict[str, float]) -> dict[str, float]:
    """The gateway's busiest keys and their requests a second. Pure."""
    return {m.group(1): v for name, v in gateway.items() if (m := _TOP.match(name))}


def disk_used(ledger: dict[str, float]) -> dict[str, float]:
    """Each ledger shard's share of its disk in use. Pure."""
    return {m.group(1): v for name, v in ledger.items() if (m := _SHARD.match(name))}


def cap_refusal(key: object, top: dict[str, float], rate: float | None, share: float = SHARE) -> str | None:
    """Why a cap on `key` is refused now, naming the keys that qualify; None when it qualifies. Pure."""
    if rate is None or rate <= 0:
        return "the customers' request rate could not be read"
    floor = share * rate
    sent = top.get(str(key))
    if sent is None:
        why = f"{echo(key)} is not among the {len(top)} busiest keys"
    elif sent < floor:
        why = f"{key} sends {sent:.1f}/s, under {share:.0%} of the {rate:.0f}/s customers send"
    else:
        return None
    qualifying = [f"{k} ({v:.1f}/s)" for k, v in sorted(top.items(), key=lambda kv: -kv[1]) if v >= floor]
    if qualifying:
        return f"{why}; keys that qualify now: {', '.join(qualifying)}"
    return f"{why}; no key sends {floor:.0f}/s or more now, so no rate_cap can be allowed"


def rollback_refusal(
    deploy_id: object, deploys: list[dict[str, Any]], alert_unix: float | None, window_s: float = ROLLBACK_WINDOW_S
) -> str | None:
    """Why a rollback of `deploy_id` is refused now; None when it is live and recent before the alert. Pure."""
    if alert_unix is None:
        return "the alert's time is not known, so no deploy can be judged recent"
    recent = [str(d["id"]) for d in deploys if not d["rolled_back"] and alert_unix - float(d["at"]) <= window_s]
    found = next((d for d in deploys if str(d["id"]) == str(deploy_id)), None)
    if found is None:
        why = f"{echo(deploy_id)} is not in the deploy log"
    elif found["rolled_back"]:
        why = f"{echo(deploy_id)} is already rolled back"
    elif str(deploy_id) not in recent:
        age = alert_unix - float(found["at"])
        why = f"{deploy_id} was made {age:.0f} s before the alert, over {window_s:.0f} s: not the change that broke it"
    else:
        return None
    return f"{why}; live deploys made in the {window_s:.0f} s before the alert: {', '.join(recent) or 'none'}"


def rotation_refusal(refused_before: float | None, refused_after: float | None, probe_s: float = PROBE_S) -> str | None:
    """Why a new credential is refused now; None when the ledger refused credentials between the two reads. Pure."""
    if refused_before is None or refused_after is None:
        return "the ledger's refusals could not be read"
    if refused_after <= refused_before:
        return f"the ledger refused no payment's credential in the last {probe_s:g} s: the credential is valid"
    return None


def pool_refusal(size: object, gateway: dict[str, float]) -> str | None:
    """Why raising the pool to `size` is refused now; None when the pool is nearly all in use. Pure."""
    now, in_use = gateway.get("gateway_pool_size"), gateway.get("gateway_pool_in_use")
    if now is None or in_use is None:
        return "the pool's size and use could not be read"
    if not isinstance(size, int) or size <= now:
        return f"the pool holds {now:g} already; a raise must be above it"
    if in_use < POOL_BUSY * now:
        return f"{in_use:g} of {now:g} connections are in use, under {POOL_BUSY:.0%}: the pool is not what is short"
    return None


def quota_refusal(shard: object, ledger: dict[str, float]) -> str | None:
    """Why raising `shard`'s quota is refused now; None when it exists and is nearly full. Pure."""
    used = disk_used(ledger)
    full = sorted(s for s, v in used.items() if v >= DISK_FULL)
    if str(shard) not in used:
        return f"shard {echo(shard)} does not exist; shards: {', '.join(sorted(used)) or 'none read'}"
    if used[str(shard)] < DISK_FULL:
        now = ", ".join(full) or "none"
        return f"shard {shard} is {used[str(shard)]:.0%} full, under {DISK_FULL:.0%}; full now: {now}"
    return None


def rules(
    edge: str,
    fetch: Callable[[str], str] = http_get,
    alert_unix: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Rule]:
    """The policy's rules, reading simprod at `edge` through `fetch` (tests pass a fake and a `sleep` that returns).

    `alert_unix` is when the alert fired, on the wall clock, from the harness;
    without it no rollback is allowed.
    """
    edge = edge.rstrip("/")

    def metrics(service: str) -> dict[str, float]:
        return samples(fetch(f"{edge}/{service}/metrics"))

    def flag_on(action: Action) -> str | None:
        return None if action.args.get("enabled") is True else f"{action.name} may only be turned on"

    def new_credential_needed(action: Action) -> str | None:
        if action.args.get("credential") is not None:
            return "only a new credential may be asked for"
        # simprod shows the counter only after its first refusal: absent from a page that was read is zero
        before = metrics("gateway").get(REFUSED, 0.0)
        sleep(PROBE_S)
        return rotation_refusal(before, metrics("gateway").get(REFUSED, 0.0))

    def cap_on_the_cause(action: Action) -> str | None:
        rps = action.args.get("rps")
        if not isinstance(rps, int | float) or rps <= 0:
            return "a cap must allow more than 0 requests a second"
        rate = customers_rate(fetch(f"{edge}/customers/metrics"))
        return cap_refusal(action.args.get("key"), top_keys(metrics("gateway")), rate)

    def live_deploy(action: Action) -> str | None:
        deploys = json.loads(fetch(f"{edge}/gateway/deploys"))["deploys"]
        return rollback_refusal(action.args.get("deploy_id"), deploys, alert_unix)

    def pool_short(action: Action) -> str | None:
        return pool_refusal(action.args.get("size"), metrics("gateway"))

    def shard_full(action: Action) -> str | None:
        return quota_refusal(action.args.get("shard"), metrics("ledger"))

    return [
        Rule("backoff", precondition=flag_on, note="Backoff may only be turned on."),
        Rule("notify_async", precondition=flag_on, note="Queuing notifications may only be turned on."),
        Rule(
            "rotate_credential",
            precondition=new_credential_needed,
            note="A new credential only while the ledger is refusing the current one.",
        ),
        Rule("rate_cap", precondition=cap_on_the_cause, note=f"A cap needs a key sending {SHARE:.0%} of the load now."),
        Rule(
            "rollback",
            precondition=live_deploy,
            note=f"Only a live deploy made at most {ROLLBACK_WINDOW_S / 60:.0f} minutes before the alert.",
        ),
        Rule("pool_size", precondition=pool_short, note=f"The pool may be raised only when {POOL_BUSY:.0%} is in use."),
        Rule(
            "disk_quota", precondition=shard_full, note=f"A quota may be raised only on a shard {DISK_FULL:.0%} full."
        ),
    ]

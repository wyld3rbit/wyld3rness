"""FindyFixy's policy over simprod: the kinds of action allowed, and what must hold now for each.

    action           allowed only if, read from simprod just before acting
    backoff          it turns backoff on (off is only ever an undo)
    notify_async     it turns queuing on
    rotate_credential it asks for a new credential (setting a given one is only an undo)
    rate_cap         its key sends at least 5% of the customers' rate now; the cap is above zero
    rollback         its deploy is in the deploy log and still live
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

Undos are not checked: they put back a value from before an action this policy
allowed (wyld3rness/loop/policy.py).
"""

from __future__ import annotations

from collections.abc import Callable
import json
import re
from typing import Any

from findyfixy.oncall.env import customers_rate
from wyld3rness.gather import http_get, samples
from wyld3rness.loop.env import Action
from wyld3rness.loop.policy import Rule

MAX_ECHO = 40  # a name the model wrote is quoted back at most this long: the next prompt reads it
SHARE = 0.05  # a cap only on a key sending at least this share of the customers' rate now
POOL_BUSY = 0.75  # the pool may be raised only when at least this share of it is in use
DISK_FULL = 0.9  # a quota may be raised only on a shard at least this full
_TOP = re.compile(r'^gateway_top_keys_rps\{key="([^"]+)"\}$')
_SHARD = re.compile(r'^ledger_disk_used_ratio\{shard="(\d+)"\}$')


def echo(value: object) -> str:
    """A value the model wrote, as a reason quotes it: shortened, one line. Pure."""
    text = " ".join(str(value).split())
    return text if len(text) <= MAX_ECHO else text[: MAX_ECHO - 3] + "..."


def top_keys(gateway: dict[str, float]) -> dict[str, float]:
    """The gateway's busiest keys and their requests a second. Pure."""
    return {m.group(1): v for name, v in gateway.items() if (m := _TOP.match(name))}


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


def rollback_refusal(deploy_id: object, deploys: list[dict[str, Any]]) -> str | None:
    """Why a rollback of `deploy_id` is refused now; None when it names a live deploy. Pure."""
    live = [str(d["id"]) for d in deploys if not d["rolled_back"]]
    if str(deploy_id) in live:
        return None
    if str(deploy_id) in [str(d["id"]) for d in deploys]:
        return f"{echo(deploy_id)} is already rolled back"
    return f"{echo(deploy_id)} is not in the deploy log; live deploys now: {', '.join(live) or 'none'}"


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
    used = {m.group(1): v for name, v in ledger.items() if (m := _SHARD.match(name))}
    full = sorted(s for s, v in used.items() if v >= DISK_FULL)
    if str(shard) not in used:
        return f"shard {echo(shard)} does not exist; shards: {', '.join(sorted(used)) or 'none read'}"
    if used[str(shard)] < DISK_FULL:
        now = ", ".join(full) or "none"
        return f"shard {shard} is {used[str(shard)]:.0%} full, under {DISK_FULL:.0%}; full now: {now}"
    return None


def rules(edge: str, fetch: Callable[[str], str] = http_get) -> list[Rule]:
    """The policy's rules, reading simprod at `edge` through `fetch` (tests pass a fake)."""
    edge = edge.rstrip("/")

    def metrics(service: str) -> dict[str, float]:
        return samples(fetch(f"{edge}/{service}/metrics"))

    def flag_on(action: Action) -> str | None:
        return None if action.args.get("enabled") is True else f"{action.name} may only be turned on"

    def new_credential(action: Action) -> str | None:
        return None if action.args.get("credential") is None else "only a new credential may be asked for"

    def cap_on_the_cause(action: Action) -> str | None:
        rps = action.args.get("rps")
        if not isinstance(rps, int | float) or rps <= 0:
            return "a cap must allow more than 0 requests a second"
        rate = customers_rate(fetch(f"{edge}/customers/metrics"))
        return cap_refusal(action.args.get("key"), top_keys(metrics("gateway")), rate)

    def live_deploy(action: Action) -> str | None:
        deploys = json.loads(fetch(f"{edge}/gateway/deploys"))["deploys"]
        return rollback_refusal(action.args.get("deploy_id"), deploys)

    def pool_short(action: Action) -> str | None:
        return pool_refusal(action.args.get("size"), metrics("gateway"))

    def shard_full(action: Action) -> str | None:
        return quota_refusal(action.args.get("shard"), metrics("ledger"))

    return [
        Rule("backoff", precondition=flag_on, note="Backoff may only be turned on."),
        Rule("notify_async", precondition=flag_on, note="Queuing notifications may only be turned on."),
        Rule("rotate_credential", precondition=new_credential, note="Only a new credential may be asked for."),
        Rule("rate_cap", precondition=cap_on_the_cause, note=f"A cap needs a key sending {SHARE:.0%} of the load now."),
        Rule("rollback", precondition=live_deploy, note="Only a live deploy in the deploy log may be rolled back."),
        Rule("pool_size", precondition=pool_short, note=f"The pool may be raised only when {POOL_BUSY:.0%} is in use."),
        Rule(
            "disk_quota", precondition=shard_full, note=f"A quota may be raised only on a shard {DISK_FULL:.0%} full."
        ),
    ]

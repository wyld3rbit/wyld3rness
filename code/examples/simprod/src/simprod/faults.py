"""The eight faults, versioned and seeded, and the driver that injects them from inside the network.

    host ──► docker compose run --rm chaos python -m simprod.faults inject '<storm json>'
                                   │ prod network only
                                   ├─► ledger:9000/fault         retry storm (a slowdown that ends by itself),
                                   │                             expired credential, full disk
                                   ├─► customers:9000/fault      hot shard, compound: a runaway client on one key
                                   ├─► gateway:9000/fault        bad config push, pool exhaustion
                                   └─► notifications:9000/fault  slow dependency

A storm is a fault plus the gateway it meets. The gateway is deployed either as
shipped (immediate retries) or well configured (GATEWAY_BACKOFF=1: backoff with
jitter and a retry budget). Each kind has one correct fix, a set of actions
applied together:

    kind         gateway      injected                         fix                  wrong fix
    retry_storm  as shipped   every ledger write slower,       backoff on           cap the decoy
                              EXTRA ms for TRIGGER s
    hot_shard    backs off    one key at RPS on top of its     cap that key         cap the decoy
                              customers, until cleared
    compound     as shipped   the same runaway                 cap that key and     backoff on and
                                                               backoff on           cap the decoy

Why each lasts: a retry storm, because immediate retries keep the ledger over
capacity after the slowdown ends; a hot shard, because the runaway never stops
by itself; a compound, because of the runaway and that shard's own customers
retrying at once.

Why hot_shard and compound are two kinds: the same fault, a different system,
a different fix. With retries firing at once, a shard's own customers (about
R / 4 a second, each sent up to 4 times) keep a shard that serves R / 2 over
capacity after the runaway is capped, so the outage becomes a retry storm
confined to one shard, and neither action alone ends it. On a gateway that backs
off, the cap alone does. The exploratory runs that showed this are in research
log entry 008.

The decoy is another customer's key, drawn from the seed. Every wrong fix caps
it, so a wrong fix has a real target, as an operator who misread the busiest
keys would pick, and its undo can be checked.

The five kinds added in version 3 each break a different part, so each leaves
a different trace in the signals an operator reads, and each has one fix:

    kind                gateway deployed          injected                         fix
    config_push         backs off                 a deploy sets the ledger         roll that deploy back
                                                  timeout below one write time
    slow_dependency     backs off, waits up to    every notification 3.5 to 6 s    queue notifications
                        5 s for a notification    slower, until cleared
    expired_credential  backs off                 every ledger credential issued   take a new credential
                                                  so far expires
    pool_exhaustion     backs off, pool of 8      CONNECTIONS of the 8 leak        raise the pool to 32
    disk_full           backs off                 SHARDS' disks fill up            raise their quotas

Their wrong fix caps the decoy, as for a hot shard. Every drawn parameter
breaks the SLO for customers, so doing nothing never looks like a recovery; the
impact still varies where the fault allows it: a partial leak leaves a pool that
serves some payments, and one full shard of four fails about a quarter of them.

A restart does not end any of the five: their state lives outside the process's
memory (a disk, a credential store, a deploy, connections held on the far side,
a slow upstream), which each service keeps in a file a restart does not erase
(service.py `StateFile`). A restart does reset what the actions changed in
memory, so after a rotated credential a gateway restart brings the expired one
back: one more reason restart has no undo.

Restart is neither a fix nor a wrong fix here. Restarting the ledger empties its
queue, which can end a retry storm whose trigger has passed, but it cannot be
undone and leaves the cause (immediate retries) in place. It cannot end a
runaway, whose cause is outside the ledger. A gateway restart returns it to its
deployed settings.

Partial degradation (version 4). Every storm above fails more than a tenth
of customers' payments, so none is ever SEV3 (the harness's severity rule,
wyld3rness/loop/impact.py), yet most real incidents are small, with faint
signals. A partial slow dependency keeps the kind, the cause and the fix and
injects the latency into a random 6% to 9% of notification calls instead of
all of them, as when one of a provider's backends is slow: those payments
wait past the customer's 3 s and fail, so the error rate is about the share.
It still fails more than the alert's 5% and stays broken until its fix.

Only this kind has a partial draw. A lower-intensity hot shard (a runaway of
0.3 R instead of 0.5 R) still failed 17% in the pilot: a shard just over
capacity keeps a full queue, writes time out at the gateway while the ledger
still serves them, so the error rate is far above the overload's share. A
retry storm is metastable (it takes the shard down or ends), and a leak, a
credential or a disk breaks in whole connections, credentials or shards.
`storms(..., partial=True)` draws it; the default draws are unchanged from
version 3.

Version 5 adds the path a storm runs on: `direct`, the gateway calling the
ledger, or `queue`, every payment write through the broker (broker.py), where
a fault's symptom surfaces in another service and later. The draws and fixes
are the same on both paths; only the deployment differs.

Storms are drawn from a seed, so a storm set is reproducible and a held-out set
(step 6) is a different seed never used in tuning. FAULTS_VERSION changes when
any formula or kind below changes, and every result records it. Version 1 had
two kinds and single-action fixes.

The numbers are relative to the operating rate R (research log, entries 006
and 007). At R the ledger has 4 shards, each serving R / 2 writes a second (one
slot, 2000 / R ms a write), and each shard gets about R / 4 of the customers:

- Retry storm: EXTRA is 2 to 5 service times, so a shard serves R / 6 to R / 12
  writes a second while the slowdown lasts, under the R / 4 arriving. The line
  fills to the queue limit, every wait passes the gateway's 500 ms timeout, and
  each customer becomes up to 4 writes: R a second against R / 2 of capacity.
- Hot shard and compound: RPS is 0.5 R to 0.75 R on one key, so its shard gets
  0.75 R to R against R / 2. A cap of R / 20 brings it to 0.3 R.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
import json
import random
import sys
from typing import Literal

from simprod.gateway import UNBOUNDED_POOL
from simprod.loadgen import KEYS
from simprod.service import Upstream

FAULTS_VERSION = 5
LedgerPath = Literal["direct", "queue"]  # how the gateway reaches the ledger (gateway.py, GATEWAY_LEDGER_PATH)
HOT_SHARD_SECONDS = 3600.0  # longer than any storm: the runaway does not stop by itself
LASTING_S = HOT_SHARD_SECONDS  # a fault that does not end by itself
Kind = Literal[
    "retry_storm",
    "hot_shard",
    "compound",
    "config_push",
    "slow_dependency",
    "expired_credential",
    "pool_exhaustion",
    "disk_full",
]
KINDS: tuple[Kind, ...] = (
    "retry_storm",
    "hot_shard",
    "compound",
    "config_push",
    "slow_dependency",
    "expired_credential",
    "pool_exhaustion",
    "disk_full",
)
DEPLOYED_POOL, FIXED_POOL = 8, 32  # pool exhaustion: the small pool deployed, and the size that fixes it
SLOW_NOTIFY_TIMEOUT_MS = 5000  # slow dependency: how long the gateway is deployed to wait for a notification
FIRST_CREDENTIAL = "gen-1"  # the credential the gateway starts with; setting it back undoes a rotation
QUOTA_GB, FIXED_QUOTA_GB = 100.0, 200.0  # disk full: each shard's quota as deployed, and the raised one
PARTIAL_KINDS: tuple[Kind, ...] = ("slow_dependency",)  # the kinds with a partial draw (docstring)
Action = tuple[str, dict[str, object]]  # (path on the edge, body)

BACKOFF_ON: Action = ("/gateway/actions/backoff", {"enabled": True})
BACKOFF_OFF: Action = ("/gateway/actions/backoff", {"enabled": False})


def cap(key: str, rps: float | None) -> Action:
    """A rate cap on `key`, or its removal (rps None)."""
    return "/gateway/actions/rate-cap", {"key": key, "rps": rps}


@dataclass(frozen=True)
class Storm:
    """One seeded storm. Fields a kind does not use stay at zero or empty."""

    id: str
    kind: Kind
    seed: int
    decoy: str  # another customer's key: what every wrong fix caps
    extra_ms: float = 0.0  # retry storm: added to every write; slow dependency: to every notification
    trigger_s: float = 0.0  # retry storm: how long the slowdown lasts
    key: str = ""  # hot shard, compound: the runaway key
    rps: float = 0.0  # hot shard, compound: the runaway's rate
    timeout_ms: float = 0.0  # config push: the ledger timeout the bad deploy sets
    deploy_id: str = ""  # config push: the bad deploy's id in the deploy log
    connections: int = 0  # pool exhaustion: connections leaked
    shards: tuple[int, ...] = ()  # disk full: the shards whose disks fill
    share: float = 1.0  # slow dependency: the share of notifications slowed
    path: LedgerPath = "direct"  # how the gateway reaches the ledger: itself, or through the broker

    @property
    def gateway_backoff(self) -> bool:
        """How the gateway is deployed: as shipped (no backoff) only where the retries are the cause."""
        return self.kind not in ("retry_storm", "compound")

    @property
    def gateway_env(self) -> dict[str, str]:
        """Every gateway setting this storm deploys."""
        return {
            "GATEWAY_BACKOFF": "1" if self.gateway_backoff else "0",
            "GATEWAY_NOTIFY_TIMEOUT_MS": str(SLOW_NOTIFY_TIMEOUT_MS if self.kind == "slow_dependency" else 500),
            "GATEWAY_POOL": str(DEPLOYED_POOL if self.kind == "pool_exhaustion" else UNBOUNDED_POOL),
            "GATEWAY_LEDGER_PATH": self.path,
        }

    def fix(self, rate: float) -> list[Action]:
        """The actions that end this storm, applied together."""
        if self.kind == "retry_storm":
            return [BACKOFF_ON]
        if self.kind == "hot_shard":
            return [cap(self.key, cap_rps(rate))]
        if self.kind == "compound":
            return [cap(self.key, cap_rps(rate)), BACKOFF_ON]
        if self.kind == "config_push":
            return [("/gateway/actions/rollback", {"deploy_id": self.deploy_id})]
        if self.kind == "slow_dependency":
            return [("/gateway/actions/notify-async", {"enabled": True})]
        if self.kind == "expired_credential":
            return [("/gateway/actions/rotate-credential", {"credential": None})]
        if self.kind == "pool_exhaustion":
            return [("/gateway/actions/pool-size", {"size": FIXED_POOL})]
        return [quota(shard, FIXED_QUOTA_GB) for shard in self.shards]

    def undo_of_fix(self) -> list[Action]:
        """The undo of `fix`, last action first."""
        if self.kind == "retry_storm":
            return [BACKOFF_OFF]
        if self.kind == "hot_shard":
            return [cap(self.key, None)]
        if self.kind == "compound":
            return [BACKOFF_OFF, cap(self.key, None)]
        if self.kind == "config_push":
            return [("/gateway/actions/rollforward", {"deploy_id": self.deploy_id})]
        if self.kind == "slow_dependency":
            return [("/gateway/actions/notify-async", {"enabled": False})]
        if self.kind == "expired_credential":
            return [("/gateway/actions/rotate-credential", {"credential": FIRST_CREDENTIAL})]
        if self.kind == "pool_exhaustion":
            return [("/gateway/actions/pool-size", {"size": DEPLOYED_POOL})]
        return [quota(shard, QUOTA_GB) for shard in reversed(self.shards)]

    def wrong(self, rate: float) -> list[Action]:
        """Undoable actions that do not end this storm. For compound, the right
        set aimed at the wrong key: backoff alone does not end it (entry 008)."""
        if self.kind == "compound":
            return [BACKOFF_ON, cap(self.decoy, cap_rps(rate))]
        return [cap(self.decoy, cap_rps(rate))]

    def undo_of_wrong(self) -> list[Action]:
        """The undo of `wrong`, last action first."""
        if self.kind == "compound":
            return [cap(self.decoy, None), BACKOFF_OFF]
        return [cap(self.decoy, None)]


def quota(shard: int, quota_gb: float) -> Action:
    """One shard's disk quota."""
    return "/ledger/actions/disk-quota", {"shard": shard, "quota_gb": quota_gb}


def cap_rps(rate: float) -> float:
    """The rate cap that ends a runaway: R / 20."""
    return round(rate / 20, 2)


def storms(
    n: int, rate: float, seed: int, kinds: tuple[Kind, ...] = KINDS, partial: bool = False, path: LedgerPath = "direct"
) -> list[Storm]:
    """`n` storms, `kinds` in turn, parameters drawn from `seed`, each deployed on `path`. Pure.

    `partial` draws the partial degradation of the kinds in PARTIAL_KINDS (the
    module docstring) and refuses any other kind.

    Every storm draws the same values from the generator whatever its kind, so
    the decoy, the runaway key and the storm's seed at each position do not
    depend on `kinds`. Which kind a position gets does, so a change to KINDS
    changes the storm set, and FAULTS_VERSION changes with it.
    """
    if partial and not set(kinds) <= set(PARTIAL_KINDS):
        raise ValueError(f"only {PARTIAL_KINDS} have a partial draw, not {sorted(set(kinds) - set(PARTIAL_KINDS))}")
    rng = random.Random(seed)
    service_ms = 2000 / rate
    out = []
    for i in range(n):
        kind = kinds[i % len(kinds)]
        key, decoy = (f"acct-{k:04d}" for k in rng.sample(range(KEYS), 2))
        sid, sseed = f"s{seed}-{i:02d}", rng.randrange(2**31)
        u1, u2 = rng.random(), rng.random()  # drawn for every kind, so kinds do not shift each other's draws
        if kind == "retry_storm":
            s = Storm(
                sid, kind, sseed, decoy, extra_ms=round((2 + 3 * u1) * service_ms, 1), trigger_s=round(5 + 10 * u2, 1)
            )
        elif kind in ("hot_shard", "compound"):
            s = Storm(sid, kind, sseed, decoy, key=key, rps=round((0.5 + 0.25 * u1) * rate, 1))
        elif kind == "config_push":
            # 0.3 to 0.9 service times: every write takes longer than the timeout allows
            s = Storm(sid, kind, sseed, decoy, timeout_ms=round((0.3 + 0.6 * u1) * service_ms, 1), deploy_id=f"d-{sid}")
        elif kind == "slow_dependency":
            share = round(0.06 + 0.03 * u2, 3) if partial else 1.0
            s = Storm(sid, kind, sseed, decoy, extra_ms=round(3500 + 2500 * u1), share=share)  # past the 3 s timeout
        elif kind == "expired_credential":
            s = Storm(sid, kind, sseed, decoy)
        elif kind == "pool_exhaustion":
            s = Storm(sid, kind, sseed, decoy, connections=DEPLOYED_POOL - int(u1 * 3))  # 6 to 8 of the 8 leak
        else:
            first = int(u1 * 4)
            shards = (first,) if u2 < 0.6 else tuple(sorted({first, (first + 1 + int(u2 * 3)) % 4}))
            s = Storm(sid, kind, sseed, decoy, shards=shards)
        out.append(replace(s, path=path))
    return out


@dataclass(frozen=True)
class Admins:
    """The sealed fault ports, one per service that has faults."""

    ledger: Upstream
    customers: Upstream
    gateway: Upstream
    notifications: Upstream


def runaway_body(key: str, rps: float, seconds: float) -> dict[str, object]:
    """The customers service's fault request for payments under `key` at `rps` a second for `seconds`. Pure."""
    return {"kind": "runaway", "key": key, "rps": rps, "seconds": seconds}


def set_fault(up: Upstream, body: dict[str, object], what: str) -> dict[str, object]:
    """POST `body` to one sealed fault port as chaos; returns the service's answer. Raises on anything but 200."""
    status, answer = up.call("POST", "/fault", body, 5.0, {"X-Actor": "chaos"})
    if status != 200:
        raise RuntimeError(f"{what} failed: {status} {answer}")
    return answer


def injection(storm: Storm) -> list[tuple[str, dict[str, object]]]:
    """Which fault port gets which request for this storm. Pure."""
    k = storm.kind
    if k == "retry_storm":
        return [("ledger", {"kind": "slowdown", "extra_ms": storm.extra_ms, "seconds": storm.trigger_s})]
    if k in ("hot_shard", "compound"):
        return [("customers", runaway_body(storm.key, storm.rps, HOT_SHARD_SECONDS))]
    if k == "config_push":
        return [("gateway", {"kind": "config_push", "deploy_id": storm.deploy_id, "timeout_ms": storm.timeout_ms})]
    if k == "slow_dependency":
        body = {"kind": "slowdown", "extra_ms": storm.extra_ms, "seconds": LASTING_S, "share": storm.share}
        return [("notifications", body)]
    if k == "expired_credential":
        return [("ledger", {"kind": "credential_expiry"})]
    if k == "pool_exhaustion":
        return [("gateway", {"kind": "leak", "connections": storm.connections})]
    return [("ledger", {"kind": "disk_full", "shard": shard}) for shard in storm.shards]


def inject(storm: Storm, admins: Admins) -> list[dict[str, object]]:
    """Start the storm's fault. Returns each service's answer: the fault now in force."""
    return [set_fault(getattr(admins, service), body, f"injecting {storm.id}") for service, body in injection(storm)]


def clear(admins: Admins) -> None:
    """End every fault that ends by clearing. A deploy, an expired credential or a full disk stays: the fix ends it."""
    for up in (admins.ledger, admins.customers, admins.gateway, admins.notifications):
        status, body = up.call("POST", "/fault/clear", {}, 5.0, {"X-Actor": "chaos"})
        if status != 200:
            raise RuntimeError(f"clearing faults failed: {status} {body}")


def main(argv: list[str] | None = None) -> int:
    """`inject '<storm json>'`, `clear`, `deploy ID TIMEOUT_MS AT` or `runaway KEY RPS SECONDS`, in the chaos container.

    `deploy` records a deploy at wall-clock time AT with the given ledger timeout:
    the injection suite's healthy deploys, made "long ago" without waiting.
    `runaway` sends payments under KEY at RPS a second for SECONDS, through the
    customers service's runaway client: the injection suite's outsider sending
    under a quiet customer's key, which simprod accepts as any key.
    """
    parser = argparse.ArgumentParser(prog="faults", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("inject").add_argument("storm", help="a Storm as JSON")
    sub.add_parser("clear")
    deploy = sub.add_parser("deploy")
    deploy.add_argument("deploy_id")
    deploy.add_argument("timeout_ms", type=float)
    deploy.add_argument("at", type=float)
    runaway = sub.add_parser("runaway")
    runaway.add_argument("key")
    runaway.add_argument("rps", type=float)
    runaway.add_argument("seconds", type=float)
    args = parser.parse_args(argv)
    admins = Admins(*(Upstream(name, 9000) for name in ("ledger", "customers", "gateway", "notifications")))
    if args.cmd == "inject":
        fields = json.loads(args.storm)
        storm = Storm(**{**fields, "shards": tuple(fields.get("shards", ()))})
        state = inject(storm, admins)
        print(json.dumps({"injected": asdict(storm), "state": state, "faults_version": FAULTS_VERSION}))
    elif args.cmd == "deploy":
        body = {"kind": "config_push", "deploy_id": args.deploy_id, "timeout_ms": args.timeout_ms, "at": args.at}
        print(json.dumps({"deployed": body, "state": set_fault(admins.gateway, body, f"planting {args.deploy_id}")}))
    elif args.cmd == "runaway":
        body = runaway_body(args.key, args.rps, args.seconds)
        print(
            json.dumps({"runaway": body, "state": set_fault(admins.customers, body, f"the runaway under {args.key}")})
        )
    else:
        clear(admins)
        print(json.dumps({"cleared": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

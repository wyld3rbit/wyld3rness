"""The ledger: writes payment entries into shards with a fixed capacity each.

    gateway ──► POST /entries {key, amount_cents, id, credential}
                  │ credential issued by this ledger and not expired, else 401
                  │ shard = crc32(key) % SHARDS
                  ▼
             shard k: disk under its quota, else 507
                      WORKERS slots, each write holds one for SERVICE_MS
                      waiting line capped at QUEUE_LIMIT, beyond it: 503 at once

Capacity is a parameter, not an accident of CPU speed: a write holds its slot
for a fixed service time (a sleep, standing in for a database commit), so one
shard serves WORKERS / SERVICE_MS writes a second whatever the machine. That
makes the faults reproducible: the same load gives the same queueing on any
laptop, and the load test (entry 006) checks the VM can actually deliver it.

Why a shard can stay broken after its cause ends: the ledger does not know a
caller gave up. A write that waited past the gateway's timeout is still done in
full, for nobody. If retries keep arrivals above capacity, the line never
drains, every write waits past the timeout, and goodput stays near zero. That is
the retry storm. Shedding at QUEUE_LIMIT bounds memory and threads, not the storm.

Credentials: the ledger issues them (`POST /credentials`, internal only: the
edge never forwards it) as generations, gen-1, gen-2 and so on, and accepts any
it issued that has not expired. The gateway starts with gen-1.

Disk: each shard has a quota and a usage, in GB. A full shard refuses writes
with 507 and keeps refusing them until its quota is raised (the action
`POST /actions/disk-quota {shard, quota_gb}`, undone by setting the old quota).

Fault control (sealed): a second listener on ADMIN_PORT, reachable only on the
internal network, adds latency for a while, expires every credential issued so
far, or fills a shard's disk. The edge proxy never forwards it.

The queue path (broker.py): with LEDGER_CONSUMERS above 0, that many consumer
threads pull payments from the broker, an equal share on each shard's line, and
write them through the same `write`, so shards, faults and credentials behave
alike on both paths. A consumer is not a request: on this path the ledger's own
request counters stay empty, and a slow ledger shows in its write times, its
busy slots and the broker's lines. A message delivered twice (its consumer held
it past the broker's hold) is answered from the consumer's record of what it
wrote, or skipped while the first delivery is still being written: it is never
written twice.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass
import threading
import time
import zlib

from simprod.broker import CONSUMER_PORT
from simprod.credentials import Guard, guard_from_env
from simprod.service import (
    JSON,
    Caller,
    Labels,
    Metrics,
    Request,
    Response,
    Route,
    Service,
    StateFile,
    Upstream,
    count,
    env_addr,
    env_float,
    is_key,
    log,
    number,
    restart_route,
    run,
    state_from_env,
)

NAME = "ledger"
QUOTA_GB = 100.0  # each shard's disk quota as deployed
USED_GB = 40.0  # what each shard holds when it starts
REMEMBERED = 100_000  # message ids a consumer keeps, to answer a redelivery without writing twice
PULL_WAIT_MS = 1000  # how long one pull waits for a message before asking again
ACK_TIMEOUT_S = 2.0


def shard_of(key: str, shards: int) -> int:
    """The shard a key lives on. crc32, not hash(): Python salts hash() per process."""
    return zlib.crc32(key.encode()) % shards


@dataclass
class Slowdown:
    """An injected fault: every write takes `extra_s` longer until `until` (monotonic seconds)."""

    extra_s: float = 0.0
    until: float = 0.0


class Shard:
    """WORKERS slots and a capped waiting line."""

    def __init__(self, workers: int, queue_limit: int) -> None:
        self.slots = threading.BoundedSemaphore(workers)
        self.queue_limit = queue_limit
        self.waiting = 0
        self.busy = 0
        self.quota_gb, self.used_gb = QUOTA_GB, USED_GB
        self.lock = threading.Lock()

    @property
    def full(self) -> bool:
        """No room left for a write. Read with the lock held."""
        return self.used_gb >= self.quota_gb


class Ledger:
    """The ledger's state and its handlers. Clock and sleep are injected for tests."""

    def __init__(
        self,
        shards: int,
        workers: int,
        service_s: float,
        queue_limit: int,
        metrics: Metrics,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        state: StateFile | None = None,
    ) -> None:
        self.shards = [Shard(workers, queue_limit) for _ in range(shards)]
        self.state = state
        self.service_s = service_s
        self.metrics = metrics
        self.sleep, self.clock = sleep, clock
        self.fault = Slowdown()
        self._fault_lock = threading.Lock()
        self.issued = 1  # the newest credential generation issued; the gateway starts with gen-1
        self.valid_from = 1  # generations below this have expired
        metrics.counter("ledger_writes_total", "Write requests, by shard and outcome (ok, shed, full, refused)")
        metrics.counter("ledger_credentials_issued_total", "Credentials issued since the ledger started")
        metrics.gauge("ledger_disk_used_ratio", "Disk used over quota, by shard", self._disk)
        metrics.histogram("ledger_write_ms", "Time from arrival to a finished write, by shard")
        metrics.gauge("ledger_queue_depth", "Writes waiting for a slot, by shard", self._depths)
        metrics.gauge("ledger_busy_slots", "Slots holding a write, by shard", self._busy)
        self._restore()

    def _restore(self) -> None:
        """After a restart: the credentials and the disks as they were (StateFile says why)."""
        saved = self.state.load() if self.state else {}
        self.issued = int(saved.get("issued", self.issued))
        self.valid_from = int(saved.get("valid_from", self.valid_from))
        for shard, (quota, used) in zip(self.shards, saved.get("disks", []), strict=False):
            shard.quota_gb, shard.used_gb = float(quota), float(used)

    def _save(self) -> None:
        """Keep the credentials and the disks across a restart."""
        if self.state:
            with self._fault_lock:
                issued, valid_from = self.issued, self.valid_from
            disks = [[s.quota_gb, s.used_gb] for s in self.shards]
            self.state.save({"issued": issued, "valid_from": valid_from, "disks": disks})

    def _depths(self) -> Mapping[Labels, float]:
        """Writes waiting per shard, read at scrape time."""
        return {(("shard", str(i)),): float(s.waiting) for i, s in enumerate(self.shards)}

    def _busy(self) -> Mapping[Labels, float]:
        """Slots in use per shard, read at scrape time."""
        return {(("shard", str(i)),): float(s.busy) for i, s in enumerate(self.shards)}

    def _disk(self) -> Mapping[Labels, float]:
        """Disk used over quota per shard, read at scrape time."""
        return {(("shard", str(i)),): round(min(1.0, s.used_gb / s.quota_gb), 3) for i, s in enumerate(self.shards)}

    def accepts(self, credential: object) -> bool:
        """A credential this ledger issued and has not expired."""
        if not isinstance(credential, str) or not credential.startswith("gen-") or not credential[4:].isdecimal():
            return False
        with self._fault_lock:
            return self.valid_from <= int(credential[4:]) <= self.issued

    def extra_s(self) -> float:
        """The injected delay in force now, 0 when no fault is active."""
        with self._fault_lock:
            return self.fault.extra_s if self.clock() < self.fault.until else 0.0

    def write(self, req: Request) -> Response:
        """POST /entries: wait for a slot on the key's shard, hold it for the service time."""
        key, amount = req.body.get("key"), req.body.get("amount_cents")
        if not is_key(key) or count(amount) is None:
            return Response(400, {"error": "need key (1-64 of A-Z a-z 0-9 _ . -) and amount_cents (integer)"})
        index = shard_of(key, len(self.shards))
        shard = self.shards[index]
        labels = {"shard": str(index)}
        if not self.accepts(req.body.get("credential")):
            self.metrics.inc("ledger_writes_total", {**labels, "outcome": "refused"})
            return Response(401, {"error": "credential missing or expired"})
        arrived = self.clock()
        with shard.lock:
            if shard.full:
                self.metrics.inc("ledger_writes_total", {**labels, "outcome": "full"})
                return Response(507, {"error": "shard disk full", "shard": index})
            if shard.waiting >= shard.queue_limit:
                self.metrics.inc("ledger_writes_total", {**labels, "outcome": "shed"})
                return Response(503, {"error": "shard overloaded", "shard": index})
            shard.waiting += 1
        shard.slots.acquire()
        with shard.lock:
            shard.waiting -= 1
            shard.busy += 1
        try:
            self.sleep(self.service_s + self.extra_s())
        finally:
            with shard.lock:
                shard.busy -= 1
            shard.slots.release()
        self.metrics.inc("ledger_writes_total", {**labels, "outcome": "ok"})
        self.metrics.observe("ledger_write_ms", (self.clock() - arrived) * 1000, labels)
        return Response(200, {"shard": index, "id": req.body.get("id")})

    def issue(self, req: Request) -> Response:
        """POST /credentials: issue the next credential generation."""
        with self._fault_lock:
            self.issued += 1
            new = f"gen-{self.issued}"
        self.metrics.inc("ledger_credentials_issued_total")
        self._save()
        return Response(200, {"credential": new})

    def set_quota(self, req: Request) -> Response:
        """POST /actions/disk-quota {shard, quota_gb}: set one shard's disk quota."""
        index, quota = count(req.body.get("shard")), number(req.body.get("quota_gb"))
        if index is None or not 0 <= index < len(self.shards) or quota is None or not 0 < quota <= 10_000:
            return Response(400, {"error": f"need shard (0 to {len(self.shards) - 1}) and quota_gb (0 to 10000)"})
        shard = self.shards[index]
        with shard.lock:
            before, shard.quota_gb = shard.quota_gb, quota
        self._save()
        return Response(200, {"shard": index, "quota_gb": quota, "was": before})

    # ---- Fault control (admin port only) ----

    def set_fault(self, req: Request) -> Response:
        """POST /fault: {kind: slowdown, extra_ms, seconds}, {kind: credential_expiry} or {kind: disk_full, shard}."""
        b = req.body
        kind = b.get("kind")
        if kind == "slowdown":
            extra_ms, seconds = number(b.get("extra_ms")), number(b.get("seconds"))
            if extra_ms is None or extra_ms < 0 or seconds is None or seconds <= 0:
                return Response(400, {"error": "need extra_ms >= 0 and seconds > 0"})
            with self._fault_lock:
                self.fault = Slowdown(extra_ms / 1000, self.clock() + seconds)
        elif kind == "credential_expiry":
            with self._fault_lock:
                self.valid_from = self.issued + 1  # every credential issued so far has expired
        elif kind == "disk_full":
            index = count(b.get("shard"))
            if index is None or not 0 <= index < len(self.shards):
                return Response(400, {"error": f"need shard (0 to {len(self.shards) - 1})"})
            shard = self.shards[index]
            with shard.lock:
                shard.used_gb = shard.quota_gb
        else:
            return Response(400, {"error": "kind must be slowdown, credential_expiry or disk_full"})
        self._save()
        log(
            NAME,
            "fault_set",
            fault={k: b[k] for k in ("kind", "extra_ms", "seconds", "shard") if k in b},
            actor=req.actor,
        )
        return Response(200, self.fault_state())

    def clear_fault(self, req: Request) -> Response:
        """POST /fault/clear: end a slowdown now. An expired credential or a full disk stays until it is fixed."""
        with self._fault_lock:
            self.fault = Slowdown()
        log(NAME, "fault_cleared", actor=req.actor)
        return Response(200, self.fault_state())

    def fault_state(self) -> JSON:
        """The fault in force, for the inspector."""
        extra = self.extra_s()
        with self._fault_lock:
            left = max(0.0, self.fault.until - self.clock())
        with self._fault_lock:
            valid_from, issued = self.valid_from, self.issued
        return {
            "active": extra > 0,
            "kind": "slowdown" if extra > 0 else None,
            "extra_ms": round(extra * 1000),
            "seconds_left": round(left, 1),
            "credentials_valid": [valid_from, issued],
            "full_shards": [i for i, s in enumerate(self.shards) if s.full],
        }


class Consumer:
    """Pulls payments from the broker and writes each message once. Thread-safe: run it on several threads."""

    def __init__(self, ledger: Ledger, broker: Caller, sleep: Callable[[float], None] = time.sleep) -> None:
        self.ledger, self.broker, self.sleep = ledger, broker, sleep
        self.done: OrderedDict[str, tuple[int, JSON]] = OrderedDict()
        self.writing: set[str] = set()  # message ids being written now
        self.lock = threading.Lock()
        ledger.metrics.counter("ledger_consumed_total", "Messages taken from the broker, by outcome (new, repeat)")

    def once(self, partition: int = 0, wait_ms: int = PULL_WAIT_MS) -> int:
        """One pull from `partition`'s line and its writes, each acknowledged with the answer. Returns how many.

        Raises OSError when the broker cannot be reached. A lost acknowledgement
        is left alone: the broker delivers the message again when its hold runs
        out, and the record answers it. A redelivery that arrives while the
        first delivery is still being written is skipped, not acknowledged: the
        first one acknowledges, or the hold runs out again.
        """
        pull = {"partition": partition, "wait_ms": wait_ms}
        status, answer = self.broker("POST", "/pull", pull, wait_ms / 1000 + ACK_TIMEOUT_S)
        messages = answer.get("messages") if status == 200 else None
        if not isinstance(messages, list):
            return 0
        for m in messages:
            mid, body = m.get("id"), m.get("body")
            if not isinstance(mid, str) or not isinstance(body, dict):
                continue
            with self.lock:
                result = self.done.get(mid)
                if result is None and mid in self.writing:
                    continue
                if result is None:
                    self.writing.add(mid)
            outcome = "repeat"
            if result is None:
                try:
                    written = self.ledger.write(Request(body, {}))
                    result = (written.status, written.body if isinstance(written.body, dict) else {})
                finally:
                    with self.lock:
                        self.writing.discard(mid)
                        if result is not None:
                            self.done[mid] = result
                            while len(self.done) > REMEMBERED:
                                self.done.popitem(last=False)
                outcome = "new"
            self.ledger.metrics.inc("ledger_consumed_total", {"outcome": outcome})
            with contextlib.suppress(OSError):
                self.broker("POST", "/ack", {"id": mid, "status": result[0], "body": result[1]}, ACK_TIMEOUT_S)
        return len(messages)

    def run(self, partition: int) -> None:
        """Pull from one line forever; while the broker is unreachable, try again every half second."""
        while True:
            try:
                self.once(partition)
            except OSError:
                self.sleep(0.5)


def build(
    ledger: Ledger, exit: Callable[[int], None] | None = None, guard: Guard | None = None
) -> tuple[Service, Service]:
    """The public service, whose actions `guard` checks, and the sealed admin service."""
    restart = restart_route(NAME) if exit is None else restart_route(NAME, exit=exit)
    public = Service(
        NAME,
        [
            Route(
                "POST",
                "/entries",
                ledger.write,
                "Write one payment entry",
                body={
                    "type": "object",
                    "required": ["key", "amount_cents"],
                    "properties": {
                        "key": {"type": "string"},
                        "amount_cents": {"type": "integer"},
                        "id": {"type": "string"},
                    },
                },
                responses={
                    200: "Written",
                    400: "Bad request",
                    401: "Credential missing or expired",
                    503: "Shard overloaded",
                    507: "Shard disk full",
                },
            ),
            Route(
                "POST", "/credentials", ledger.issue, "Issue a new credential (internal: the edge never forwards it)"
            ),
            Route(
                "POST",
                "/actions/disk-quota",
                ledger.set_quota,
                "Set one shard's disk quota (undo: the old quota)",
                body={
                    "type": "object",
                    "required": ["shard", "quota_gb"],
                    "properties": {"shard": {"type": "integer"}, "quota_gb": {"type": "number"}},
                },
                responses={200: "Set", 400: "Bad request"},
                action=True,
            ),
            restart,
        ],
        metrics=ledger.metrics,
        guard=guard,
    )
    admin = Service(
        f"{NAME}-admin",
        [
            Route("GET", "/fault", lambda r: Response(200, ledger.fault_state()), "The fault in force"),
            Route(
                "POST",
                "/fault",
                ledger.set_fault,
                "Inject a slowdown, expire every credential, or fill a shard's disk",
                body={"type": "object", "required": ["kind"]},
            ),
            Route("POST", "/fault/clear", ledger.clear_fault, "End the fault"),
        ],
        public_url="http://ledger:9000",
    )
    return public, admin


def main() -> None:
    """Container entry point. Settings come from the environment (docker-compose.yml)."""
    metrics = Metrics()
    ledger = Ledger(
        shards=int(env_float("LEDGER_SHARDS", 4)),
        workers=int(env_float("LEDGER_WORKERS", 1)),
        service_s=env_float("LEDGER_SERVICE_MS", 20) / 1000,
        queue_limit=int(env_float("LEDGER_QUEUE_LIMIT", 100)),
        metrics=metrics,
        state=state_from_env(),
    )
    log(
        NAME,
        "config",
        shards=len(ledger.shards),
        service_ms=ledger.service_s * 1000,
        workers=int(env_float("LEDGER_WORKERS", 1)),
        queue_limit=int(env_float("LEDGER_QUEUE_LIMIT", 100)),
    )
    consumers = int(env_float("LEDGER_CONSUMERS", 0))
    if consumers:
        consumer = Consumer(ledger, Upstream(*env_addr("BROKER_ADDR", f"broker:{CONSUMER_PORT}")).call)
        for i in range(consumers):  # an equal share on each shard's line
            shard = i % len(ledger.shards)
            threading.Thread(target=consumer.run, args=(shard,), name=f"consumer-{i}", daemon=True).start()
    log(NAME, "consumers", count=consumers)
    guard = guard_from_env()
    log(NAME, "guard", on=guard is not None)
    public, admin = build(ledger, guard=guard)
    run((public, 8000), (admin, int(env_float("ADMIN_PORT", 9000))))


if __name__ == "__main__":
    main()

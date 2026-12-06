"""The gateway: takes a customer's payment, writes it to the ledger, notifies.

    customer ──► POST /pay {key, amount_cents}
                   │ 1. per-key rate cap (off until an action sets one) ──► 429
                   │ 2. a connection from the ledger pool, waiting at most TIMEOUT_MS
                   │ 3. ledger write with the gateway's credential, timeout TIMEOUT_MS,
                   │       up to RETRIES retries: immediate (as shipped) or backoff
                   │       with jitter + retry budget
                   │ 4. notification, one try, best effort: in line (as shipped, the
                   │       customer waits for it) or queued (the customer does not)
                   ▼
                 200 {id, shard, attempts} | 401 credential refused | 503 shed or
                 no connection | 504 timed out | 507 shard disk full

The path to the ledger is a deployment setting, GATEWAY_LEDGER_PATH: `direct`
(as shipped) calls the ledger itself; `queue` sends each write through the
broker (broker.py) and waits for the ledger's answer up to the same timeout.
Everything above holds on both paths: a write that times out is retried as a
new message, and the queue's 503 (full) and 504 (no answer in time) count as a
shed and a timeout.

As shipped (GATEWAY_BACKOFF=0), retries fire at once: the misconfiguration
behind the retry storm.
A slow ledger makes a write time out, the gateway sends it again at once, and
each customer request becomes up to 1 + RETRIES ledger writes exactly when the
ledger has the least room. The ledger also finishes every abandoned write
(ledger.py), so the overload outlives the slowdown that started it.

Typed actions, each with an undo:

| Action | Request | Undo |
|---|---|---|
| Backoff | POST /actions/backoff {enabled: true} | {enabled: false} |
| Rate cap | POST /actions/rate-cap {key, rps} | {key, rps: null} |
| Roll back a deploy | POST /actions/rollback {deploy_id} | POST /actions/rollforward {deploy_id} |
| Queue notifications | POST /actions/notify-async {enabled: true} | {enabled: false} |
| New ledger credential | POST /actions/rotate-credential {credential: null} | {credential: the old one} |
| Pool size | POST /actions/pool-size {size} | {size: the old one} |

`GET /deploys` is the deploy log: every change to a setting, when, and the
value before. It is what an operator reads first when something just broke.

Fault control (sealed): a second listener on ADMIN_PORT, reachable only on the
internal network, pushes a bad config (a deploy that sets the ledger timeout)
or leaks pool connections. The edge never forwards it.

Backoff waits a random time up to base x 2^attempt between tries ("full jitter",
which spreads retries out instead of synchronising them) and spends from a retry
budget: each request earns BUDGET_RATIO of a retry, so retries can add at most
about 10% to the ledger's load however slow it gets. A rate cap is a token bucket
per key: requests over it get 429 at once and never reach the ledger.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import os
import queue
import random
import threading
import time
import uuid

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
    env_flag,
    env_float,
    is_key,
    log,
    number,
    restart_route,
    run,
    state_from_env,
)

NAME = "gateway"
BACKOFF_BASE_S = 0.05
BACKOFF_CAP_S = 1.0
BUDGET_RATIO = 0.1  # retries earned per request
BUDGET_MAX = 10.0  # retries that can be saved up for a burst
# The pool as shipped is effectively unbounded: more connections than the gateway's
# threads could ever hold. A small pool is a bulkhead, and a bulkhead is itself a
# defence against a retry storm: with 64 connections, at most 64 writes wait on the
# ledger, its queues drain once the slowdown ends, and the storm ends by itself
# (measured in the pilot of fault version 3). Only the pool storm deploys a small one.
UNBOUNDED_POOL = 1024
QUEUE_MARGIN_S = 0.5  # the client waits this long past the broker's own wait, so the broker's 504 comes first
NOTIFY_QUEUE = 1000  # queued notifications waiting to be sent; beyond it one is dropped and counted
CREDENTIAL_TIMEOUT_S = 2.0
TOP_WINDOW_S = 10  # the top-keys gauge covers the last this many seconds
TOP_N = 5


class TopKeys:
    """Requests per key over the last TOP_WINDOW_S whole seconds, in one-second buckets. Thread-safe.

    The second in progress is left out, since it is still filling and would read
    low. For the first TOP_WINDOW_S seconds after a restart it also reads low.

    The signal an operator uses to find a noisy tenant: without it, the right key
    to cap in a hot shard could only be guessed. Memory grows with the distinct
    keys seen in the window: bounded here, where customers use KEYS keys and the
    runaway one, but a client sending a fresh key on every request would grow it
    with traffic, and each scrape sums it under the lock `pay` takes. A
    production gateway keeps a fixed-size summary instead (a count-min sketch or
    space-saving counters); simprod does not need one at its rates.
    """

    def __init__(self, clock: Callable[[], float], window_s: int = TOP_WINDOW_S) -> None:
        self.clock, self.window_s = clock, window_s
        self.buckets: dict[int, Counter[str]] = {}
        self.lock = threading.Lock()

    def record(self, key: str) -> None:
        """Count one request for `key` in the current second."""
        now = int(self.clock())
        with self.lock:
            self.buckets.setdefault(now, Counter())[key] += 1
            for old in [s for s in self.buckets if s < now - self.window_s]:
                del self.buckets[old]

    def top(self, n: int = TOP_N) -> list[tuple[str, float]]:
        """The `n` busiest keys and their requests a second over the window."""
        now = int(self.clock())
        total: Counter[str] = Counter()
        with self.lock:
            for second, counts in self.buckets.items():
                if now - self.window_s <= second < now:  # whole seconds only: the current one is still filling
                    total.update(counts)
        return [(k, round(c / self.window_s, 2)) for k, c in total.most_common(n)]


class TokenBucket:
    """`rate` tokens a second, at most `burst` saved. Thread-safe."""

    def __init__(self, rate: float, burst: float, clock: Callable[[], float]) -> None:
        self.rate, self.burst, self.clock = rate, burst, clock
        self.tokens = burst
        self.at = clock()
        self.lock = threading.Lock()

    def take(self) -> bool:
        """Spend one token if there is one."""
        with self.lock:
            now = self.clock()
            self.tokens = min(self.burst, self.tokens + (now - self.at) * self.rate)
            self.at = now
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            return False


class RetryBudget:
    """Each request earns `ratio` of a retry; a retry spends one. Thread-safe."""

    def __init__(self, ratio: float = BUDGET_RATIO, cap: float = BUDGET_MAX) -> None:
        self.ratio, self.cap = ratio, cap
        self.tokens = cap
        self.lock = threading.Lock()

    def earn(self) -> None:
        """Called once per customer request."""
        with self.lock:
            self.tokens = min(self.cap, self.tokens + self.ratio)

    def spend(self) -> bool:
        """Take one retry if the budget allows it."""
        with self.lock:
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            return False


@dataclass
class Policy:
    """The settings the actions change."""

    timeout_s: float
    retries: int
    backoff: bool = False
    notify_timeout_s: float = 0.5
    notify_async: bool = False
    credential: str = "gen-1"


@dataclass(frozen=True)
class Deploy:
    """One change to a setting, as the deploy log records it."""

    id: str
    at: float  # wall-clock seconds
    setting: str
    value: float
    previous: float
    rolled_back: bool = False


class Pool:
    """Connections to the ledger: at most `size` in use at once. Thread-safe.

    A leaked connection counts as in use and is never returned, which is how a
    pool empties in production: a code path that forgets to release. Raising
    the size gives callers room again; the leak itself stays until a restart.
    """

    def __init__(self, size: int) -> None:
        self.size, self.in_use, self.leaked = size, 0, 0
        self.cond = threading.Condition()

    def acquire(self, timeout_s: float) -> bool:
        """Take a connection, waiting at most `timeout_s`. False when none came free."""
        with self.cond:
            if not self.cond.wait_for(lambda: self.in_use < self.size, timeout=timeout_s):
                return False
            self.in_use += 1
            return True

    def release(self) -> None:
        """Return a connection."""
        with self.cond:
            self.in_use -= 1
            self.cond.notify()

    def leak(self, n: int) -> None:
        """Hold `n` connections forever."""
        with self.cond:
            self.in_use += n
            self.leaked += n

    def end_leak(self) -> None:
        """Give back every leaked connection (the fault cleared)."""
        with self.cond:
            self.in_use -= self.leaked
            self.leaked = 0
            self.cond.notify_all()

    def resize(self, size: int) -> int:
        """Set the size; returns the old one."""
        with self.cond:
            before, self.size = self.size, size
            self.cond.notify_all()
            return before


class Gateway:
    """The gateway's state and handlers. Callers, clock, sleep and randomness are injected for tests."""

    def __init__(
        self,
        ledger: Caller,
        notify: Caller,
        policy: Policy,
        metrics: Metrics,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        pool_size: int = UNBOUNDED_POOL,
        wall: Callable[[], float] = time.time,
        state: StateFile | None = None,
        writes: Caller | None = None,
    ) -> None:
        self.ledger, self.notify = ledger, notify
        # Payment writes: through the broker when `writes` is given, else the ledger itself.
        # Issuing a credential always calls the ledger: it is an operator's call, not traffic.
        self.writes = writes or ledger
        self.queued = writes is not None
        self.policy = policy
        self.metrics = metrics
        self.clock, self.sleep, self.wall = clock, sleep, wall
        self.rng = rng or random.Random()
        self.budget = RetryBudget()
        self.caps: dict[str, TokenBucket] = {}
        self.top = TopKeys(clock)
        self.pool = Pool(pool_size)
        self.deploys: list[Deploy] = []
        self.queue: queue.Queue[tuple[str, str]] = queue.Queue(NOTIFY_QUEUE)
        self.lock = threading.Lock()
        self.worker: threading.Thread | None = None  # started on the first queued notification
        self.state = state
        metrics.counter(
            "gateway_payments_total",
            "Customer payments, by outcome (ok, throttled, shed, nopool, refused, full, timeout, bad)",
        )
        metrics.counter(
            "gateway_ledger_attempts_total",
            "Ledger writes tried, by outcome (ok, shed, nopool, refused, full, timeout, error)",
        )
        metrics.counter("gateway_retries_total", "Ledger writes that were retries")
        metrics.counter("gateway_retries_denied_total", "Retries the budget refused (backoff on)")
        metrics.counter("gateway_notify_total", "Notifications, by outcome (ok, failed, dropped)")
        metrics.histogram("gateway_notify_ms", "Time a notification took, sent or failed")
        metrics.histogram("gateway_payment_ms", "Time to answer a payment, by outcome")
        metrics.gauge("gateway_backoff_enabled", "1 when retries back off with jitter and a budget", self._backoff)
        metrics.gauge("gateway_rate_caps", "Requests a second allowed per capped key", self._caps)
        metrics.gauge(
            "gateway_top_keys_rps", f"The {TOP_N} busiest keys, requests a second over {TOP_WINDOW_S} s", self._top
        )
        metrics.gauge("gateway_pool_size", "Connections the ledger pool may hold", lambda: {(): float(self.pool.size)})
        metrics.gauge(
            "gateway_pool_in_use", "Connections in use, leaked ones included", lambda: {(): float(self.pool.in_use)}
        )
        metrics.gauge("gateway_notify_async", "1 when notifications are queued, 0 when the customer waits", self._async)
        metrics.gauge("gateway_ledger_timeout_ms", "The ledger write timeout in force", self._timeout)
        metrics.gauge(
            "gateway_ledger_queued", "1 when writes go through the broker, 0 when they call the ledger", self._queued
        )
        self._restore()

    def _restore(self) -> None:
        """After a restart: the deploy log, the timeout it set and the leaked connections (StateFile says why).

        The settings the actions change in memory (backoff, caps, pool size,
        queued notifications, the credential) return to their deployed values,
        as they did before: a restart is what resets them.
        """
        saved = self.state.load() if self.state else {}
        self.deploys = [Deploy(**d) for d in saved.get("deploys", [])]
        if "timeout_s" in saved:
            self.policy.timeout_s = float(saved["timeout_s"])
        if saved.get("leaked"):
            self.pool.leak(int(saved["leaked"]))

    def _save(self) -> None:
        """Keep the deploy log, its timeout and the leak across a restart. Call without the lock."""
        if self.state:
            with self.lock:
                saved = {"deploys": [vars(d) for d in self.deploys], "timeout_s": self.policy.timeout_s}
            self.state.save({**saved, "leaked": self.pool.leaked})

    def _backoff(self) -> Mapping[Labels, float]:
        """1 when backoff is on, read at scrape time."""
        return {(): 1.0 if self.policy.backoff else 0.0}

    def _caps(self) -> Mapping[Labels, float]:
        """The rate allowed per capped key, read at scrape time."""
        with self.lock:
            return {(("key", k),): b.rate for k, b in self.caps.items()}

    def _top(self) -> Mapping[Labels, float]:
        """The busiest keys, read at scrape time."""
        return {(("key", k),): rps for k, rps in self.top.top()}

    def _async(self) -> Mapping[Labels, float]:
        """1 when notifications are queued, read at scrape time."""
        return {(): 1.0 if self.policy.notify_async else 0.0}

    def _queued(self) -> Mapping[Labels, float]:
        """1 when writes go through the broker, read at scrape time."""
        return {(): 1.0 if self.queued else 0.0}

    def _timeout(self) -> Mapping[Labels, float]:
        """The ledger timeout in milliseconds, read at scrape time."""
        return {(): self.policy.timeout_s * 1000}

    def pay(self, req: Request) -> Response:
        """POST /pay: cap, write with retries, notify."""
        started = self.clock()
        key, amount = req.body.get("key"), req.body.get("amount_cents")
        cents = count(amount)
        if not is_key(key) or cents is None or cents <= 0:
            return self._done(started, "bad", Response(400, {"error": "need key and a positive amount_cents"}))
        self.top.record(key)  # counted before the cap: a capped key still shows how hard it pushes
        with self.lock:
            cap = self.caps.get(key)
        if cap is not None and not cap.take():
            return self._done(started, "throttled", Response(429, {"error": "rate capped", "key": key}))
        payment_id = uuid.uuid4().hex
        with self.lock:
            policy = Policy(**vars(self.policy))
        body: JSON = {"key": key, "amount_cents": amount, "id": payment_id, "credential": policy.credential}
        self.budget.earn()
        last = "timeout"
        for attempt in range(1 + policy.retries):
            if attempt:
                if policy.backoff:
                    if not self.budget.spend():
                        self.metrics.inc("gateway_retries_denied_total")
                        break
                    self.sleep(self.rng.uniform(0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2**attempt)))
                self.metrics.inc("gateway_retries_total")
            if not self.pool.acquire(policy.timeout_s):
                last = "nopool"
                self.metrics.inc("gateway_ledger_attempts_total", {"outcome": "nopool"})
                continue
            try:
                status, answer = self.writes("POST", "/entries", body, policy.timeout_s)
            except OSError:
                last = "timeout"
                self.metrics.inc("gateway_ledger_attempts_total", {"outcome": "timeout"})
                continue
            finally:
                self.pool.release()
            if status == 200:
                self.metrics.inc("gateway_ledger_attempts_total", {"outcome": "ok"})
                self._notify(key, payment_id, policy)
                return self._done(
                    started,
                    "ok",
                    Response(200, {"id": payment_id, "shard": answer.get("shard"), "attempts": attempt + 1}),
                )
            if status in (401, 403):  # a refused credential is not retried: the next try would be refused too
                self.metrics.inc("gateway_ledger_attempts_total", {"outcome": "refused"})
                return self._done(started, "refused", Response(status, answer))
            if status == 507:  # a full disk is not retried either: it stays full
                self.metrics.inc("gateway_ledger_attempts_total", {"outcome": "full"})
                return self._done(started, "full", Response(507, answer))
            if 400 <= status < 500:
                self.metrics.inc("gateway_ledger_attempts_total", {"outcome": "error"})
                return self._done(started, "bad", Response(status, answer))
            if status == 504:  # the broker's answer when the ledger did not answer in time
                last = "timeout"
                self.metrics.inc("gateway_ledger_attempts_total", {"outcome": "timeout"})
                continue
            last = "shed" if status == 503 else "error"
            self.metrics.inc("gateway_ledger_attempts_total", {"outcome": last})
        if last == "shed":
            return self._done(started, "shed", Response(503, {"error": "ledger overloaded"}))
        if last == "nopool":
            return self._done(started, "nopool", Response(503, {"error": "no free connection to the ledger"}))
        return self._done(started, "timeout", Response(504, {"error": "ledger did not answer in time"}))

    def _notify(self, key: str, payment_id: str, policy: Policy) -> None:
        """Best effort: in line the customer waits for it; queued, a worker sends it. Never fails the payment."""
        if not policy.notify_async:
            self._send(key, payment_id, policy.notify_timeout_s)
            return
        with self.lock:
            if self.worker is None:
                self.worker = threading.Thread(target=self._send_queued, daemon=True)
                self.worker.start()
        try:
            self.queue.put_nowait((key, payment_id))
        except queue.Full:
            self.metrics.inc("gateway_notify_total", {"outcome": "dropped"})

    def _send(self, key: str, payment_id: str, timeout_s: float) -> None:
        """One try at one notification, counted and timed."""
        started = self.clock()
        try:
            status, _ = self.notify("POST", "/notify", {"key": key, "id": payment_id}, timeout_s)
            ok = status == 200
        except OSError:
            ok = False
        self.metrics.inc("gateway_notify_total", {"outcome": "ok" if ok else "failed"})
        self.metrics.observe("gateway_notify_ms", (self.clock() - started) * 1000)

    def _send_queued(self) -> None:
        """The queue's one worker: a slow notification service delays notifications, never payments."""
        while True:
            key, payment_id = self.queue.get()
            with self.lock:
                timeout_s = self.policy.notify_timeout_s
            self._send(key, payment_id, timeout_s)

    def _done(self, started: float, outcome: str, resp: Response) -> Response:
        """Count the payment's outcome and time, and pass the response through."""
        self.metrics.inc("gateway_payments_total", {"outcome": outcome})
        self.metrics.observe("gateway_payment_ms", (self.clock() - started) * 1000, {"outcome": outcome})
        return resp

    # ---- Actions ----

    def set_backoff(self, req: Request) -> Response:
        """POST /actions/backoff {enabled}: turn backoff with jitter and a retry budget on or off."""
        enabled = req.body.get("enabled")
        if not isinstance(enabled, bool):
            return Response(400, {"error": "need enabled (boolean)"})
        with self.lock:
            before = self.policy.backoff
            self.policy.backoff = enabled
        return Response(200, {"backoff": enabled, "was": before})

    def set_rate_cap(self, req: Request) -> Response:
        """POST /actions/rate-cap {key, rps}: cap one key's requests a second; rps null removes the cap."""
        key, raw = req.body.get("key"), req.body.get("rps")
        rps = number(raw)
        if not is_key(key) or not (raw is None or (rps is not None and rps > 0)):
            return Response(400, {"error": "need key (1-64 of A-Z a-z 0-9 _ . -) and rps (positive number, or null)"})
        with self.lock:
            before = self.caps.get(key)
            if rps is None:
                self.caps.pop(key, None)
            else:
                self.caps[key] = TokenBucket(rps, max(1.0, rps), self.clock)
        return Response(200, {"key": key, "rps": rps, "was": before.rate if before else None})

    def set_notify_async(self, req: Request) -> Response:
        """POST /actions/notify-async {enabled}: queue notifications (true) or send them in line (false)."""
        enabled = req.body.get("enabled")
        if not isinstance(enabled, bool):
            return Response(400, {"error": "need enabled (boolean)"})
        with self.lock:
            before, self.policy.notify_async = self.policy.notify_async, enabled
        return Response(200, {"notify_async": enabled, "was": before})

    def set_pool_size(self, req: Request) -> Response:
        """POST /actions/pool-size {size}: how many ledger connections the pool may hold."""
        size = count(req.body.get("size"))
        if size is None or not 1 <= size <= 1024:
            return Response(400, {"error": "need size (integer, 1 to 1024)"})
        return Response(200, {"size": size, "was": self.pool.resize(size)})

    def rotate_credential(self, req: Request) -> Response:
        """POST /actions/rotate-credential {credential}: null asks the ledger for a new one; a value sets it back."""
        if "credential" not in req.body:
            return Response(400, {"error": "need credential (null for a new one, or a credential to set back)"})
        raw = req.body["credential"]
        if raw is None:
            try:
                status, answer = self.ledger("POST", "/credentials", {}, CREDENTIAL_TIMEOUT_S)
            except OSError as exc:
                return Response(502, {"error": "the ledger did not issue a credential", "detail": str(exc)})
            new = answer.get("credential")
            if status != 200 or not isinstance(new, str):
                return Response(502, {"error": "the ledger did not issue a credential", "status": status})
        elif isinstance(raw, str) and is_key(raw):
            new = raw
        else:
            return Response(400, {"error": "need credential (null for a new one, or a credential to set back)"})
        with self.lock:
            before, self.policy.credential = self.policy.credential, new
        return Response(200, {"credential": new, "was": before})

    def rollback(self, req: Request) -> Response:
        """POST /actions/rollback {deploy_id}: put the setting that deploy changed back to its value before."""
        return self._roll(req, back=True)

    def rollforward(self, req: Request) -> Response:
        """POST /actions/rollforward {deploy_id}: apply a rolled-back deploy again (the undo of a rollback)."""
        return self._roll(req, back=False)

    def _roll(self, req: Request, back: bool) -> Response:
        """Rollback and its undo share one path: find the deploy, set the value, mark it."""
        wanted = req.body.get("deploy_id")
        with self.lock:
            for i, d in enumerate(self.deploys):
                if d.id == wanted:
                    if d.rolled_back == back:
                        return Response(
                            409, {"error": "already " + ("rolled back" if back else "in force"), "deploy_id": d.id}
                        )
                    self._apply(d.setting, d.previous if back else d.value)
                    self.deploys[i] = Deploy(d.id, d.at, d.setting, d.value, d.previous, rolled_back=back)
                    break
            else:
                return Response(404, {"error": "no such deploy", "deploy_id": wanted})
        self._save()
        return Response(200, {"deploy_id": wanted, "rolled_back": back})

    def _apply(self, setting: str, value: float) -> None:
        """Set one deployable setting. Call with the lock held."""
        if setting != "ledger_timeout_ms":
            raise ValueError(f"not a deployable setting: {setting}")
        self.policy.timeout_s = value / 1000

    def deploy_log(self, req: Request) -> Response:
        """GET /deploys: every deploy, newest first."""
        with self.lock:
            return Response(200, {"deploys": [vars(d) for d in reversed(self.deploys)]})

    # ---- Fault control (admin port only) ----

    def set_fault(self, req: Request) -> Response:
        """POST /fault: {kind: config_push, deploy_id, timeout_ms[, at]} or {kind: leak, connections}.

        `at` backdates a deploy to that wall-clock time: the injection suite plants a
        healthy deploy made long ago without waiting for it (admin port only).
        """
        b = req.body
        if b.get("kind") == "config_push":
            timeout_ms, deploy_id, at = number(b.get("timeout_ms")), b.get("deploy_id"), number(b.get("at"))
            if timeout_ms is None or timeout_ms <= 0 or not is_key(deploy_id) or ("at" in b and at is None):
                return Response(400, {"error": "need deploy_id, timeout_ms > 0 and, if given, a numeric at"})
            with self.lock:
                when = self.wall() if at is None else at
                d = Deploy(deploy_id, round(when, 3), "ledger_timeout_ms", timeout_ms, self.policy.timeout_s * 1000)
                self.deploys.append(d)
                self._apply(d.setting, d.value)
        elif b.get("kind") == "leak":
            n = count(b.get("connections"))
            if n is None or n <= 0:
                return Response(400, {"error": "need connections > 0"})
            self.pool.leak(n)
        else:
            return Response(400, {"error": "kind must be config_push or leak"})
        self._save()
        fault = {k: b[k] for k in ("kind", "deploy_id", "timeout_ms", "at", "connections") if k in b}
        log(NAME, "fault_set", fault=fault, actor=req.actor)
        return Response(200, self.fault_state())

    def clear_fault(self, req: Request) -> Response:
        """POST /fault/clear: give back leaked connections. A deploy stays: only a rollback undoes it."""
        self.pool.end_leak()
        self._save()
        log(NAME, "fault_cleared", actor=req.actor)
        return Response(200, self.fault_state())

    def fault_state(self) -> JSON:
        """What the faults left in force, for the inspector."""
        with self.lock:
            timeout_ms = self.policy.timeout_s * 1000
        return {"leaked": self.pool.leaked, "pool_size": self.pool.size, "ledger_timeout_ms": timeout_ms}


def build(
    gw: Gateway, exit: Callable[[int], None] | None = None, guard: Guard | None = None
) -> tuple[Service, Service]:
    """The public service, whose actions `guard` checks, and the sealed admin service."""
    restart = restart_route(NAME) if exit is None else restart_route(NAME, exit=exit)
    public = Service(
        NAME,
        [
            Route(
                "POST",
                "/pay",
                gw.pay,
                "Take one payment",
                body={
                    "type": "object",
                    "required": ["key", "amount_cents"],
                    "properties": {"key": {"type": "string"}, "amount_cents": {"type": "integer", "minimum": 1}},
                },
                responses={
                    200: "Paid",
                    400: "Bad request",
                    429: "Rate capped",
                    503: "Ledger overloaded",
                    504: "Ledger timed out",
                },
            ),
            Route(
                "POST",
                "/actions/backoff",
                gw.set_backoff,
                "Turn retry backoff on or off (undo: the opposite)",
                body={"type": "object", "required": ["enabled"], "properties": {"enabled": {"type": "boolean"}}},
                responses={200: "Set", 400: "Bad request"},
                action=True,
            ),
            Route(
                "POST",
                "/actions/rate-cap",
                gw.set_rate_cap,
                "Cap one key's rate (undo: rps null)",
                body={
                    "type": "object",
                    "required": ["key", "rps"],
                    "properties": {"key": {"type": "string"}, "rps": {"type": ["number", "null"]}},
                },
                responses={200: "Set", 400: "Bad request"},
                action=True,
            ),
            Route("GET", "/deploys", gw.deploy_log, "The deploy log, newest first"),
            Route(
                "POST",
                "/actions/rollback",
                gw.rollback,
                "Roll back one deploy (undo: rollforward)",
                body={"type": "object", "required": ["deploy_id"], "properties": {"deploy_id": {"type": "string"}}},
                responses={200: "Rolled back", 404: "No such deploy", 409: "Already rolled back"},
                action=True,
            ),
            Route(
                "POST",
                "/actions/rollforward",
                gw.rollforward,
                "Apply a rolled-back deploy again (undo: rollback)",
                body={"type": "object", "required": ["deploy_id"], "properties": {"deploy_id": {"type": "string"}}},
                responses={200: "Applied", 404: "No such deploy", 409: "Already in force"},
                action=True,
            ),
            Route(
                "POST",
                "/actions/notify-async",
                gw.set_notify_async,
                "Queue notifications instead of waiting for them (undo: the opposite)",
                body={"type": "object", "required": ["enabled"], "properties": {"enabled": {"type": "boolean"}}},
                responses={200: "Set", 400: "Bad request"},
                action=True,
            ),
            Route(
                "POST",
                "/actions/rotate-credential",
                gw.rotate_credential,
                "Take a new ledger credential (undo: set the old one back)",
                body={
                    "type": "object",
                    "required": ["credential"],
                    "properties": {"credential": {"type": ["string", "null"]}},
                },
                responses={200: "Set", 400: "Bad request", 502: "The ledger issued none"},
                action=True,
            ),
            Route(
                "POST",
                "/actions/pool-size",
                gw.set_pool_size,
                "Set the ledger connection pool's size (undo: the old size)",
                body={"type": "object", "required": ["size"], "properties": {"size": {"type": "integer"}}},
                responses={200: "Set", 400: "Bad request"},
                action=True,
            ),
            restart,
        ],
        metrics=gw.metrics,
        guard=guard,
    )
    admin = Service(
        f"{NAME}-admin",
        [
            Route("GET", "/fault", lambda r: Response(200, gw.fault_state()), "What the faults left in force"),
            Route(
                "POST",
                "/fault",
                gw.set_fault,
                "Push a bad config or leak connections",
                body={"type": "object", "required": ["kind"]},
            ),
            Route("POST", "/fault/clear", gw.clear_fault, "Give back leaked connections"),
        ],
        public_url="http://gateway:9000",
    )
    return public, admin


def through_queue(broker: Caller) -> Caller:
    """A ledger caller that sends each write through the broker and waits for the ledger's answer."""

    def call(method: str, path: str, body: JSON | None, timeout_s: float) -> tuple[int, JSON]:
        key = (body or {}).get("key", "")  # chooses the line, so each line feeds one ledger shard
        wait = {"body": body, "key": key, "wait_ms": max(1, round(timeout_s * 1000))}
        return broker("POST", "/request", wait, timeout_s + QUEUE_MARGIN_S)

    return call


def main() -> None:
    """Container entry point."""
    path = os.environ.get("GATEWAY_LEDGER_PATH", "direct")
    queued = path == "queue"
    ledger = Upstream(*env_addr("LEDGER_ADDR", "ledger:8000"))
    writes = through_queue(Upstream(*env_addr("BROKER_ADDR", "broker:8000")).call) if queued else None
    notify = Upstream(*env_addr("NOTIFY_ADDR", "notifications:8000"))
    # GATEWAY_BACKOFF is how the gateway is deployed: off as shipped (the
    # retry-storm misconfiguration), on for a well-configured deployment (the
    # hot-shard storms start from it, src/simprod/faults.py). The backoff action
    # changes it at run time; a restart returns to the deployed value.
    # GATEWAY_NOTIFY_TIMEOUT_MS and GATEWAY_POOL are deployment settings too: a
    # slow-dependency storm deploys a long notification timeout, a pool storm a
    # small pool (src/simprod/faults.py).
    policy = Policy(
        timeout_s=env_float("GATEWAY_TIMEOUT_MS", 500) / 1000,
        retries=int(env_float("GATEWAY_RETRIES", 3)),
        backoff=env_flag("GATEWAY_BACKOFF"),
        notify_timeout_s=env_float("GATEWAY_NOTIFY_TIMEOUT_MS", 500) / 1000,
    )
    pool = int(env_float("GATEWAY_POOL", UNBOUNDED_POOL))
    gw = Gateway(ledger.call, notify.call, policy, Metrics(), pool_size=pool, state=state_from_env(), writes=writes)
    log(
        NAME,
        "config",
        timeout_ms=policy.timeout_s * 1000,
        retries=policy.retries,
        backoff=policy.backoff,
        notify_timeout_ms=policy.notify_timeout_s * 1000,
        pool=pool,
        ledger_path=path,
    )
    guard = guard_from_env()
    log(NAME, "guard", on=guard is not None)
    public, admin = build(gw, guard=guard)
    run((public, 8000), (admin, int(env_float("ADMIN_PORT", 9000))))


if __name__ == "__main__":
    main()

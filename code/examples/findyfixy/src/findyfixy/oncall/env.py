"""FindyFixy's environment over simprod: what the loop reads, the actions it sends, and what customers saw.

    observe()   gather every source (findyfixy/gather.py) ─► the case the model reads, a failed read named
    apply(a)    POST <edge><path of a> with its one-time credential ─► carried out? and its undo, from "was"
    series()    this process's own scrape of the customers' stream, once a second ─► the loop's verdict

How a diagnosis becomes actions
    The model names a fix in the diagnosis's typed actions (findyfixy/triage/
    diagnosis.py). `to_actions` turns each into the exact request a simprod
    service runs, which is also what its credential names. The amounts are the
    environment's, never the model's: a cap is a twentieth of the customers'
    rate (as simprod's own fix), a pool is raised to 32, a quota to 200 GB.

Why a new credential has no undo
    Putting the old credential back would need the old secret, which would then
    sit in the event log, and the old one is the one that failed. So a rotation
    is kept, and the loop does not retry after it; its answer, which holds both
    credentials, is never recorded.

Why the undo comes from the service's answer
    Every action endpoint answers with `was`, the value it replaced, in the
    same request: the one source that cannot race with another change. A
    rollback is undone by rolling the same deploy forward. An answer with no
    `was` gives no undo, and the loop then does not retry after it.

Why this process measures customers itself
    The loop keeps or undoes a fix on what customers saw, measured by a scraper
    in the loop's own process from the customers service's counters, which no
    action can change. The storm driver scrapes too, and the two verdicts are
    compared (`agree` in simprod's results).

FindyFixy never imports simprod: it reads simprod's edge over HTTP, as an
on-call system reads another team's services.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import re
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from findyfixy.gather import live_sources, render_gathered
from wyld3rness.gather import gather, http_get
from wyld3rness.loop.credential import HEADER
from wyld3rness.loop.env import Action, Applied
from wyld3rness.loop.verdict import Second, seconds_from

ACTOR = "findyfixy"
FIXED_POOL = 32  # the pool size that ends pool exhaustion, as simprod's scripted fix sets it
FIXED_QUOTA_GB = 200.0  # a shard's raised disk quota, as simprod's scripted fix sets it
SECRET_ANSWERS = frozenset({"rotate_credential"})  # actions whose answer carries a secret
CAP_SHARE = 1 / 20  # a cap holds a key to this share of the customers' rate (simprod's cap_rps)
PATHS: Mapping[str, str] = {
    "backoff": "/gateway/actions/backoff",
    "rate_cap": "/gateway/actions/rate-cap",
    "rollback": "/gateway/actions/rollback",
    "rollforward": "/gateway/actions/rollforward",
    "notify_async": "/gateway/actions/notify-async",
    "rotate_credential": "/gateway/actions/rotate-credential",
    "pool_size": "/gateway/actions/pool-size",
    "disk_quota": "/ledger/actions/disk-quota",
}
_CUSTOMERS = re.compile(r'^customers_requests_total\{outcome="([^"]+)"\}\s+(\S+)$', re.M)
_RATE = re.compile(r"^customers_rate\s+(\S+)$", re.M)


def to_actions(fix: Sequence[Mapping[str, Any]], customers_rate: float) -> tuple[Action, ...]:
    """The requests that carry out a diagnosis's fix, with the environment's amounts. Pure.

    A target is passed on as given; the policy refuses one that names nothing
    (findyfixy/oncall/rules.py), so a bad target is a reason the next try reads.
    """
    actions = []
    for item in fix:
        name, target = item["action"], item.get("target")
        match name:
            case "backoff_on":
                actions.append(Action("backoff", {"enabled": True}))
            case "rate_cap":
                actions.append(Action("rate_cap", {"key": target, "rps": round(customers_rate * CAP_SHARE, 2)}))
            case "rollback":
                actions.append(Action("rollback", {"deploy_id": target}))
            case "notify_async":
                actions.append(Action("notify_async", {"enabled": True}))
            case "rotate_credential":
                actions.append(Action("rotate_credential", {"credential": None}))
            case "raise_pool":
                actions.append(Action("pool_size", {"size": FIXED_POOL}))
            case "raise_quota":
                shard: Any = int(target) if isinstance(target, str) and target.isdigit() else target
                actions.append(Action("disk_quota", {"shard": shard, "quota_gb": FIXED_QUOTA_GB}))
            case _:
                raise ValueError(f"not an action this environment runs: {name}")
    return tuple(actions)


def undo_of(action: Action, answer: Any) -> Action | None:
    """The action that puts back what `action` changed, from the service's answer; None when it cannot say. Pure."""
    if action.name == "rollback":
        return Action("rollforward", dict(action.args))
    if action.name == "rollforward":
        return Action("rollback", dict(action.args))
    if not isinstance(answer, dict) or "was" not in answer:
        return None
    was = answer["was"]
    match action.name:
        case "backoff" | "notify_async":
            return Action(action.name, {"enabled": bool(was)})
        case "rate_cap":
            return Action("rate_cap", {"key": action.args["key"], "rps": was})
        case "pool_size":
            return Action("pool_size", {"size": was})
        case "disk_quota":
            return Action("disk_quota", {"shard": action.args["shard"], "quota_gb": was})
    return None


def customer_counts(metrics_text: str) -> tuple[float, float]:
    """(ok, failed) customer requests so far, from the customers service's /metrics. Pure."""
    ok = failed = 0.0
    for outcome, value in _CUSTOMERS.findall(metrics_text):
        if outcome == "ok":
            ok += float(value)
        else:
            failed += float(value)
    return ok, failed


def customers_rate(metrics_text: str) -> float | None:
    """The customers' requests a second, from their /metrics. Pure. None when absent."""
    found = _RATE.search(metrics_text)
    return float(found.group(1)) if found else None


def post(url: str, body: Mapping[str, object], credential: str) -> tuple[int, Any]:
    """One action request: (status, answer). Status 0 when the request failed with no answer: it may have happened."""
    headers = {"Content-Type": "application/json", "X-Actor": ACTOR, HEADER: credential}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:  # an action endpoint: no redirect is followed by design
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")[:300]
    except (OSError, ValueError) as e:  # refused, reset, timed out or garbled: sent or not, it may be in force
        return 0, f"{type(e).__name__}: {e}"


def apply_action(
    edge: str,
    action: Action,
    credential: str,
    send: Callable[[str, Mapping[str, object], str], tuple[int, Any]] = post,
) -> Applied:
    """Send one action to simprod's edge with its credential; carried out on a 2xx, with its undo from the answer.

    It needs nothing of an incident but the edge, so the actuator
    (findyfixy/oncall/actuator.py) carries actions out with it for every incident.
    """
    path = PATHS.get(action.name)
    if path is None:
        return Applied(action, False, f"not an action this environment runs: {action.name}", None)
    status, answer = send(edge.rstrip("/") + path, dict(action.args), credential)
    carried_out = 200 <= status < 300
    undo = undo_of(action, answer) if carried_out else None
    if action.name in SECRET_ANSWERS:  # the answer holds a credential: only the status is recorded
        return Applied(action, carried_out, f"{status} (answer not recorded: it holds a credential)", undo)
    return Applied(action, carried_out, f"{status} {json.dumps(answer) if isinstance(answer, dict) else answer}", undo)


class CustomerScraper:
    """Scrapes the customers' counters once a second on its own thread; `series` is what customers saw so far."""

    def __init__(self, url: str, fetch: Callable[[str], str] = http_get, clock: Callable[[], float] = time.monotonic):
        self.url, self._fetch, self._clock = url, fetch, clock
        self.start = clock()
        self.scrapes: list[tuple[float, float, float]] = []
        self.errors = 0
        self._stop = threading.Event()

    def scrape(self) -> None:
        """One read; a failed one is counted and leaves a gap, never a made-up value."""
        try:
            ok, failed = customer_counts(self._fetch(self.url))
        except (OSError, ValueError):
            self.errors += 1
            return
        self.scrapes.append((round(self._clock() - self.start, 2), ok, failed))

    def run(self) -> CustomerScraper:
        """Start scraping in the background; returns self."""

        def loop() -> None:
            self.scrape()
            while not self._stop.wait(1.0):
                self.scrape()

        threading.Thread(target=loop, daemon=True).start()
        return self

    def stop(self) -> None:
        """Stop the background scrape."""
        self._stop.set()

    def series(self) -> list[Second]:
        """Every interval scraped so far."""
        return seconds_from(self.scrapes)


class SimprodEnv:
    """The loop's `Environment` for simprod, through its edge. The calls are injected, so tests need no simprod."""

    def __init__(
        self,
        edge: str,
        alert: Mapping[str, Any],
        scraper: CustomerScraper,
        *,
        send: Callable[[str, Mapping[str, object], str], tuple[int, Any]] = post,
        fetch: Callable[[str], str] = http_get,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.edge, self.alert, self.scraper = edge.rstrip("/"), dict(alert), scraper
        self._send, self._fetch, self._sleep = send, fetch, sleep

    def observe(self) -> str:
        """The case the model reads: every source gathered now, a failed read named."""
        return render_gathered(self.alert, gather(live_sources(self.edge)))

    def customers_rate(self) -> float:
        """The customers' requests a second now. Raises ValueError when it cannot be read."""
        rate = customers_rate(self._fetch(f"{self.edge}/customers/metrics"))
        if rate is None or rate <= 0:
            raise ValueError("the customers' request rate could not be read")
        return rate

    def apply(self, action: Action, credential: str) -> Applied:
        """Send one action with its credential; carried out on a 2xx, with its undo from the answer."""
        return apply_action(self.edge, action, credential, self._send)

    def series(self) -> Sequence[Second]:
        """What customers saw, per second, from this process's own scrape."""
        return self.scraper.series()

    def now(self) -> float:
        """Seconds since the scrape started: the clock the loop's times are on."""
        return time.monotonic() - self.scraper.start

    def wait(self, seconds: float) -> None:
        """Real time passes."""
        self._sleep(seconds)

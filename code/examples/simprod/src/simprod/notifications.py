"""Notifications: tells the customer a payment went through.

The gateway calls it once per committed payment, best effort: a failed
notification is counted, never retried, and does not fail the payment. Whether
the customer waits for it is the gateway's choice (gateway.py).

Fault control (sealed): a second listener on ADMIN_PORT, reachable only on the
internal network, slows notifications for a while: the slow dependency. It
slows every one, or a share of them, as when one of a provider's backends is
slow and the rest are not. The edge never forwards it.
"""

from __future__ import annotations

from collections.abc import Callable
import random
import threading
import time

from simprod.credentials import Guard, guard_from_env
from simprod.service import (
    JSON,
    Metrics,
    Request,
    Response,
    Route,
    Service,
    StateFile,
    env_float,
    log,
    number,
    restart_route,
    run,
    state_from_env,
)

NAME = "notifications"


class Notifications:
    """Sends (sleeps for) one notification per request."""

    def __init__(
        self,
        service_s: float,
        metrics: Metrics,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        state: StateFile | None = None,
        wall: Callable[[], float] = time.time,
        rng: random.Random | None = None,
    ) -> None:
        self.service_s = service_s
        self.rng = rng or random.Random()
        self.metrics = metrics
        self.sleep, self.clock, self.wall = sleep, clock, wall
        self.state = state
        self.lock = threading.Lock()
        # After a restart the slowdown goes on: it is the upstream that is slow, not this process.
        saved = state.load() if state else {}
        self.extra_s = float(saved.get("extra_s", 0.0))
        self.share = float(saved.get("share", 1.0))  # the share of notifications the slowdown hits
        self.until = clock() + max(0.0, float(saved.get("until_wall", 0.0)) - wall())
        metrics.counter("notifications_sent_total", "Notifications sent")
        metrics.histogram("notifications_send_ms", "Time to send one notification")

    def delay_s(self) -> float:
        """The injected delay in force now."""
        with self.lock:
            return self.extra_s if self.clock() < self.until else 0.0

    def notify(self, req: Request) -> Response:
        """POST /notify {id, key}: one notification; a slowdown on a share hits each one with that chance."""
        if not isinstance(req.body.get("key"), str):
            return Response(400, {"error": "need key (string)"})
        started = self.clock()
        with self.lock:
            share = self.share
        hit = share >= 1.0 or self.rng.random() < share
        self.sleep(self.service_s + (self.delay_s() if hit else 0.0))
        self.metrics.inc("notifications_sent_total")
        self.metrics.observe("notifications_send_ms", (self.clock() - started) * 1000)
        return Response(200, {"sent": req.body.get("id")})

    def set_fault(self, req: Request) -> Response:
        """POST /fault {kind: slowdown, extra_ms, seconds, share?}: notifications take longer for a while.

        `share` (0 < share <= 1, default 1) is the chance each notification is slowed.
        """
        b = req.body
        extra_ms, seconds = number(b.get("extra_ms")), number(b.get("seconds"))
        share = number(b.get("share", 1.0))
        if (
            b.get("kind") != "slowdown"
            or extra_ms is None
            or extra_ms < 0
            or seconds is None
            or seconds <= 0
            or share is None
            or not 0 < share <= 1
        ):
            return Response(400, {"error": "need kind=slowdown, extra_ms >= 0, seconds > 0 and 0 < share <= 1"})
        with self.lock:
            self.extra_s, self.until, self.share = extra_ms / 1000, self.clock() + seconds, share
        self._save(seconds)
        log(NAME, "fault_set", kind="slowdown", extra_ms=extra_ms, seconds=seconds, share=share, actor=req.actor)
        return Response(200, self.fault_state())

    def clear_fault(self, req: Request) -> Response:
        """POST /fault/clear: end the slowdown now."""
        with self.lock:
            self.extra_s, self.until, self.share = 0.0, 0.0, 1.0
        self._save(0.0)
        log(NAME, "fault_cleared", actor=req.actor)
        return Response(200, self.fault_state())

    def _save(self, seconds: float) -> None:
        """Keep the slowdown, with its end in wall-clock time, across a restart."""
        if self.state:
            with self.lock:
                extra, share = self.extra_s, self.share
            self.state.save({"extra_s": extra, "share": share, "until_wall": self.wall() + seconds})

    def fault_state(self) -> JSON:
        """The fault in force, for the inspector."""
        extra = self.delay_s()
        with self.lock:
            share = self.share
        return {
            "active": extra > 0,
            "kind": "slowdown" if extra > 0 else None,
            "extra_ms": round(extra * 1000),
            "share": share if extra > 0 else None,
        }


def build(
    n: Notifications, exit: Callable[[int], None] | None = None, guard: Guard | None = None
) -> tuple[Service, Service]:
    """The public service, whose actions `guard` checks, and the sealed admin service."""
    restart = restart_route(NAME) if exit is None else restart_route(NAME, exit=exit)
    public = Service(
        NAME,
        [
            Route(
                "POST",
                "/notify",
                n.notify,
                "Send one notification",
                body={
                    "type": "object",
                    "required": ["key"],
                    "properties": {"key": {"type": "string"}, "id": {"type": "string"}},
                },
            ),
            restart,
        ],
        metrics=n.metrics,
        guard=guard,
    )
    admin = Service(
        f"{NAME}-admin",
        [
            Route("GET", "/fault", lambda r: Response(200, n.fault_state()), "The fault in force"),
            Route(
                "POST",
                "/fault",
                n.set_fault,
                "Slow notifications, or a share",
                body={"type": "object", "required": ["kind"]},
            ),
            Route("POST", "/fault/clear", n.clear_fault, "End the fault"),
        ],
        public_url="http://notifications:9000",
    )
    return public, admin


def main() -> None:
    """Container entry point."""
    n = Notifications(env_float("NOTIFY_SERVICE_MS", 5) / 1000, Metrics(), state=state_from_env())
    guard = guard_from_env()
    log(NAME, "guard", on=guard is not None)
    public, admin = build(n, guard=guard)
    run((public, 8000), (admin, int(env_float("ADMIN_PORT", 9000))))


if __name__ == "__main__":
    main()

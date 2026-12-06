"""The broker: a message queue between the gateway and the ledger, for the queue path.

    gateway ──► POST /request {body, key, wait_ms}        (public port 8000)
                  │ partition = crc32(key) % PARTITIONS: one line per ledger shard
                  │ that line at LIMIT: 503 at once (shed)
                  │ else the message waits in its line, oldest first
                  ▼
    ledger's consumers ◄── POST /pull {partition, wait_ms} (consumer port 8001)
                  │ the oldest message of that line, held for VISIBILITY_S
                  │ not acknowledged by then: back at the head of its line (redelivered)
                  ▼
    ledger's consumers ──► POST /ack {id, status, body}
                  │ the answer goes back to the gateway's /request, if it is still waiting
                  ▼
    gateway ◄── the ledger's status and body | 504 when wait_ms passed first

Why a queue changes where a failure shows
    On the direct path the gateway waits on the ledger's own socket, so a slow
    ledger is a slow ledger in its own metrics, at once. Through the broker the
    ledger only pulls work: a slow ledger answers no request of its own, its
    request counters stay clean, and the slowdown shows first as its line
    growing older, then as the gateway's timeouts. The failure starts in one
    service and surfaces in two others, later. That is the case a rule reading
    "the deepest failing service" gets wrong, and production systems with
    queues give it every day.

Why one line per shard
    The partition is chosen from the payment's key with the ledger's own shard
    function, so each line feeds one shard, as a log partitioned by key feeds
    one consumer group member in production. With one shared line, consumers
    holding a hot shard's messages would wait on its one slot and starve the
    other shards: a hot key would fail every customer instead of its shard's.
    Partitioning keeps a fault's reach the same on both paths, and each line's
    LIMIT matches the shard's own waiting line.

Why the request waits for its answer
    A payment needs the ledger's answer (written, refused, disk full) before
    the customer can be told. Request and reply over a queue is how that is
    done in production: the caller publishes with a reply address and waits up
    to its timeout. Here the reply address is the waiting request itself. When
    the caller gives up, its message stays in line and is still written, for
    nobody, exactly as the ledger finishes an abandoned write on the direct
    path: so a retry storm outlives its slowdown on both paths.

Delivery: at least once
    A pulled message is held for VISIBILITY_S. A consumer that dies or stalls
    past it never acknowledges, so the message goes back to the head of its
    line and is delivered again. The ledger keeps each message id it has
    written and answers a second delivery without writing twice (ledger.py).
    The gateway's own retries are new messages, written again, as on the
    direct path.

Why the consumer side has its own port
    Every service is judged by the requests on its public port. Consumers
    long-poll: an empty pull waits up to its wait_ms, and counted there it
    would make a healthy broker look slow. A real broker serves consumers on
    their own protocol port, apart from the requests that carry the traffic.

What changes at scale
    One process holds the lines in memory: a restart loses every message, and
    one lock orders every operation. A production broker persists and
    replicates its log, spreads partitions over machines, and expires messages
    by a time to live. The trade-off is ADR 12-01, Part 9.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import itertools
import threading
import time
import zlib

from simprod.service import (
    JSON,
    Labels,
    Metrics,
    Request,
    Response,
    Route,
    Service,
    count,
    env_float,
    log,
    run,
)

NAME = "broker"
PARTITIONS = 4  # one line per ledger shard (LEDGER_SHARDS)
LIMIT = 100  # messages in one line before a publish to it is shed: a shard's own waiting line (LEDGER_QUEUE_LIMIT)
VISIBILITY_S = 5.0  # how long a pulled message is held before it is delivered again
MAX_WAIT_MS = 30_000  # the longest a request or a pull may wait
WAKE_S = 0.5  # a waiting pull looks for expired holds at least this often
CONSUMER_PORT = 8001  # where consumers pull and acknowledge, apart from the traffic on 8000


def partition_of(key: str, partitions: int) -> int:
    """The line a key's messages go to: the ledger's shard function (ledger.shard_of), so each line feeds one shard."""
    return zlib.crc32(key.encode()) % partitions


@dataclass
class Message:
    """One message: what the gateway sent, its line, when, and the answer once a consumer acknowledges it."""

    id: str
    body: JSON
    partition: int
    enqueued: float
    deliveries: int = 0
    held_until: float = 0.0
    answered: threading.Event = field(default_factory=threading.Event)
    answer: tuple[int, JSON] | None = None


class Broker:
    """The lines, the messages held by consumers, and their counters. Clock is injected for tests."""

    def __init__(
        self,
        metrics: Metrics,
        partitions: int = PARTITIONS,
        limit: int = LIMIT,
        visibility_s: float = VISIBILITY_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.metrics, self.limit, self.visibility_s, self.clock = metrics, limit, visibility_s, clock
        self.lines: list[deque[Message]] = [deque() for _ in range(partitions)]
        self.held: dict[str, Message] = {}
        self.cond = threading.Condition()
        self._ids = itertools.count(1)
        metrics.counter("broker_published_total", "Messages offered, by partition and outcome (ok, shed)")
        metrics.counter("broker_delivered_total", "Messages handed to a consumer, redeliveries included")
        metrics.counter("broker_redelivered_total", "Messages delivered again after a consumer held them too long")
        metrics.counter("broker_acked_total", "Messages a consumer acknowledged")
        metrics.counter("broker_expired_waits_total", "Requests that gave up before their message was answered")
        metrics.gauge("broker_depth", "Messages waiting in line, by partition", self._depths)
        metrics.gauge("broker_held", "Messages held by consumers, not yet acknowledged", self._held)
        metrics.gauge("broker_oldest_age_ms", "Age of each line's oldest message, 0 when it is empty", self._ages)

    def _depths(self) -> Mapping[Labels, float]:
        """Messages in each line, read at scrape time."""
        with self.cond:
            return {(("partition", str(i)),): float(len(line)) for i, line in enumerate(self.lines)}

    def _held(self) -> Mapping[Labels, float]:
        """Messages held by consumers, read at scrape time."""
        with self.cond:
            return {(): float(len(self.held))}

    def _ages(self) -> Mapping[Labels, float]:
        """How long each line's head has waited, read at scrape time."""
        now = self.clock()
        with self.cond:
            heads = [line[0].enqueued if line else None for line in self.lines]
        return {
            (("partition", str(i)),): 0.0 if head is None else round((now - head) * 1000, 1)
            for i, head in enumerate(heads)
        }

    def _requeue_expired(self) -> None:
        """Put every held message whose hold ran out back at the head of its line. Call with the lock held."""
        now = self.clock()
        late = [m for m in self.held.values() if m.held_until <= now]
        for m in sorted(late, key=lambda m: m.enqueued, reverse=True):  # the oldest ends up first
            del self.held[m.id]
            self.lines[m.partition].appendleft(m)
            self.metrics.inc("broker_redelivered_total")
        if late:
            self.cond.notify_all()

    def request(self, req: Request) -> Response:
        """POST /request {body, key, wait_ms}: put `body` in its key's line and wait for the answer, at most wait_ms."""
        body, key, wait_ms = req.body.get("body"), req.body.get("key"), count(req.body.get("wait_ms"))
        if not isinstance(body, dict) or not isinstance(key, str) or wait_ms is None or not 0 < wait_ms <= MAX_WAIT_MS:
            return Response(400, {"error": f"need body (an object), key (a string) and wait_ms (1 to {MAX_WAIT_MS})"})
        partition = partition_of(key, len(self.lines))
        labels = {"partition": str(partition)}
        with self.cond:
            line = self.lines[partition]
            if len(line) >= self.limit:
                self.metrics.inc("broker_published_total", {**labels, "outcome": "shed"})
                return Response(503, {"error": "queue full", "partition": partition})
            msg = Message(f"m{next(self._ids)}", body, partition, self.clock())
            line.append(msg)
            self.metrics.inc("broker_published_total", {**labels, "outcome": "ok"})
            self.cond.notify_all()
        if not msg.answered.wait(wait_ms / 1000) or msg.answer is None:
            self.metrics.inc("broker_expired_waits_total")
            return Response(504, {"error": "no answer in time", "message": msg.id})
        status, answer = msg.answer
        return Response(status, answer)

    def pull(self, req: Request) -> Response:
        """POST /pull {partition, wait_ms}: the oldest message of that line, held for this consumer, or none."""
        partition, wait_ms = count(req.body.get("partition")), count(req.body.get("wait_ms"))
        if (
            partition is None
            or not 0 <= partition < len(self.lines)
            or wait_ms is None
            or not 0 <= wait_ms <= MAX_WAIT_MS
        ):
            return Response(
                400, {"error": f"need partition (0 to {len(self.lines) - 1}) and wait_ms (0 to {MAX_WAIT_MS})"}
            )
        deadline = self.clock() + wait_ms / 1000
        with self.cond:
            while True:
                self._requeue_expired()
                line = self.lines[partition]
                if line:
                    msg = line.popleft()
                    msg.deliveries += 1
                    msg.held_until = self.clock() + self.visibility_s
                    self.held[msg.id] = msg
                    self.metrics.inc("broker_delivered_total")
                    return Response(200, {"messages": [{"id": msg.id, "body": msg.body, "deliveries": msg.deliveries}]})
                left = deadline - self.clock()
                if left <= 0:
                    return Response(200, {"messages": []})
                self.cond.wait(min(left, WAKE_S))

    def ack(self, req: Request) -> Response:
        """POST /ack {id, status, body}: the consumer's answer; it reaches the request if that still waits."""
        mid, status, body = req.body.get("id"), count(req.body.get("status")), req.body.get("body")
        if not isinstance(mid, str) or status is None or not 100 <= status <= 599 or not isinstance(body, dict):
            return Response(400, {"error": "need id, status (100 to 599) and body (an object)"})
        with self.cond:
            msg = self.held.pop(mid, None)
        if msg is None:  # already acknowledged, or its hold ran out and it went back in line
            return Response(404, {"error": "not held", "id": mid})
        msg.answer = (status, body)
        msg.answered.set()
        self.metrics.inc("broker_acked_total")
        return Response(200, {"id": mid})


def build(broker: Broker) -> tuple[Service, Service]:
    """The public service (requests) and the consumer service (pull, ack), each with its own HTTP counters."""
    public = Service(
        NAME,
        [
            Route(
                "POST",
                "/request",
                broker.request,
                "Put a message in its key's line and wait for its answer",
                body={"type": "object", "required": ["body", "key", "wait_ms"]},
                responses={200: "The consumer's answer", 503: "Queue full", 504: "No answer in time"},
            )
        ],
        metrics=broker.metrics,
    )
    consumer = Service(
        f"{NAME}-consumer",
        [
            Route(
                "POST",
                "/pull",
                broker.pull,
                "The oldest message of one line, held for this consumer",
                body={"type": "object", "required": ["partition", "wait_ms"]},
            ),
            Route(
                "POST",
                "/ack",
                broker.ack,
                "Answer a held message",
                body={"type": "object", "required": ["id", "status", "body"]},
            ),
        ],
        public_url=f"http://broker:{CONSUMER_PORT}",
    )
    return public, consumer


def main() -> None:
    """Container entry point. Settings come from the environment (docker-compose.yml)."""
    broker = Broker(
        Metrics(),
        partitions=int(env_float("BROKER_PARTITIONS", PARTITIONS)),
        limit=int(env_float("BROKER_LIMIT", LIMIT)),
        visibility_s=env_float("BROKER_VISIBILITY_S", VISIBILITY_S),
    )
    log(NAME, "config", partitions=len(broker.lines), limit=broker.limit, visibility_s=broker.visibility_s)
    public, consumer = build(broker)
    run((public, 8000), (consumer, CONSUMER_PORT))


if __name__ == "__main__":
    main()

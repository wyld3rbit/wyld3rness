"""Tests for simprod/broker.py and the asynchronous path: request and reply, shedding, redelivery, writing once."""

import threading
import time

from simprod.broker import Broker, build, partition_of
from simprod.gateway import Gateway, Policy, through_queue
from simprod.ledger import Consumer, Ledger, shard_of
from simprod.service import Metrics, Request

KEY = "acct-0001"
PART = partition_of(KEY, 4)


def broker(**kw) -> Broker:
    return Broker(Metrics(), **kw)


def call(b: Broker):
    """A Caller onto `b`'s routes, as the network would carry them."""
    routes = {"/request": b.request, "/pull": b.pull, "/ack": b.ack}

    def send(method, path, body, timeout_s):
        resp = routes[path](Request(body, {}))
        return resp.status, resp.body

    return send


def answer_next(b: Broker, status: int = 200, body: dict | None = None) -> threading.Thread:
    """A consumer that pulls one message and acknowledges it with `status`."""

    def run() -> None:
        msg = b.pull(Request({"partition": PART, "wait_ms": 2000}, {})).body["messages"][0]
        b.ack(Request({"id": msg["id"], "status": status, "body": body or {"seen": msg["body"]}}, {}))

    t = threading.Thread(target=run)
    t.start()
    return t


def test_a_request_gets_the_consumers_answer() -> None:
    b = broker()
    t = answer_next(b, 200, {"shard": 2})
    resp = b.request(Request({"body": {"key": "acct-0001"}, "key": KEY, "wait_ms": 2000}, {}))
    t.join()
    assert (resp.status, resp.body) == (200, {"shard": 2})
    assert b.metrics.value("broker_acked_total") == 1


def test_the_ledgers_refusal_reaches_the_caller_unchanged() -> None:
    b = broker()
    t = answer_next(b, 507, {"error": "shard disk full"})
    assert b.request(Request({"body": {}, "key": KEY, "wait_ms": 2000}, {})).status == 507
    t.join()


def test_no_answer_in_time_is_504_and_the_message_stays_in_line() -> None:
    b = broker()
    resp = b.request(Request({"body": {"key": "k"}, "key": KEY, "wait_ms": 20}, {}))
    assert resp.status == 504 and len(b.lines[PART]) == 1  # still written later, for nobody
    assert b.metrics.value("broker_expired_waits_total") == 1


def test_a_full_line_sheds_at_once() -> None:
    b = broker(limit=1)
    threading.Thread(target=b.request, args=(Request({"body": {}, "key": KEY, "wait_ms": 200}, {}),)).start()
    time.sleep(0.05)
    assert b.request(Request({"body": {}, "key": KEY, "wait_ms": 200}, {})).status == 503
    assert b.metrics.value("broker_published_total", {"partition": str(PART), "outcome": "shed"}) == 1


def test_a_message_held_past_its_hold_is_delivered_again_first() -> None:
    now = [0.0]
    b = broker(visibility_s=5.0, clock=lambda: now[0])
    threading.Thread(target=b.request, args=(Request({"body": {"n": 1}, "key": KEY, "wait_ms": 500}, {}),)).start()
    time.sleep(0.05)
    first = b.pull(Request({"partition": PART, "wait_ms": 0}, {})).body["messages"][0]
    assert b.pull(Request({"partition": PART, "wait_ms": 0}, {})).body["messages"] == []  # held, not in line
    now[0] = 6.0
    again = b.pull(Request({"partition": PART, "wait_ms": 0}, {})).body["messages"][0]
    assert again["id"] == first["id"] and again["deliveries"] == 2
    assert b.ack(Request({"id": first["id"], "status": 200, "body": {}}, {})).status == 200
    assert b.ack(Request({"id": first["id"], "status": 200, "body": {}}, {})).status == 404


def test_the_age_of_the_line_is_measured_from_its_oldest_message() -> None:
    now = [10.0]
    b = broker(clock=lambda: now[0])
    threading.Thread(target=b.request, args=(Request({"body": {}, "key": KEY, "wait_ms": 300}, {}),)).start()
    time.sleep(0.05)
    now[0] = 12.5
    assert b._ages()[(("partition", str(PART)),)] == 2500.0


def test_consumers_are_served_on_their_own_port_with_their_own_counters() -> None:
    b = broker()
    public, consumer = build(b)
    assert ("POST", "/request") in public.routes and ("POST", "/pull") not in public.routes
    assert {("POST", "/pull"), ("POST", "/ack")} <= set(consumer.routes)
    assert consumer.metrics is not public.metrics  # an empty pull's wait never makes the broker look slow


def test_bad_input_is_refused() -> None:
    b = broker()
    assert b.request(Request({"body": "x", "key": KEY, "wait_ms": 10}, {})).status == 400
    assert b.request(Request({"body": {}, "key": KEY, "wait_ms": 0}, {})).status == 400
    assert b.request(Request({"body": {}, "wait_ms": 10}, {})).status == 400  # no key: no line
    assert b.pull(Request({"partition": 0, "wait_ms": -1}, {})).status == 400
    assert b.pull(Request({"partition": 4, "wait_ms": 0}, {})).status == 400
    assert b.ack(Request({"id": "m1", "status": 99, "body": {}}, {})).status == 400


def test_the_ledger_writes_a_redelivered_message_once() -> None:
    ledger = Ledger(shards=4, workers=1, service_s=0.0, queue_limit=100, metrics=Metrics())
    messages = [{"id": "m1", "body": {"key": "acct-0001", "amount_cents": 1, "credential": "gen-1"}}] * 2
    acks = []

    def fake(method, path, body, timeout_s):
        if path == "/pull":
            return 200, {"messages": [messages.pop(0)] if messages else []}
        acks.append(body)
        return 200, {}

    consumer = Consumer(ledger, fake)
    consumer.once(), consumer.once()
    assert (
        ledger.metrics.value("ledger_writes_total", {"shard": "0", "outcome": "ok"})
        + sum(ledger.metrics.value("ledger_writes_total", {"shard": str(s), "outcome": "ok"}) for s in (1, 2, 3))
        == 1
    )
    assert [a["status"] for a in acks] == [200, 200]
    assert ledger.metrics.value("ledger_consumed_total", {"outcome": "repeat"}) == 1


def test_end_to_end_a_payment_goes_through_the_queue_and_a_credential_does_not() -> None:
    b = broker()
    ledger = Ledger(shards=4, workers=1, service_s=0.0, queue_limit=100, metrics=Metrics())
    consumer = Consumer(ledger, call(b))
    direct = []

    def ledger_itself(method, path, body, timeout_s):
        direct.append(path)
        return 200, {"credential": "gen-2"}

    gw = Gateway(ledger_itself, lambda *a: (200, {}), Policy(2.0, 0), Metrics(), writes=through_queue(call(b)))
    t = threading.Thread(target=consumer.once, kwargs={"partition": PART, "wait_ms": 2000})
    t.start()
    assert gw.pay(Request({"key": "acct-0001", "amount_cents": 100}, {})).status == 200
    t.join()
    gw.rotate_credential(Request({"credential": None}, {}))
    assert direct == ["/credentials"]
    assert gw._queued() == {(): 1.0}


def test_the_queues_timeout_counts_as_a_timeout_and_is_retried() -> None:
    answers = [(504, {}), (200, {"shard": 0})]
    gw = Gateway(
        lambda *a: (200, {}), lambda *a: (200, {}), Policy(0.5, 3), Metrics(), writes=lambda *a: answers.pop(0)
    )
    resp = gw.pay(Request({"key": "acct-0001", "amount_cents": 100}, {}))
    assert resp.status == 200 and resp.body["attempts"] == 2
    assert gw.metrics.value("gateway_ledger_attempts_total", {"outcome": "timeout"}) == 1


def test_through_queue_waits_the_timeout_and_the_client_a_margin_longer() -> None:
    seen = []
    through_queue(lambda *a: seen.append(a) or (200, {}))("POST", "/entries", {"key": KEY}, 0.5)
    assert seen == [("POST", "/request", {"body": {"key": KEY}, "key": KEY, "wait_ms": 500}, 1.0)]


def test_each_line_feeds_one_shard_and_a_full_line_leaves_the_others_open() -> None:
    assert all(partition_of(f"acct-{i:04d}", 4) == shard_of(f"acct-{i:04d}", 4) for i in range(200))
    b = broker(limit=1)
    other = next(f"acct-{i:04d}" for i in range(200) if partition_of(f"acct-{i:04d}", 4) != PART)
    threading.Thread(target=b.request, args=(Request({"body": {}, "key": KEY, "wait_ms": 200}, {}),)).start()
    time.sleep(0.05)
    assert b.request(Request({"body": {}, "key": KEY, "wait_ms": 10}, {})).status == 503
    assert b.request(Request({"body": {}, "key": other, "wait_ms": 10}, {})).status == 504  # in its own line


def test_a_redelivery_during_the_first_write_is_skipped_not_written_again() -> None:
    ledger = Ledger(shards=4, workers=1, service_s=0.0, queue_limit=100, metrics=Metrics())
    consumer = Consumer(ledger, lambda *a: (200, {"messages": [{"id": "m1", "body": {"key": KEY}}]}))
    consumer.writing.add("m1")  # the first delivery is being written on another thread
    consumer.once(PART, 0)
    assert ledger.metrics.value("ledger_consumed_total", {"outcome": "new"}) == 0

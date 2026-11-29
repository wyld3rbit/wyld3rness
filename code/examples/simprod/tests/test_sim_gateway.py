"""Tests for simprod/gateway.py: retries as shipped, backoff with a budget, rate caps, the actions."""

import random

from simprod.gateway import Gateway, Policy, RetryBudget, TokenBucket, build
from simprod.service import Metrics, Request


class FakeLedger:
    """Answers from a script: a status, or 'timeout' to raise OSError. Records every call."""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls = 0

    def __call__(self, method, path, body, timeout_s):
        self.calls += 1
        step = self.script.pop(0) if self.script else 200
        if step == "timeout":
            raise OSError("timed out")
        return step, {"shard": 1}


def notify_ok(method, path, body, timeout_s):
    return 200, {}


def gateway(script: list, backoff: bool = False, retries: int = 3, now=None) -> tuple[Gateway, FakeLedger, list]:
    fake = FakeLedger(script)
    slept: list[float] = []
    clock = now or (lambda: 0.0)
    gw = Gateway(
        fake, notify_ok, Policy(0.5, retries, backoff), Metrics(), clock=clock, sleep=slept.append, rng=random.Random(1)
    )
    return gw, fake, slept


def pay(gw: Gateway, key: str = "acct-0001"):
    return gw.pay(Request({"key": key, "amount_cents": 100}, {}))


def test_as_shipped_a_timeout_is_retried_at_once() -> None:
    """The misconfiguration: no wait between tries, so one request becomes up to four writes."""
    gw, fake, slept = gateway(["timeout", "timeout", "timeout", "timeout"])
    resp = pay(gw)
    assert resp.status == 504 and fake.calls == 4 and slept == []
    assert gw.metrics.value("gateway_retries_total") == 3


def test_a_retry_that_succeeds_returns_the_attempt_count() -> None:
    gw, fake, _ = gateway(["timeout", 200])
    resp = pay(gw)
    assert resp.status == 200 and resp.body["attempts"] == 2 and fake.calls == 2


def test_a_shed_write_ends_in_503_and_a_client_error_is_not_retried() -> None:
    gw, _, _ = gateway([503, 503, 503, 503])
    assert pay(gw).status == 503
    gw, fake, _ = gateway([400])
    assert pay(gw).status == 400 and fake.calls == 1


def test_backoff_waits_with_jitter_and_the_budget_caps_retries() -> None:
    """With backoff on, sustained failure costs at most the budget: about 10% extra writes."""
    gw, fake, slept = gateway(["timeout"] * 10_000, backoff=True)
    for _ in range(200):
        pay(gw)
    retries = gw.metrics.value("gateway_retries_total")
    assert slept and all(0 <= s <= 1.0 for s in slept)
    assert retries <= 10 + 0.1 * 200 + 1  # the saved-up burst plus what 200 requests earned
    assert gw.metrics.value("gateway_retries_denied_total") > 0
    assert fake.calls == 200 + retries


def test_the_backoff_action_and_its_undo() -> None:
    gw, _, _ = gateway([])
    assert gw.set_backoff(Request({"enabled": True}, {})).body == {"backoff": True, "was": False}
    assert gw.policy.backoff
    assert gw.set_backoff(Request({"enabled": False}, {})).body == {"backoff": False, "was": True}
    assert gw.set_backoff(Request({"enabled": "yes"}, {})).status == 400


def test_a_rate_cap_throttles_one_key_and_its_undo_removes_it() -> None:
    now = [0.0]
    gw, fake, _ = gateway([], now=lambda: now[0])
    gw.set_rate_cap(Request({"key": "acct-hot", "rps": 2}, {}))
    statuses = [pay(gw, "acct-hot").status for _ in range(5)]
    assert statuses.count(200) == 2 and statuses.count(429) == 3  # a burst of 2, then capped
    assert pay(gw, "acct-cold").status == 200  # other keys untouched
    assert fake.calls == 3  # capped requests never reach the ledger
    now[0] = 1.0
    assert pay(gw, "acct-hot").status == 200  # refilled at 2 a second
    undo = gw.set_rate_cap(Request({"key": "acct-hot", "rps": None}, {}))
    assert undo.body == {"key": "acct-hot", "rps": None, "was": 2.0}
    assert all(pay(gw, "acct-hot").status == 200 for _ in range(5))


def test_a_bad_rate_cap_is_refused() -> None:
    gw, _, _ = gateway([])
    assert gw.set_rate_cap(Request({"key": "k", "rps": 0}, {})).status == 400
    assert gw.set_rate_cap(Request({"rps": 1}, {})).status == 400


def test_token_bucket_and_retry_budget() -> None:
    now = [0.0]
    b = TokenBucket(1.0, 1.0, lambda: now[0])
    assert b.take() and not b.take()
    now[0] = 1.0
    assert b.take()
    budget = RetryBudget(ratio=0.5, cap=1.0)
    assert budget.spend() and not budget.spend()
    budget.earn()
    budget.earn()
    assert budget.spend()


def test_the_actions_are_routes_marked_as_actions() -> None:
    s, admin = build(gateway([])[0], exit=lambda code: None)
    actions = {path for (method, path), r in s.routes.items() if r.action}
    assert actions == {
        "/actions/backoff",
        "/actions/rate-cap",
        "/actions/restart",
        "/actions/rollback",
        "/actions/rollforward",
        "/actions/notify-async",
        "/actions/rotate-credential",
        "/actions/pool-size",
    }
    assert not any(r.action for r in admin.routes.values())


def test_booleans_infinity_and_odd_keys_are_refused() -> None:
    gw, fake, _ = gateway([])
    assert gw.set_rate_cap(Request({"key": "k", "rps": True}, {})).status == 400
    assert gw.set_rate_cap(Request({"key": "k", "rps": float("inf")}, {})).status == 400
    assert gw.set_rate_cap(Request({"key": 'a"b', "rps": 1}, {})).status == 400
    assert gw.pay(Request({"key": "k", "amount_cents": True}, {})).status == 400
    assert fake.calls == 0


def test_top_keys_show_the_noisy_tenant_and_forget_old_traffic() -> None:
    now = [100.0]
    gw, _, _ = gateway([], now=lambda: now[0])
    for _ in range(50):
        pay(gw, "acct-noisy")
    for i in range(10):
        pay(gw, f"acct-{i:04d}")
    assert gw.top.top() == []  # the second in progress is not counted yet
    now[0] = 101.0
    top = gw.top.top()
    assert top[0] == ("acct-noisy", 5.0)  # 50 requests over a 10 s window
    assert 'gateway_top_keys_rps{key="acct-noisy"} 5' in gw.metrics.render()
    now[0] = 111.0
    assert gw.top.top() == []  # the window moved past them


def test_a_capped_key_still_shows_in_top_keys() -> None:
    now = [0.0]
    gw, _, _ = gateway([], now=lambda: now[0])
    gw.set_rate_cap(Request({"key": "acct-hot", "rps": 1}, {}))
    for _ in range(20):
        pay(gw, "acct-hot")
    now[0] = 1.0
    assert gw.top.top()[0][0] == "acct-hot"


def test_a_bad_config_push_is_logged_and_rolled_back_and_forward() -> None:
    gw, _, _ = gateway([])
    gw.wall = lambda: 1000.0
    assert gw.set_fault(Request({"kind": "config_push", "deploy_id": "d-1", "timeout_ms": 3}, {})).status == 200
    assert gw.policy.timeout_s == 0.003
    log = gw.deploy_log(Request({}, {})).body["deploys"]
    assert log == [
        {"id": "d-1", "at": 1000.0, "setting": "ledger_timeout_ms", "value": 3, "previous": 500.0, "rolled_back": False}
    ]
    assert gw.rollback(Request({"deploy_id": "d-1"}, {})).status == 200 and gw.policy.timeout_s == 0.5
    assert gw.rollback(Request({"deploy_id": "d-1"}, {})).status == 409
    assert gw.rollforward(Request({"deploy_id": "d-1"}, {})).status == 200 and gw.policy.timeout_s == 0.003
    assert gw.rollback(Request({"deploy_id": "nope"}, {})).status == 404


def test_a_leaked_pool_refuses_payments_until_it_is_raised() -> None:
    gw, fake, _ = gateway([])
    gw.pool.resize(2)
    gw.set_fault(Request({"kind": "leak", "connections": 2}, {}))
    gw.policy.timeout_s = 0.0  # no waiting: a free connection or none
    resp = pay(gw)
    assert resp.status == 503 and fake.calls == 0
    assert gw.metrics.value("gateway_payments_total", {"outcome": "nopool"}) == 1
    assert gw.set_pool_size(Request({"size": 4}, {})).body == {"size": 4, "was": 2}
    assert pay(gw).status == 200 and gw.pool.in_use == 2  # the leak stays; the payment's connection came back


def test_a_refused_credential_is_not_retried_and_a_new_one_fixes_it() -> None:
    gw, fake, _ = gateway([401])
    assert pay(gw).status == 401 and fake.calls == 1
    assert gw.metrics.value("gateway_payments_total", {"outcome": "refused"}) == 1

    def issuing(method, path, body, timeout_s):
        return (200, {"credential": "gen-2"}) if path == "/credentials" else (200, {"shard": 0})

    gw.ledger = issuing
    assert gw.rotate_credential(Request({"credential": None}, {})).body == {"credential": "gen-2", "was": "gen-1"}
    assert gw.rotate_credential(Request({"credential": "gen-1"}, {})).body == {"credential": "gen-1", "was": "gen-2"}
    assert gw.rotate_credential(Request({}, {})).status == 400


def test_every_write_carries_the_credential_in_force() -> None:
    seen = []

    def ledger(method, path, body, timeout_s):
        seen.append(body["credential"])
        return 200, {"shard": 0}

    gw = Gateway(ledger, notify_ok, Policy(0.5, 3, credential="gen-7"), Metrics())
    pay(gw)
    assert seen == ["gen-7"]


def test_queued_notifications_do_not_make_the_customer_wait() -> None:
    import threading

    release = threading.Event()
    sent = []

    def slow_notify(method, path, body, timeout_s):
        release.wait(5)
        sent.append(body["id"])
        return 200, {}

    gw = Gateway(lambda *a: (200, {"shard": 0}), slow_notify, Policy(0.5, 3), Metrics())
    gw.set_notify_async(Request({"enabled": True}, {}))
    assert pay(gw).status == 200 and sent == []  # answered before the notification went out
    release.set()
    for _ in range(100):
        if sent:
            break
        threading.Event().wait(0.01)
    assert len(sent) == 1


def test_in_line_notifications_wait_up_to_the_deployed_timeout() -> None:
    waited = []

    def notify(method, path, body, timeout_s):
        waited.append(timeout_s)
        return 200, {}

    gw = Gateway(lambda *a: (200, {"shard": 0}), notify, Policy(0.5, 3, notify_timeout_s=5.0), Metrics())
    pay(gw)
    assert waited == [5.0]


def test_the_new_actions_refuse_bad_input() -> None:
    gw, _, _ = gateway([])
    assert gw.set_pool_size(Request({"size": 0}, {})).status == 400
    assert gw.set_pool_size(Request({"size": True}, {})).status == 400
    assert gw.set_notify_async(Request({"enabled": "yes"}, {})).status == 400
    assert gw.set_fault(Request({"kind": "config_push", "deploy_id": "d-1", "timeout_ms": 0}, {})).status == 400
    assert gw.set_fault(Request({"kind": "leak", "connections": -1}, {})).status == 400
    assert gw.set_fault(Request({"kind": "nope"}, {})).status == 400


def test_a_full_shard_is_not_retried_and_counted_as_full() -> None:
    gw, fake, _ = gateway([507])
    assert pay(gw).status == 507 and fake.calls == 1
    assert gw.metrics.value("gateway_payments_total", {"outcome": "full"}) == 1


def test_a_restart_keeps_the_deploy_log_its_timeout_and_the_leak(tmp_path) -> None:
    from simprod.service import StateFile

    state = StateFile(tmp_path / "state.json")
    gw = Gateway(lambda *a: (200, {}), notify_ok, Policy(0.5, 3), Metrics(), pool_size=8, state=state)
    gw.set_fault(Request({"kind": "config_push", "deploy_id": "d-1", "timeout_ms": 3}, {}))
    gw.set_fault(Request({"kind": "leak", "connections": 6}, {}))
    gw.set_pool_size(Request({"size": 32}, {}))
    again = Gateway(lambda *a: (200, {}), notify_ok, Policy(0.5, 3), Metrics(), pool_size=8, state=state)
    assert again.policy.timeout_s == 0.003 and again.pool.leaked == 6 and [d.id for d in again.deploys] == ["d-1"]
    assert again.pool.size == 8  # what an action changed in memory returns to the deployed value
    again.rollback(Request({"deploy_id": "d-1"}, {}))
    third = Gateway(lambda *a: (200, {}), notify_ok, Policy(0.5, 3), Metrics(), state=state)
    assert third.policy.timeout_s == 0.5 and third.deploys[0].rolled_back


def test_no_worker_thread_until_a_notification_is_queued() -> None:
    gw, _, _ = gateway([])
    pay(gw)
    assert gw.worker is None


def test_a_deploy_can_be_backdated_through_the_fault_port_and_a_bad_time_is_refused() -> None:
    gw, _, _ = gateway([])
    body = {"kind": "config_push", "deploy_id": "d-old", "timeout_ms": 500, "at": 1000.0}
    assert gw.set_fault(Request(body, {})).status == 200
    assert gw.deploys[-1].at == 1000.0 and gw.deploys[-1].value == gw.deploys[-1].previous == 500
    assert gw.set_fault(Request({**body, "deploy_id": "d-x", "at": "yesterday"}, {})).status == 400

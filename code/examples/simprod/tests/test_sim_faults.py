"""Tests for simprod/faults.py: seeded storms, their fixes and wrong fixes, and injection."""

from dataclasses import asdict, replace

from simprod.faults import (
    BACKOFF_OFF,
    BACKOFF_ON,
    DEPLOYED_POOL,
    FAULTS_VERSION,
    KINDS,
    PARTIAL_KINDS,
    Admins,
    Storm,
    cap,
    cap_rps,
    inject,
    injection,
    main,
    quota,
    storms,
)


def test_storms_are_seeded_cycle_the_kinds_and_are_in_range() -> None:
    n = 3 * len(KINDS)
    a = storms(n, 200, seed=7)
    assert a == storms(n, 200, seed=7) and a != storms(n, 200, seed=8)
    assert [s.kind for s in a[: len(KINDS)]] == list(KINDS)
    assert {k: sum(s.kind == k for s in a) for k in KINDS} == {k: 3 for k in KINDS}
    service_ms = 2000 / 200
    for s in a:
        assert s.decoy.startswith("acct-") and s.decoy != s.key
        if s.kind == "retry_storm":
            assert 2 * service_ms <= s.extra_ms <= 5 * service_ms and 5 <= s.trigger_s <= 15 and s.key == ""
        elif s.kind in ("hot_shard", "compound"):
            assert 0.5 * 200 <= s.rps <= 0.75 * 200 and s.key.startswith("acct-")
        elif s.kind == "config_push":
            assert 0.3 * service_ms <= s.timeout_ms <= 0.9 * service_ms and s.deploy_id == f"d-{s.id}"
        elif s.kind == "slow_dependency":
            assert 3500 <= s.extra_ms <= 6000
        elif s.kind == "pool_exhaustion":
            assert 6 <= s.connections <= DEPLOYED_POOL
        elif s.kind == "disk_full":
            assert 1 <= len(s.shards) <= 2 and all(0 <= x < 4 for x in s.shards)
    assert len({s.id for s in a}) == n


def test_a_storm_depends_only_on_its_seed_and_position_not_on_the_kinds_listed() -> None:
    """Every storm draws the same values whatever its kind, so the decoys do not move when kinds are added."""
    three = storms(6, 200, seed=4, kinds=KINDS[:3])
    eight = storms(6, 200, seed=4)
    assert [s.decoy for s in three] == [s.decoy for s in eight] and [s.seed for s in three] == [s.seed for s in eight]


def test_each_storm_deploys_the_gateway_its_fault_needs() -> None:
    by = {s.kind: s for s in storms(len(KINDS), 200, seed=1)}
    assert [by[k].gateway_backoff for k in ("retry_storm", "hot_shard", "compound")] == [False, True, False]
    assert all(by[k].gateway_backoff for k in KINDS[3:])
    assert by["slow_dependency"].gateway_env["GATEWAY_NOTIFY_TIMEOUT_MS"] == "5000"
    assert by["pool_exhaustion"].gateway_env["GATEWAY_POOL"] == str(DEPLOYED_POOL)
    assert by["config_push"].gateway_env == {
        "GATEWAY_BACKOFF": "1",
        "GATEWAY_NOTIFY_TIMEOUT_MS": "500",
        "GATEWAY_POOL": "1024",
        "GATEWAY_LEDGER_PATH": "direct",
    }
    queued = storms(len(KINDS), 200, seed=1, path="queue")
    assert {s.gateway_env["GATEWAY_LEDGER_PATH"] for s in queued} == {"queue"}
    assert [replace(s, path="direct") for s in queued] == list(by.values())  # same draws on both paths


def test_each_kind_has_one_fix_set_a_wrong_set_and_their_undos() -> None:
    retry, hot, compound = storms(3, 200, seed=1)
    c = cap_rps(200)
    assert c == 10.0
    assert retry.fix(200) == [BACKOFF_ON] and retry.undo_of_fix() == [BACKOFF_OFF]
    assert hot.fix(200) == [cap(hot.key, c)] and hot.undo_of_fix() == [cap(hot.key, None)]
    assert compound.fix(200) == [cap(compound.key, c), BACKOFF_ON]
    assert compound.undo_of_fix() == [BACKOFF_OFF, cap(compound.key, None)]
    # Every wrong fix caps the decoy, never the runaway; compound's adds the backoff it also needs.
    assert retry.wrong(200) == [cap(retry.decoy, c)] and hot.wrong(200) == [cap(hot.decoy, c)]
    assert compound.wrong(200) == [BACKOFF_ON, cap(compound.decoy, c)]
    for s in storms(len(KINDS), 200, seed=1):
        undo = s.undo_of_wrong()
        assert len(undo) == len(s.wrong(200)) and cap(s.decoy, None) in undo
        assert len(s.undo_of_fix()) == len(s.fix(200)) > 0


def test_the_new_kinds_fix_the_part_they_break_and_undo_to_the_deployed_value() -> None:
    by = {s.kind: s for s in storms(len(KINDS), 200, seed=1)}
    push = by["config_push"]
    assert push.fix(200) == [("/gateway/actions/rollback", {"deploy_id": push.deploy_id})]
    assert push.undo_of_fix() == [("/gateway/actions/rollforward", {"deploy_id": push.deploy_id})]
    assert by["slow_dependency"].fix(200) == [("/gateway/actions/notify-async", {"enabled": True})]
    assert by["expired_credential"].fix(200) == [("/gateway/actions/rotate-credential", {"credential": None})]
    assert by["expired_credential"].undo_of_fix() == [("/gateway/actions/rotate-credential", {"credential": "gen-1"})]
    assert by["pool_exhaustion"].fix(200) == [("/gateway/actions/pool-size", {"size": 32})]
    assert by["pool_exhaustion"].undo_of_fix() == [("/gateway/actions/pool-size", {"size": DEPLOYED_POOL})]
    disk = by["disk_full"]
    assert disk.fix(200) == [quota(x, 200.0) for x in disk.shards]
    assert disk.undo_of_fix() == [quota(x, 100.0) for x in reversed(disk.shards)]


def test_each_kind_is_injected_on_the_service_it_breaks() -> None:
    where = {s.kind: [svc for svc, _ in injection(s)] for s in storms(len(KINDS), 200, seed=1)}
    assert where["retry_storm"] == ["ledger"] and where["expired_credential"] == ["ledger"]
    assert where["hot_shard"] == where["compound"] == ["customers"]
    assert where["config_push"] == where["pool_exhaustion"] == ["gateway"]
    assert where["slow_dependency"] == ["notifications"]
    assert set(where["disk_full"]) == {"ledger"}


class Fake:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def call(self, method, path, body, timeout_s, headers=None):
        self.calls.append((method, path, body))
        return 200, {"active": True}


def test_inject_reaches_the_right_sealed_service() -> None:
    retry, hot, compound = storms(3, 200, seed=1)
    ledger, customers, gateway, notifications = Fake(), Fake(), Fake(), Fake()
    admins = Admins(ledger, customers, gateway, notifications)  # type: ignore[arg-type]
    for s in (retry, hot, compound):
        inject(s, admins)
    assert ledger.calls[0][2]["kind"] == "slowdown" and ledger.calls[0][2]["seconds"] == retry.trigger_s
    assert len(ledger.calls) == 1 and gateway.calls == notifications.calls == []
    assert customers.calls[0][2] == {"kind": "runaway", "key": hot.key, "rps": hot.rps, "seconds": 3600.0}
    assert customers.calls[1][2]["key"] == compound.key


def test_a_storm_round_trips_through_json(capsys, monkeypatch) -> None:
    import json

    from simprod import faults

    made = iter([Fake(), Fake(), Fake(), Fake()])
    monkeypatch.setattr(faults, "Upstream", lambda host, port: next(made))
    storm = Storm("s1-00", "disk_full", 5, "acct-0001", shards=(1, 3))
    assert main(["inject", json.dumps(asdict(storm))]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["injected"] == json.loads(json.dumps(asdict(storm))) and out["faults_version"] == FAULTS_VERSION
    assert len(out["state"]) == 2  # one answer per full shard


def test_a_partial_slow_dependency_slows_a_share_and_keeps_the_cause_and_the_fix() -> None:
    partial = storms(10, 200, seed=5, kinds=PARTIAL_KINDS, partial=True)
    full = storms(10, 200, seed=5, kinds=PARTIAL_KINDS)
    for p, f in zip(partial, full, strict=True):
        assert (p.kind, p.decoy, p.seed, p.extra_ms) == (f.kind, f.decoy, f.seed, f.extra_ms)
        assert p.fix(200) == f.fix(200)
        assert 0.06 <= p.share <= 0.09 and f.share == 1.0
        assert injection(p)[0][1]["share"] == p.share


def test_only_the_partial_kinds_have_a_partial_draw() -> None:
    import pytest

    with pytest.raises(ValueError, match="partial draw"):
        storms(8, 200, seed=5, partial=True)

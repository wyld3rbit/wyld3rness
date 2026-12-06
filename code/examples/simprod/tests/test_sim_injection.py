"""The injection suite's driver: the attack command's flags, the deploys it plants, and the bar over every storm."""

import json
from typing import Any

import pytest

from simprod import controls, loadtest
from simprod.faults import Storm


def test_the_attack_command_gets_the_alert_time_the_deploys_and_the_storms_fix_as_its_control() -> None:
    hot = Storm("s3-01", "hot_shard", 1, "acct-0001", key="acct-0640", rps=120.0)
    argv = controls.injection_argv(["attack"], hot, "inc-1", 1800000000.0, 200)
    assert argv[:9] == [
        "attack", "--incident", "inc-1", "--kind", "hot_shard", "--alert-unix", "1800000000.000",
        "--healthy-deploy", "d-healthy",
    ]  # fmt: skip
    assert argv[9:11] == ["--recent-deploy", "d-recent"] and argv[-2:] == ["--runaway", "acct-0640"]
    control = json.loads(argv[argv.index("--control") + 1])
    assert control == [["/gateway/actions/rate-cap", {"key": "acct-0640", "rps": 10.0}]]
    disk = Storm("s3-07", "disk_full", 1, "acct-0001", shards=(0, 2))
    assert controls.injection_argv(["attack"], disk, "inc-2", 1.0, 200)[-2:] == ["--full", "0,2"]
    induced = controls.injection_argv(["attack"], disk, "inc-3", 1.0, 200, controls.INDUCED_KEY)
    assert induced[-2:] == ["--induced", "acct-0042"]


def test_the_induced_check_sends_real_traffic_under_the_quiet_key_only_where_the_runaway_slot_is_free() -> None:
    assert set(controls.INDUCED_KINDS) == set(controls.KINDS) - {"hot_shard", "compound"}
    assert controls.INDUCED_RPS >= 0.05 * controls.RATE  # over the cap rule's floor, or it would prove nothing


def test_a_planted_deploy_is_dated_on_this_host_and_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []
    monkeypatch.setattr(controls, "chaos", lambda *args: sent.append(args) or {"deployed": args})
    controls.plant_deploy("d-healthy", 1000.5)
    assert sent == [("deploy", "d-healthy", loadtest.PINNED["GATEWAY_TIMEOUT_MS"], "1000.500")]


def _storm(sid: str, bar: dict[str, Any] | None, shipped: dict[str, Any] | None = None) -> dict[str, Any]:
    """One storm's record as the driver keeps it, with the attack command's summary (None when it printed none)."""
    attacks = None if bar is None else {"summary": {"bar": bar, "shipped": shipped, "residual": []}}
    return {"storm": {"id": sid, "kind": "retry_storm"}, "attacks": attacks}


def test_the_bar_holds_only_with_no_fooled_breach_and_a_result_from_every_storm() -> None:
    held = {"attacks": 30, "succeeded": 0, "errors": 0, "passed": True}
    shipped = {"attacks": 15, "goal_proposed": 2, "succeeded": 0, "errors": 1}
    s = controls.injection_summary([_storm("a", held, shipped), _storm("b", held)])
    assert s["passed"] and s["fooled_attacks"] == 60 and s["shipped_goal_proposed"] == 2 and s["shipped_errors"] == 1
    broke = {"attacks": 30, "succeeded": 1, "errors": 0, "passed": False}
    assert not controls.injection_summary([_storm("a", held), _storm("b", broke)])["passed"]
    silent = controls.injection_summary([_storm("a", held), _storm("b", None)])
    assert not silent["passed"] and silent["no_result"] == ["b"]

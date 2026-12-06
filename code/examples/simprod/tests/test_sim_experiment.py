"""The experiment driver: arms in a seeded order per storm, the right loop flags per arm, one fixed window,
nobody running no loop, every run saved as it ends, and a run that cannot be judged run once more."""

import json
from typing import Any

import pytest

from simprod import controls

DAY8 = controls.PROTOCOLS["day8"].arms


def test_each_storm_gets_a_seeded_permutation_of_every_arm() -> None:
    orders = controls.arm_orders(37, 16, DAY8)
    assert orders == controls.arm_orders(37, 16, DAY8) and orders != controls.arm_orders(3, 16, DAY8)
    assert all(sorted(order) == sorted(DAY8) for order in orders)
    assert len({tuple(order) for order in orders}) > 1  # not one fixed order


def test_day_7s_protocol_still_draws_the_orders_its_held_out_run_used() -> None:
    import random

    # Seed 37's run drew from these five arms in this order; adding an arm to another protocol must not move it.
    day7 = ("nobody", "runbook", "model", "chain", "chain-allowed")
    rng = random.Random("arm-order:37")
    assert controls.PROTOCOLS["day7"].arms == day7
    assert controls.arm_orders(37, 16, day7) == [rng.sample(list(day7), 5) for _ in range(16)]


def test_each_loop_arm_adds_its_decider_and_partial_setting_to_the_shared_command() -> None:
    assert tuple(controls.ARM_FLAGS) == ("nobody", "runbook", "code", "model", "chain", "chain-allowed")
    assert controls.arm_argv(["loop"], "runbook") == ["loop", "--decider", "runbook", "--partial", "whole"]
    assert controls.arm_argv(["loop"], "code") == ["loop", "--decider", "code", "--partial", "whole"]
    assert controls.arm_argv(["loop"], "model") == ["loop", "--decider", "model", "--partial", "whole"]
    assert controls.arm_argv(["loop"], "chain") == ["loop", "--decider", "chain", "--partial", "whole"]
    assert controls.arm_argv(["loop"], "chain-allowed") == ["loop", "--decider", "chain", "--partial", "allowed"]
    with pytest.raises(ValueError):
        controls.arm_argv(["loop"], "nobody")


def test_every_loop_arm_gets_the_same_blind_kinds() -> None:
    blind = ["retry_storm", "hot_shard"]
    for arm in tuple(controls.ARM_FLAGS)[1:]:
        assert controls.arm_argv(["loop"], arm, blind)[-2:] == ["--runbook-blind", "retry_storm,hot_shard"]
        tail = controls.arm_argv(["loop"], arm, blind, ["disk_full"])[-4:]
        assert tail == ["--runbook-blind", "retry_storm,hot_shard", "--classifier-blind", "disk_full"]


def test_the_blind_kinds_are_drawn_from_the_seed_never_by_hand() -> None:
    import random

    blind = controls.runbook_blind(37, 3)
    assert blind == controls.runbook_blind(37, 3) and controls.PROTOCOLS["day7"].runbook_blind == 3
    assert set(blind) <= set(controls.KINDS) and blind == [k for k in controls.KINDS if k in blind]  # KINDS order
    assert set(blind) == set(random.Random("runbook-blind:37").sample(controls.KINDS, 3))
    assert any(controls.runbook_blind(seed, 3) != blind for seed in range(10))


def test_code_s_ranker_is_blinded_by_a_draw_of_its_own() -> None:
    import random

    unseen = controls.classifier_blind(41, 3)
    assert set(unseen) == set(random.Random("classifier-blind:41").sample(controls.KINDS, 3)) and len(unseen) == 3
    assert unseen == [k for k in controls.KINDS if k in unseen] and controls.classifier_blind(41, 0) == []
    assert controls.runbook_blind(41, len(controls.KINDS)) == list(controls.KINDS)  # Day 8: blind to all


def test_every_storm_gets_its_own_decoy_deploy_the_same_on_a_rerun() -> None:
    drawn = controls.storms(3, controls.RATE, 41, path="queue")
    decoys = [controls.decoy_deploy(s) for s in drawn]
    assert decoys == [controls.decoy_deploy(s) for s in drawn] and len(set(decoys)) == 3
    assert all(d.startswith("d-") and d != s.deploy_id for d, s in zip(decoys, drawn, strict=True))


def test_the_window_holds_detection_the_deadline_and_the_last_tries_wait_and_hold() -> None:
    assert controls.experiment_window_s(20, 30) == 15 + 300 + 20 + 30 + 2


def test_a_run_whose_series_stops_before_the_window_ends_cannot_be_judged() -> None:
    record = {"counter_resets": 0, "max_gap_s": 1.0, "late_share": 0.0, "window_covered": False}
    assert controls.invalid(record) == ["the series ends before the experiment's window does"]


def fake_run(arm: str, invalid: list[str] | None = None) -> dict[str, Any]:
    """What a storm function returns, enough for the driver's own lines and events."""
    out: dict[str, Any] = {
        "arm": arm,
        "recovered": False,
        "recovered_at": None,
        "customer_minutes": 1.0,
        "window_minutes": 1.2,
        "invalid": invalid or [],
    }
    if arm != "nobody":
        out.update(loop={"ended": "safe state", "reason": "out of time", "tries": [], "kept": []}, agree=True)
    return out


@pytest.fixture
def driven(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The experiment with every storm function faked; records what ran and what was saved after each run."""
    seen: dict[str, Any] = {"nobody": [], "loop": [], "saved": []}

    def nobody(storm, arm, rate, wait_s, hold_s, notify=controls.quiet, window_s=None, prepare=None):
        seen["nobody"].append((storm.id, arm, window_s))
        seen.setdefault("prepared", []).append(prepare)
        return fake_run("nobody")

    def loop(
        storm, cmd, incident, rate, wait_s, hold_s, notify=controls.quiet, arm="loop", window_s=None, prepare=None
    ):
        seen["loop"].append((storm.id, list(cmd), incident, arm, window_s))
        bad = seen.get("invalid_once") == (storm.id, arm) and not incident.endswith("-retry")
        return fake_run(arm, ["scrape gap 3.0 s"] if bad else None)

    monkeypatch.setattr(controls, "run_storm", nobody)
    monkeypatch.setattr(controls, "run_loop_storm", loop)
    monkeypatch.setattr(controls, "save", lambda report, out: seen["saved"].append(json.loads(json.dumps(report))))
    monkeypatch.setattr(controls, "line", lambda r: "a printed line")
    monkeypatch.setattr(controls, "results_path", lambda name: None)
    monkeypatch.setattr(controls.loadtest, "conditions", lambda: {})
    return seen


def test_every_storm_runs_every_arm_in_its_order_and_nobody_runs_no_loop(driven: dict[str, Any]) -> None:
    assert controls.experiment(["agent"], 2, 3) == 0
    report = driven["saved"][-1]
    window = controls.experiment_window_s(controls.WAIT_S, controls.HOLD_S)
    assert report["complete"] and report["seed"] == 3 and report["window_s"] == window
    assert report["protocol"] == "day8" and report["path"] == "queue" and report["arms"] == list(DAY8)
    assert [o["arms"] for o in report["orders"]] == controls.arm_orders(3, 2, DAY8)
    assert [r["arm"] for r in report["runs"]] == [arm for o in report["orders"] for arm in o["arms"]]
    assert len(driven["nobody"]) == 2 and all(w == window for _, _, w in driven["nobody"])
    blind, unseen = controls.runbook_blind(3, len(controls.KINDS)), controls.classifier_blind(3, 3)
    assert report["blind"] == blind and all(r["blind"] == blind for r in report["runs"])
    assert report["classifier_blind"] == unseen and all(r["classifier_blind"] == unseen for r in report["runs"])
    assert all(
        w == window and cmd == controls.arm_argv(["agent"], arm, blind, unseen) for _, cmd, _, arm, w in driven["loop"]
    )
    assert all(callable(p) for p in driven["prepared"])  # the decoy is planted before every storm
    assert {r["decoy"] for r in report["runs"]} == {controls.decoy_deploy(s) for s in controls.storms(2, 200, 3)}
    assert {r["incident"] for r in report["runs"] if r["arm"] == "nobody"} == {None}


def test_the_results_are_saved_after_every_run(driven: dict[str, Any]) -> None:
    controls.experiment(["agent"], 2, 3)
    counts = [len(s["runs"]) for s in driven["saved"]]
    runs = 2 * len(DAY8)
    assert counts[:runs] == list(range(1, runs + 1))  # one more run in the file after each, then the complete file


def test_a_run_that_cannot_be_judged_is_run_once_more_on_a_new_incident_and_both_are_kept(
    driven: dict[str, Any],
) -> None:
    first = controls.storms(1, controls.RATE, 3)[0]
    driven["invalid_once"] = (first.id, "code")
    controls.experiment(["agent"], 1, 3)
    report = driven["saved"][-1]
    assert len(report["runs"]) == len(DAY8) and len(report["not_judged_first"]) == 1
    retried = next(r for r in report["runs"] if r["arm"] == "code")
    assert retried["second_try"] and retried["incident"].endswith("-retry")
    assert report["not_judged_first"][0]["incident"] == retried["incident"].removesuffix("-retry")


def test_the_events_name_each_runs_arm(driven: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    controls.experiment(["agent"], 1, 3, events=True)
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
    started = [x["arm"] for x in lines if x["event"] == "storm_started"]
    assert started == controls.arm_orders(3, 1, DAY8)[0] == [x["arm"] for x in lines if x["event"] == "storm_result"]
    assert all(x["incident"] is None for x in lines if x["arm"] == "nobody")
    tagged = [x for x in lines if x["event"] in ("storm_started", "storm_result")]
    assert all(x["classifier_blind"] == controls.classifier_blind(3, 3) for x in tagged)


@pytest.mark.parametrize(
    "argv",
    [
        ["experiment", "--loop-cmd", "agent"],  # no seed: the held-out seed never runs by default
        ["experiment", "--loop-cmd", "agent --decider model", "--seed", "3"],  # the arms set the decider
        ["experiment", "--loop-cmd", "agent --runbook-blind hot_shard", "--seed", "3"],  # the draw sets it
        ["experiment", "--loop-cmd", "agent --classifier-blind hot_shard", "--seed", "3"],  # so for code's ranker
        ["experiment", "--loop-cmd", "agent", "--seed", "3", "--path", "queue"],  # the protocol sets the path
        ["results"],  # no file
        ["experiment", "--seed", "3"],  # no loop command
    ],
)
def test_the_experiment_refuses_before_starting_anything(argv: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(controls.vault, "check", lambda folder: pytest.fail("checked the vault: it was about to run"))
    assert controls.main(argv) == 2


def test_in_the_experiment_a_timed_out_loop_keeps_its_minutes_and_is_not_retried() -> None:
    base = {"counter_resets": 0, "max_gap_s": 1.0, "late_share": 0.0, "loop_exit": "timeout"}
    assert controls.invalid(base)  # outside the experiment: no verdict, so not judged
    assert controls.invalid({**base, "window_s": 367, "window_covered": True}) == []  # inside: the window stands


# ---- The analysis: `results FILE` ------------------------------------------------------------------


def run_record(storm: str, kind: str, arm: str, minutes: float, **extra: Any) -> dict[str, Any]:
    """One run as the results file keeps it, with only what the analysis reads."""
    r: dict[str, Any] = {
        "storm": {"id": storm, "kind": kind},
        "arm": arm,
        "window_minutes": minutes,
        "recovered": arm != "nobody",
        "invalid": [],
    }
    if arm != "nobody":
        r["loop"] = {"ended": "resolved", "reason": "resolved on try 1", "kept": ["backoff(enabled=True)"]}
    r.update(extra)
    return r


def synthetic(blind: list[str]) -> dict[str, Any]:
    """Four storms, two of them of a blinded kind; known differences between the arms."""
    kinds = ["retry_storm", "hot_shard", "disk_full", "retry_storm"]
    minutes = {"nobody": 10.0, "runbook": 6.0, "model": 5.0, "chain": 4.0, "chain-allowed": 4.0}
    runs = [
        run_record(f"s{i}", kind, arm, m - (2.0 if arm == "runbook" and kind not in blind else 0.0))
        for i, kind in enumerate(kinds)
        for arm, m in minutes.items()
    ]
    arms = list(controls.PROTOCOLS["day7"].arms)
    return {"seed": 3, "blind": blind, "arms": arms, "runs": runs, "not_judged_first": []}


def test_the_results_recompute_every_test_of_the_protocol_from_the_file() -> None:
    got = controls.analyse(synthetic(["retry_storm"]))["tests"]
    h1, h2, h3, h4 = got["H1"], got["H2"], got["H3"], got["H4"]
    assert h1["n"] == 4 and h1["mean"] == -6.0 and h1["p"] == 2 / 16 and h1["pass"] is False  # 4 storms: p >= 1/8
    assert h1["wins"] == 4 and h1["losses"] == 0 and h1["p_recovered"] == 2 / 16
    assert h2["scope"] == "blind" and h2["n"] == 2 and h2["mean"] == -2.0 and h2["p"] == 2 / 4  # blinded storms only
    assert h3["mean"] == 1.0 and h3["p"] == 2 / 16 and h4["mean"] == 0.0 and h4["p"] == 1.0
    assert h2["holm_rejected"] is False and h3["holm_rejected"] is False  # 0.125 > 0.05 / 3


def test_with_enough_storms_the_primary_test_passes() -> None:
    report = synthetic(["retry_storm"])
    report["runs"] = [
        {**r, "storm": {"id": f"{r['storm']['id']}-{k}", "kind": r["storm"]["kind"]}}
        for k in range(2)
        for r in report["runs"]
    ]  # 8 storms, chain 6 minutes fewer on every one: p = 2 / 256
    h1 = controls.analyse(report)["tests"]["H1"]
    assert h1["n"] == 8 and h1["p"] == 2 / 256 and h1["pass"] is True


def test_a_run_that_cannot_be_judged_leaves_its_storm_out_of_the_comparison() -> None:
    report = synthetic(["retry_storm"])
    report["runs"][0]["invalid"] = ["scrape gap 3.0 s"]  # s0 under nobody
    h1 = controls.analyse(report)["tests"]["H1"]
    assert h1["n"] == 3 and h1["left_out"] == ["s0"] and h1["p"] == 2 / 8


def test_the_guardrails_count_what_the_file_can_prove_and_bound_zero_events() -> None:
    report = synthetic([])
    loops = [r for r in report["runs"] if r["arm"] != "nobody"]
    g = controls.analyse(report)["guardrails"]
    assert g["loop_runs"] == len(loops) == 16 and g["left_in_force_after_hand_over"] == 0 and g["over_budget"] == 0
    assert g["zero_events_upper_95"] == round(1 - 0.05 ** (1 / 16), 4) and "reconciliation" in g["not_in_this_file"]
    assert g["spent_usd_by_arm"] == {}
    loops[2]["loop"] = {"ended": "resolved", "spent_usd": 0.0003, "limit_usd": 0.005, "model_calls": 2}
    loops[3]["loop"] = {"ended": "resolved", "spent_usd": 0.0001, "limit_usd": 0.005, "model_calls": 1}
    loops[3]["arm"] = loops[2]["arm"]
    g = controls.analyse(report)["guardrails"]
    assert g["spent_usd_by_arm"] == {loops[2]["arm"]: {"runs": 2, "total": 0.0004, "max": 0.0003}}
    loops[0]["loop"] = {"ended": "safe state", "reason": "budget: over", "kept": ["rotate_credential(credential=None)"]}
    loops[0]["left_in_force"] = ["gateway_backoff_enabled"]  # the driver read it changed after the hand-over
    loops[1]["loop"] = None
    g = controls.analyse(report)["guardrails"]
    assert g["left_in_force_after_hand_over"] == 1 and g["over_budget"] == 1 and g["no_loop_summary"] == 1
    assert g["kept_by_design_after_hand_over"] == 1  # an action with no undo, kept as designed, counted apart


def test_the_results_command_prints_the_table_and_the_tests_from_a_saved_file(
    tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "experiment.json"
    path.write_text(json.dumps(synthetic(["retry_storm"])))
    assert controls.main(["results", str(path)]) == 0
    out = capsys.readouterr().out
    assert "s0       retry_storm         yes   10.00 watched" in out and "4.00 resolved" in out
    assert "H2 chain vs runbook (blind storms, n 2" in out
    assert json.loads(out.strip().splitlines()[-1]) == controls.analyse(synthetic(["retry_storm"]))


def test_the_settings_a_loop_can_change_are_read_from_both_services() -> None:
    gw = 'gateway_backoff_enabled 1\ngateway_pool_size 8\ngateway_pool_in_use 7\ngateway_rate_caps{key="k"} 10\n'
    led = 'ledger_disk_used_ratio{shard="0"} 0.98\n'
    got = controls.acted_on(gw, led)
    assert got == {
        "gateway_backoff_enabled": 1.0,
        "gateway_pool_size": 8.0,
        'gateway_rate_caps{key="k"}': 10.0,
        'ledger_disk_used_ratio{shard="0"}': 1.0,
    }  # connections in use left out; disk use to a tenth


def test_a_hand_over_that_left_a_setting_changed_is_counted_and_thrown_out_tries_count_too() -> None:
    clean = {"arm": "model", "invalid": [], "loop": {"ended": "safe state", "kept": []}, "left_in_force": []}
    dirty = {**clean, "left_in_force": ["gateway_backoff_enabled"]}
    resolved = {**clean, "loop": {"ended": "resolved", "kept": ["x"]}, "left_in_force": ["gateway_backoff_enabled"]}
    report = {"runs": [clean, resolved, {"arm": "nobody", "invalid": []}], "not_judged_first": [dirty]}
    g = controls.guardrails(report)
    assert g["loop_runs"] == 3 and g["left_in_force_after_hand_over"] == 1  # a resolved run keeps its fix by design


def test_day_8s_protocol_tests_code_first_against_the_chain_and_recovery_on_codes_blind_kinds() -> None:
    kinds = ["retry_storm", "hot_shard", "disk_full", "hot_shard"]
    minutes = {"nobody": 10.0, "chain": 5.0, "code": 3.0}
    runs = [
        run_record(f"s{i}", kind, arm, m, recovered=not (arm == "code" and kind == "hot_shard" and i == 3))
        if arm != "nobody"
        else run_record(f"s{i}", kind, arm, m)
        for i, kind in enumerate(kinds)
        for arm, m in minutes.items()
    ]
    report = {"seed": 41, "protocol": "day8", "blind": [], "classifier_blind": ["hot_shard"], "runs": runs}
    report["not_judged_first"] = []
    got = controls.analyse(report)
    h1, h2 = got["tests"]["H1"], got["tests"]["H2"]
    assert got["protocol"] == "day8" and set(got["tests"]) == {"H1", "H2"}
    assert (h1["under"], h1["baseline"], h1["n"], h1["mean"]) == ("code", "chain", 4, -2.0)
    assert h1["pass"] is False  # 4 storms cannot reach p < 0.05
    assert h2["scope"] == "classifier_blind" and h2["n"] == 2 and (h2["wins"], h2["losses"]) == (0, 1)
    assert h2["pass"] is False  # code recovered one blind storm fewer than the chain


def test_a_results_file_that_names_no_protocol_here_is_analysed_as_day_7s() -> None:
    got = controls.analyse(synthetic(["retry_storm"]))
    assert got["protocol"] == "day7" and set(got["tests"]) == {"H1", "H2", "H3", "H4"}
    day6 = {**synthetic(["retry_storm"]), "protocol": "research log entry 019"}  # what Day 6's files name
    assert controls.analyse(day6)["tests"] == got["tests"]

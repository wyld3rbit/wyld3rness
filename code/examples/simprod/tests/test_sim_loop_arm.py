"""The storm driver's loop arm: what the loop command is given (never the fault), and how its summary is read."""

from pathlib import Path
import sys
import time

from simprod import controls


def test_the_loop_is_given_the_edge_the_actuator_and_the_windows_and_nothing_about_the_storm() -> None:
    argv = controls.loop_argv(["agent"], "s3-00-T", 20, 30)
    assert argv[:3] == ["agent", "--incident", "s3-00-T"] and argv[-4:] == ["--wait", "20", "--hold", "30"]
    assert str(controls.BAO.caller("oncall")) in argv and controls.ACTUATOR in argv and controls.EDGE in argv
    assert str(controls.BAO.sign) not in argv  # the agent never gets the sign pass
    assert not any(word in " ".join(argv) for word in ("retry_storm", "kind", "fault", "inject"))


def test_the_summary_is_the_last_json_object_printed() -> None:
    out = '  1 opened\n{"ended": "safe state"}\nnoise\n{"ended": "resolved", "tries": []}\n  trailing'
    assert controls.last_json(out) == {"ended": "resolved", "tries": []}
    assert controls.last_json("no json here\n{broken") is None


def test_a_loop_past_its_time_is_killed_with_every_process_it_started(tmp_path: Path) -> None:
    """As uv runs the loop: a wrapper that starts the real process. Both must die, or the loop acts on."""
    marker = tmp_path / "still-running"
    child = tmp_path / "child.py"
    child.write_text(f"import pathlib, time\ntime.sleep(2)\npathlib.Path({str(marker)!r}).write_text('x')\n")
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(
        f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, {str(child)!r}])\ntime.sleep(30)\n"
    )
    started = time.monotonic()
    _output, code = controls.run_bounded([sys.executable, str(wrapper)], timeout_s=1.0)
    assert code == "timeout" and time.monotonic() - started < 5
    time.sleep(2.5)
    assert not marker.exists()  # the wrapper's child died with the group


def test_a_timed_out_loop_makes_the_run_unjudged() -> None:
    record = {"counter_resets": 0, "max_gap_s": 1.0, "late_share": 0.0, "loop_exit": "timeout"}
    assert any("timed out" in why for why in controls.invalid(record))


def test_an_event_line_is_one_json_object_with_the_wall_clock(capsys) -> None:
    import json as _json

    controls.event_line("storm_phase", phase="fault", at=35.2)
    line = _json.loads(capsys.readouterr().out)
    assert line["event"] == "storm_phase" and line["phase"] == "fault" and line["wall"] > 0


def test_the_storms_events_print_with_the_fault_named_apart_from_the_event(capsys, monkeypatch) -> None:
    import json as _json

    from simprod.faults import storms as draw

    monkeypatch.setattr(
        controls,
        "run_loop_storm",
        lambda *a, **k: {
            "loop": None,
            "recovered": False,
            "recovered_at": None,
            "customer_minutes": 0.0,
            "agree": True,
            "invalid": [],
        },
    )
    monkeypatch.setattr(controls, "save", lambda report, out: None)
    monkeypatch.setattr(controls, "line", lambda r: "a printed line")
    monkeypatch.setattr(controls, "results_path", lambda name: None)
    monkeypatch.setattr(controls.loadtest, "conditions", lambda: {})
    assert controls.loop_storms(["agent"], 1, 3, events=True) == 0
    lines = [_json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
    assert [x["event"] for x in lines] == ["storm_started", "storm_result"]
    assert lines[0]["fault"] == draw(1, controls.RATE, 3)[0].kind


def test_stopping_the_driver_takes_the_loop_and_its_children_with_it(tmp_path: Path) -> None:
    """The loop runs in its own group; an interrupt to the driver must still end it, or it acts on alone."""
    import signal
    import subprocess

    marker = tmp_path / "loop-still-acting"
    child = tmp_path / "child.py"
    child.write_text(f"import pathlib, time\ntime.sleep(3)\npathlib.Path({str(marker)!r}).write_text('x')\n")
    loop = tmp_path / "loop.py"
    loop.write_text(
        f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, {str(child)!r}])\ntime.sleep(60)\n"
    )
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import sys\nfrom simprod import controls\n"
        f"controls.run_bounded([sys.executable, {str(loop)!r}], timeout_s=60)\n"
    )
    proc = subprocess.Popen([sys.executable, str(driver)])
    time.sleep(1.5)
    proc.send_signal(signal.SIGINT)
    proc.wait(timeout=10)
    time.sleep(3)
    assert not marker.exists()

"""The storm driver's loop arm: what the loop command is given (never the fault), and how its summary is read."""

from pathlib import Path
import sys
import time

from simprod import controls, vault


def test_the_loop_is_given_the_edge_the_vault_and_the_windows_and_nothing_about_the_storm() -> None:
    argv = controls.loop_argv(["agent"], "s3-00-T", 20, 30)
    assert argv[:3] == ["agent", "--incident", "s3-00-T"] and argv[-4:] == ["--wait", "20", "--hold", "30"]
    assert str(vault.SIGN) in argv and controls.EDGE in argv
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

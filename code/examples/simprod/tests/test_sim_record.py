"""Tests for simprod/record.py: an incident's labels follow from the stream and the injected fault, never a model."""

from simprod import record
from simprod.faults import storms


def run(series: list[list[float]], t_fault: float = 20.0, recovered_at: float | None = None) -> dict:
    """A finished storm as live_storm leaves it, with only what the recorder reads."""
    return {
        "series": series,
        "t_fault": t_fault,
        "recovered_at": recovered_at,
        "recovered": recovered_at is not None,
        "customer_minutes": 0.5,
        "actions": [{"path": "/gateway/actions/rollback", "status": 200}],
        "invalid": [],
        "warm_ok": True,
    }


def stream(failed: list[float], per_second: float = 200) -> list[list[float]]:
    return [[float(t + 1), per_second - f, f] for t, f in enumerate(failed)]


def test_the_cause_is_the_injected_kind_and_severity_follows_the_failed_share() -> None:
    storm = next(s for s in storms(8, 200, seed=1) if s.kind == "config_push")
    # 20 good seconds, the fault at 20, 30 seconds with 150 of 200 failing, recovered at 50
    inc = record.incident(storm, run(stream([0] * 20 + [150] * 30 + [0] * 20), recovered_at=50.0), {"metrics": {}})
    assert inc["recorded"] and inc["cause"] == "config_push"
    assert inc["alert"]["t"] == 21.0 and inc["impact"]["end"] == 50.0
    assert inc["impact"]["failed_share"] == 0.75 and inc["severity"] == "SEV1"


def test_a_partial_outage_is_a_lower_severity() -> None:
    storm = next(s for s in storms(8, 200, seed=1) if s.kind == "disk_full")
    inc = record.incident(storm, run(stream([0] * 20 + [50] * 30 + [0] * 20), recovered_at=50.0), {"metrics": {}})
    assert inc["impact"]["failed_share"] == 0.25 and inc["severity"] == "SEV2"


def test_a_fault_customers_never_noticed_is_kept_unrecorded_with_the_reason() -> None:
    storm = storms(1, 200, seed=1)[0]
    inc = record.incident(storm, run(stream([0] * 60)), {"metrics": {}})
    assert inc["recorded"] is False and "never fired" in inc["reason"] and "severity" not in inc


def test_an_incident_that_never_recovered_ends_with_the_stream() -> None:
    storm = storms(1, 200, seed=1)[0]
    inc = record.incident(storm, run(stream([0] * 20 + [200] * 40)), {"metrics": {}})
    assert inc["recovered"] is False and inc["impact"]["end"] == 60.0


def test_failures_before_the_fault_do_not_start_the_incident() -> None:
    storm = storms(1, 200, seed=1)[0]
    inc = record.incident(storm, run(stream([200] * 3 + [0] * 30 + [200] * 10), t_fault=30.0), {"metrics": {}})
    assert inc["alert"]["t"] == 34.0


def test_samples_keep_every_series_but_histogram_buckets() -> None:
    text = "\n".join(
        [
            "# HELP gateway_payments_total Customer payments",
            'gateway_payments_total{outcome="ok"} 120',
            'gateway_payment_ms_bucket{le="10"} 3',
            "gateway_payment_ms_sum 400.5",
            "gateway_pool_in_use 8",
        ]
    )
    assert record.samples(text) == {
        'gateway_payments_total{outcome="ok"}': 120.0,
        "gateway_payment_ms_sum": 400.5,
        "gateway_pool_in_use": 8.0,
    }


def test_recording_refuses_without_the_pilots_windows(monkeypatch, capsys) -> None:
    monkeypatch.setattr(record.controls, "WAIT_S", None)
    assert record.record(1, 1) == 2 and "controls-pilot" in capsys.readouterr().err


def test_an_alert_after_the_recovery_is_not_an_incident() -> None:
    storm = storms(1, 200, seed=1)[0]
    # recovered at 40, then failures start at 55: the alert would fire after the incident ended
    inc = record.incident(storm, run(stream([0] * 54 + [200] * 10), recovered_at=40.0), {"metrics": {}})
    assert inc["recorded"] is False and "before the incident ended" in inc["reason"]


def test_a_run_that_cannot_be_judged_gets_no_labels() -> None:
    storm = storms(1, 200, seed=1)[0]
    bad = {**run(stream([0] * 20 + [200] * 20)), "invalid": ["scrape gap 4.0 s"]}
    inc = record.incident(storm, bad, {"metrics": {}})
    assert inc["recorded"] is False and "scrape gap" in inc["reason"] and "severity" not in inc
    cold = {**run(stream([0] * 20 + [200] * 20)), "warm_ok": False}
    assert "warm-up" in record.incident(storm, cold, {"metrics": {}})["reason"]


def test_a_storm_that_cannot_be_judged_runs_once_more_and_both_are_kept(monkeypatch, tmp_path) -> None:
    tries = []

    def fake_one(storm, wait_s, hold_s):
        tries.append(storm.id)
        first = len(tries) == 1
        return {
            "recorded": not first,
            "reason": "could not be judged: late sends 2.0%" if first else "",
            "id": storm.id,
        }

    monkeypatch.setattr(record, "record_one", fake_one)
    monkeypatch.setattr(record.controls, "WAIT_S", 30)
    monkeypatch.setattr(record.controls, "HOLD_S", 30)
    monkeypatch.setattr(record.loadtest, "conditions", dict)
    monkeypatch.setattr(record.controls, "results_path", lambda name: tmp_path / "out.json")
    assert record.record(2, 1) == 0
    report = __import__("json").loads((tmp_path / "out.json").read_text())
    assert len(report["incidents"]) == 2 and len(report["not_judged_first"]) == 1 and len(tries) == 3
    assert report["incidents"][0]["second_try"] is True


def test_main_refuses_before_touching_any_service(monkeypatch) -> None:
    monkeypatch.setattr(record.controls, "WAIT_S", None)
    touched = []
    monkeypatch.setattr(record.loadtest, "restore", lambda: touched.append("restore"))
    monkeypatch.setattr(record.vault, "check", lambda: touched.append("vault"))
    assert record.main([]) == 2 and touched == []


def test_partial_recording_takes_its_own_seed_and_count(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(record.controls, "WAIT_S", None)
    monkeypatch.setattr(record, "record", lambda n, seed, partial=False: calls.append((n, seed, partial)) or 2)
    record.main(["--partial"])
    record.main([])
    record.main(["--partial", "--n", "4", "--seed", "0"])
    assert calls == [
        (record.RECORD_PARTIAL_STORMS, record.RECORD_PARTIAL_SEED, True),
        (record.RECORD_STORMS, record.RECORD_SEED, False),
        (4, 0, True),
    ]

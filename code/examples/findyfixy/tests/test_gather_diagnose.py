"""Step 4: the golden cases are built by the live path, a live read renders as the recording does, and resume."""

from collections.abc import Iterator, Mapping
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from findyfixy.diagnose import RULE, diagnose
from findyfixy.evals.diagnosis import PER_CAUSE, load_golden
from findyfixy.gather import SERVICES, live_sources, replay_sources, replayed_case
from findyfixy.recorded import LEDGER_PATHS, read_recorded, render_case
from findyfixy.triage.diagnosis import CAUSES
from wyld3rness.record import Journal, SQLiteStore

AT = "2026-11-28T00:00:00+00:00"


def clock() -> str:
    return AT


@pytest.fixture(scope="module")
def rows() -> dict[str, dict[str, Any]]:
    return {r["id"]: r for r in read_recorded()}


def test_every_golden_question_is_what_the_live_path_builds_from_its_recorded_snapshot(
    rows: dict[str, dict[str, Any]],
) -> None:
    golden = load_golden()
    assert len(golden) == len(LEDGER_PATHS) * len(CAUSES) * PER_CAUSE
    assert [g.id for g in golden if replayed_case(rows[g.source_id]) != g.question] == []


def _edge_for(row: Mapping[str, Any]) -> type[BaseHTTPRequestHandler]:
    """A fake simprod edge serving one recorded incident's snapshot as its pages."""
    pages = {
        f"/{s}/metrics": "\n".join(f"{name} {value!r}" for name, value in row["signals"]["metrics"][s].items())
        for s in SERVICES
    }
    pages["/gateway/deploys"] = json.dumps({"deploys": row["signals"]["deploys"]})

    class Pages(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = pages.get(self.path)
            self.send_response(200 if body is not None else 404)
            self.end_headers()
            self.wfile.write((body or "").encode())

        def log_message(self, *args: object) -> None:
            pass

    return Pages


@pytest.fixture
def served(rows: dict[str, dict[str, Any]]) -> Iterator[tuple[str, dict[str, Any]]]:
    row = next(r for r in rows.values() if r["signals"]["deploys"])  # one with a deploy, so that part is read too
    # Recorded before the broker existed; a live edge today serves the broker's page too.
    metrics = {**row["signals"]["metrics"], "broker": {"broker_depth": 0.0, "broker_oldest_age_ms": 0.0}}
    row = {**row, "signals": {**row["signals"], "metrics": metrics}}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _edge_for(row))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", row
    server.shutdown()
    server.server_close()


def test_a_live_read_over_http_renders_exactly_as_the_recorded_snapshot(
    served: tuple[str, dict[str, Any]], tmp_path: Path
) -> None:
    edge, row = served
    cases: list[str] = []
    with SQLiteStore(tmp_path / "log.sqlite") as store, Journal(store, "LIVE-1", clock=clock) as j:
        state = diagnose(j, row["alert"], live_sources(edge), lambda case: cases.append(case) or {"ok": True})
    assert cases == [replayed_case(row)] and state.outcome == "diagnosed"
    assert [s for s in state.done if s.startswith("gather:")] == [*(f"gather:{s}" for s in SERVICES), "gather:deploys"]


def test_a_failed_source_is_named_in_the_case_and_replays_as_recorded(rows: dict[str, dict[str, Any]]) -> None:
    row = copy.deepcopy(next(iter(rows.values())))
    del row["signals"]["metrics"]["ledger"]
    row["signals"]["errors"] = ["ledger: URLError: refused"]
    case = replayed_case(row)
    assert case == render_case(row) and "\nledger:" not in case
    assert case.endswith("Not available (the read failed):\n  ledger: URLError: refused")


def test_a_deploy_log_the_case_cannot_show_is_a_named_gap(rows: dict[str, dict[str, Any]]) -> None:
    row = copy.deepcopy(next(r for r in rows.values() if r["signals"]["deploys"]))
    del row["signals"]["deploys"][0]["setting"]
    case = replayed_case(row)
    assert "Recent deploys: not available" in case and "deploys: the answer holds no list of deploys" in case


class _Counting:
    def __init__(self, name: str, value: Mapping[str, Any] | None = None) -> None:
        self.name, self.value, self.reads = name, value, 0

    def fetch(self) -> Mapping[str, Any]:
        self.reads += 1
        if self.value is None:
            raise OSError("refused")
        return self.value


def test_a_rerun_resumes_without_reading_or_asking_again_and_a_crashed_call_is_asked_again(tmp_path: Path) -> None:
    sources = [_Counting("gateway", {"gateway_pool_in_use": 8.0}), _Counting("deploys", {"deploys": []})]
    asked: list[str] = []

    def crash(case: str) -> Mapping[str, Any]:
        asked.append(case)
        raise TimeoutError("model server")

    alert = {"incident": "LIVE-1", "rule": RULE}
    with SQLiteStore(tmp_path / "log.sqlite") as store:
        with Journal(store, "LIVE-1", clock=clock) as j, pytest.raises(TimeoutError):
            diagnose(j, alert, sources, crash)
        for _rerun in range(2):
            with Journal(store, "LIVE-1", clock=clock) as j:
                state = diagnose(j, alert, sources, lambda case: asked.append(case) or {"cause": "disk_full"})
    assert [s.reads for s in sources] == [1, 1] and len(asked) == 2  # one crash, one answer, then nothing
    assert state.done["diagnose"] == {"cause": "disk_full"} and state.outcome == "diagnosed"
    assert "Not available" not in asked[0] and "Recent deploys: none" in asked[0]


def test_with_no_source_read_no_model_is_asked_and_the_incident_is_handed_over(tmp_path: Path) -> None:
    with SQLiteStore(tmp_path / "log.sqlite") as store, Journal(store, "LIVE-1", clock=clock) as j:
        state = diagnose(j, {"incident": "LIVE-1", "rule": RULE}, replay_sources_all_down(), lambda case: {"x": 1})
    assert state.outcome == "handed over: no service's metrics could be read" and "diagnose" not in state.done


def test_a_deploy_log_alone_is_not_enough_to_ask_a_model(tmp_path: Path) -> None:
    sources = replay_sources({"signals": {"metrics": {}, "deploys": [], "errors": []}})
    with SQLiteStore(tmp_path / "log.sqlite") as store, Journal(store, "LIVE-1", clock=clock) as j:
        state = diagnose(j, {"incident": "LIVE-1", "rule": RULE}, sources, lambda case: {"x": 1})
    assert state.outcome.startswith("handed over") and "gather:deploys" in state.done


def replay_sources_all_down() -> list[Any]:
    """Every source of a recording in which nothing could be read."""
    row = {"signals": {"metrics": {}, "deploys": None, "errors": []}}
    return replay_sources(row)

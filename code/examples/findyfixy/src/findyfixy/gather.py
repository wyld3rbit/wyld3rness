"""FindyFixy's sources for the harness's gather: simprod read live, or a recorded incident replayed.

    live_sources(edge)          replay_sources(row)
    GET /<service>/metrics      the recorded snapshot's metrics, one source per service
    GET /gateway/deploys        the recorded deploy log
            │                           │
            └──── wyld3rness.gather ────┘──► Gathered ──signals_of──► the `signals` render_case reads

Why replay goes through the same gather
    The golden set's questions are built by gathering a recorded incident's
    snapshot through these sources (evals/diagnosis.py), so the gate grades
    the code that turns a live read into a case, not a copy of it. A test
    checks that every committed question comes out byte-identical.

Why the signals are sorted
    The recorded incidents are stored with sorted keys (recorded.py
    `write_recorded`), so services and metric names appear in name order.
    `signals_of` sorts a live read the same way, so a live case and a recorded
    one read alike.

Where the control is
    Reading every source, recording each read and keeping a failed one visible
    are the harness's (wyld3rness/gather.py). This module only names the
    sources: what simprod exposes and where.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from findyfixy.recorded import render_case
from wyld3rness.gather import Gathered, JSONSource, PrometheusSource, Source, Unavailable, gather

SERVICES = ("customers", "gateway", "broker", "ledger", "notifications")
DEPLOYS = "deploys"


def live_sources(edge: str) -> list[Source]:
    """Every service's metrics page and the gateway's deploy log, through simprod's edge."""
    edge = edge.rstrip("/")
    return [
        *(PrometheusSource(service, f"{edge}/{service}/metrics") for service in SERVICES),
        JSONSource(DEPLOYS, f"{edge}/gateway/deploys"),
    ]


@dataclass(frozen=True)
class Recorded:
    """A source that answers what was recorded: the incident's snapshot, served back."""

    name: str
    value: Mapping[str, Any]

    def fetch(self) -> Mapping[str, Any]:
        """The recorded data, as it was read."""
        return self.value


@dataclass(frozen=True)
class RecordedGap:
    """A source that failed when the incident was recorded: it fails again, with the recorded reason."""

    name: str
    error: str

    def fetch(self) -> Mapping[str, Any]:
        """Raise the recorded failure, with the recorded reason as is, so the replayed case reads as recorded."""
        raise Unavailable(self.error)


def replay_sources(row: Mapping[str, Any]) -> list[Source]:
    """A recorded incident's snapshot as sources, in the same order and with the same names as the live ones."""
    signals = row["signals"]
    # A recorded error is "<source>: <reason>"; the gather adds the name back.
    errors = {name: why.strip() for name, _, why in (e.partition(":") for e in signals.get("errors", []))}
    # A service the row neither read nor failed to read was not deployed when it was recorded
    # (the broker, before the queue path existed): it is left out, not shown as a gap.
    sources: list[Source] = [
        Recorded(s, signals["metrics"][s]) if s in signals["metrics"] else RecordedGap(s, errors[s])
        for s in SERVICES
        if s in signals["metrics"] or s in errors
    ]
    deploys = signals["deploys"]
    sources.append(
        Recorded(DEPLOYS, {"deploys": deploys})
        if deploys is not None
        else RecordedGap(DEPLOYS, errors.get(DEPLOYS, "absent"))
    )
    return sources


DEPLOY_FIELDS = ("id", "setting", "previous", "value", "rolled_back")


def _deploy_list(value: Any) -> bool:
    """True if `value` is a list of deploys, each with the fields the case shows and numbers where it needs them."""
    return isinstance(value, list) and all(
        isinstance(d, dict)
        and all(f in d for f in DEPLOY_FIELDS)
        and all(isinstance(d[f], int | float) and not isinstance(d[f], bool) for f in ("previous", "value"))
        for d in value
    )


def signals_of(gathered: Gathered) -> dict[str, Any]:
    """The gather as the `signals` a recorded incident carries: metrics by service, deploys, errors. Pure.

    A service that failed has no metrics entry and an error; a failed deploy
    log is None and an error. `render_case` shows both as not available.
    """
    metrics = {s: dict(sorted(gathered.data[s].items())) for s in sorted(SERVICES) if s in gathered.data}
    errors = [f"{name}: {error}" for name, error in gathered.missing.items()]
    deploys = gathered.data.get(DEPLOYS, {}).get("deploys")
    if DEPLOYS in gathered.data and not _deploy_list(deploys):
        deploys = None  # read, but not a list of deploys render_case can show: a gap, named
        errors.append(f"{DEPLOYS}: the answer holds no list of deploys with {', '.join(DEPLOY_FIELDS)}")
    return {"metrics": metrics, "deploys": deploys, "errors": errors}


def render_gathered(alert: Mapping[str, Any], gathered: Gathered) -> str:
    """The case the model reads: the alert and what was gathered, rendered as a recorded incident is. Pure."""
    return render_case({"alert": alert, "signals": signals_of(gathered)})


def replayed_case(row: Mapping[str, Any]) -> str:
    """A recorded incident's case, built the way a live one is: its snapshot gathered, then rendered."""
    return render_gathered(row["alert"], gather(replay_sources(row)))

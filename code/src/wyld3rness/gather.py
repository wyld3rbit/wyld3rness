"""Gather first: code reads every source an incident needs before any model is called.

    alert ──► journal.open ──► gather(sources, journal)
                                  for each source, in order:
                                      gather:<name>  started ─► fetch() ─► finished (its data)
                                                                   └──► failed (kept as missing)
                               ──► Gathered(data, missing) ──► the agent renders its case ──► model

Why code gathers, not the model
    What every incident needs (each service's metrics, the deploy log) is
    known before the incident starts. A model asked to fetch it spends turns
    on it and can skip a source; code reads all of them, every time, and the
    eval grades a context the model did not choose. Tools stay for what only
    the model can decide to look at.

Why a failed source is kept, not dropped
    A context with one service quietly missing reads as complete. Each failure
    is a `failed` event in the log and an entry in `Gathered.missing`, so the
    agent's case can say the source is not available and a reader of the log
    sees the gap (as Prometheus keeps a failed scrape as `up == 0`). One bad
    source never stops the others.

Why each source is its own journal step
    A read changes nothing outside, so it is declared safe to run again
    (`redo_unfinished=True`). After a crash, the sources already read return
    their recorded data and are not fetched again; a source that failed is
    tried again. With no journal (an eval replaying a recorded incident),
    the same code runs and the data takes the same JSON form.

What changes at scale
    The sources are read one after another, each with its own timeout, so the
    gather takes up to the sum of them. Many sources would be read in parallel,
    under one deadline for the whole gather.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import re
from typing import Any, Protocol
import urllib.request

from wyld3rness.record import Journal, recorded_form

STEP_PREFIX = "gather:"
DEFAULT_TIMEOUT_S = 5.0
MAX_BYTES = 4 * 1024 * 1024  # a page larger than this is refused, not read into memory
MAX_REASON_CHARS = 200  # a failure's text reaches the model's prompt: kept short
# A sample line of the text format: name, optional labels, value, optional timestamp.
_SAMPLE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{(?:[^"}]|"(?:[^"\\]|\\.)*")*\})?\s+(\S+)(?:\s+-?\d+)?$')


class Unavailable(Exception):
    """A source that reports its own reason for being unavailable; `missing` holds the reason as given."""


class Source(Protocol):
    """One thing to read before the model is called. `fetch` returns JSON-shaped data or raises."""

    @property
    def name(self) -> str:
        """The source's name: its step is `gather:<name>` and its key in `Gathered`."""
        ...

    def fetch(self) -> Mapping[str, Any]:
        """Read the source now."""
        ...


@dataclass(frozen=True)
class Gathered:
    """What the gather found: each source's data by name, and each failed source's error."""

    data: dict[str, dict[str, Any]]
    missing: dict[str, str]


def gather(sources: Sequence[Source], journal: Journal | None = None) -> Gathered:
    """Read every source, in order, each as its own journal step when a journal is given.

    A source whose read fails (it raises, or answers what JSON cannot hold) is
    recorded as failed and reported in `missing`; the others are still read.
    An error of the log itself (a closed incident, another writer) is not a
    source's gap and is raised. Raises ValueError if two sources share a name.
    """
    names = [s.name for s in sources]
    if len(set(names)) != len(names):
        raise ValueError(f"source names must be unique: {names}")
    data: dict[str, dict[str, Any]] = {}
    missing: dict[str, str] = {}
    for source in sources:
        failures: list[Exception] = []

        def read(source: Source = source, failures: list[Exception] = failures) -> dict[str, Any]:
            try:
                return recorded_form(source.fetch(), f"{source.name}'s data")
            except Exception as err:
                failures.append(err)  # marks this error as the source's, not the log's
                raise

        try:
            if journal is None:
                data[source.name] = read()
            else:
                data[source.name] = journal.run_step(
                    STEP_PREFIX + source.name,
                    {"source": source.name},
                    read,
                    redo_unfinished=True,  # a read changes nothing outside: reading again is harmless
                )
        except Exception:
            if not failures:
                raise  # the log refused the step: never reported as a missing source
            missing[source.name] = reason(failures[0])
    return Gathered(data, missing)


def reason(err: Exception) -> str:
    """A failed read as one short line: an `Unavailable` source's own reason, else the error's type and text."""
    text = str(err) if isinstance(err, Unavailable) else f"{type(err).__name__}: {err}"
    text = " ".join(text.split())
    return text if len(text) <= MAX_REASON_CHARS else text[: MAX_REASON_CHARS - 3] + "..."


def samples(metrics_text: str) -> dict[str, float]:
    """Every finite sample in a Prometheus text page except histogram buckets, by its name with labels. Pure.

    Buckets are left out because the sum and count carry the same story in a
    tenth of the space, and a case is read by people and by the agent. A
    sample's timestamp is dropped. NaN and infinite values are left out: they
    carry no reading, and the log stores JSON, which cannot hold them. The
    parser covers the text format's sample lines; it is not a full
    OpenMetrics parser (no exemplars).
    """
    out = {}
    for line in metrics_text.splitlines():
        m = _SAMPLE.match(line)
        if m and not m.group(1).endswith("_bucket"):
            try:
                value = float(m.group(3))
            except ValueError:
                continue
            if math.isfinite(value):
                out[m.group(1) + (m.group(2) or "")] = value
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: a source is read at the URL it names, never sent on to another scheme or host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # urllib then raises the redirect as an HTTPError


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_get(url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """One GET of an http(s) URL, as text, no redirect followed, at most MAX_BYTES.

    Raises ValueError for another scheme or a page too large, OSError on
    failure. `timeout_s` bounds each wait on the socket, not the whole read: a
    server that trickles bytes can hold the read longer. At scale the gather
    would run under one deadline for all its sources.
    """
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"only http(s) sources are read, not {url!r}")  # urllib would also open file:// paths
    with _OPENER.open(url, timeout=timeout_s) as response:
        body: bytes = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError(f"the page is over {MAX_BYTES} bytes")
    return body.decode()


@dataclass(frozen=True)
class PrometheusSource:
    """A service's Prometheus metrics page, read as {sample name: value}."""

    name: str
    url: str
    timeout_s: float = DEFAULT_TIMEOUT_S

    def fetch(self) -> dict[str, Any]:
        """Read and parse the page. Raises OSError if it cannot be read, ValueError if it holds no sample."""
        found = samples(http_get(self.url, self.timeout_s))
        if not found:
            raise ValueError("the page holds no metric sample")
        return dict(found)


@dataclass(frozen=True)
class JSONSource:
    """An endpoint that answers one JSON object, read as is."""

    name: str
    url: str
    timeout_s: float = DEFAULT_TIMEOUT_S

    def fetch(self) -> dict[str, Any]:
        """Read and parse the object. Raises OSError if it cannot be read, ValueError if it is not one object."""
        value = json.loads(http_get(self.url, self.timeout_s))
        if not isinstance(value, dict):
            raise ValueError(f"expected a JSON object, got {type(value).__name__}")
        return value

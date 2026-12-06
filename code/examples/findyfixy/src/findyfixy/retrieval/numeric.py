"""Day 8: past incidents found by their numbers, beside the text search.

    every recorded incident's signals ──► one vector each: log(1 + value) per (service, series), a series
                                          over keys or shards as its maximum, and the deploy count;
                                          scaled per feature by the memory's spread, the held-out row left out
    an incident's signals ──► the same vector ──► the k nearest by distance, its own storm held out

Why numbers, when the memory already has a text search
    The memory search embeds each incident's rendered text. Metric dumps differ
    in their numbers, not their words, and on Day 7 the text search returned
    the wrong kind of incident for most gate cases, while a nearest neighbor
    over the same snapshot's numbers told the kinds apart almost every time
    (ADR 11-29, step 4; the research log has the counts). Both are kept: the
    text search finds incidents whose deploys and alerts read alike, this one
    finds incidents whose metrics moved alike.

Why log and a per-metric scale
    Counters run from a handful to tens of thousands. On raw values the largest
    counter would decide every distance; log(1 + value) keeps an order of
    magnitude as the unit, and dividing each metric by its spread across the
    memory weighs every metric alike. A metric that never varies has no spread
    and adds nothing.

What changes at scale
    This is a scan over every row, fine for a memory of a hundred incidents. A
    memory of millions would put the vectors in the vector index the text
    search already uses (pgvector) and keep the same scaling.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import re
from typing import Any

from findyfixy.recorded import storm_of

# Labels that name which instance a series is about. Which key runs away, which shard
# fills or which queue partition backs up differs in every incident, so a series is
# compared across incidents by its largest value over these, never by the name it carries.
INSTANCE_LABELS = ("key", "shard", "partition")
_INSTANCE = re.compile(r"(?:,?)(?:" + "|".join(INSTANCE_LABELS) + r')="[^"]*"')


def features(signals: Mapping[str, Any]) -> dict[str, float]:
    """One incident's signals as named features: log(1 + value) per service and series, and the deploy count. Pure.

    A series that differs only by its key or shard label is one feature, its
    maximum: "the busiest key" and "the fullest shard" mean the same thing in
    every incident, while key and shard names do not.
    """
    out: dict[str, float] = {}
    for service, samples in (signals.get("metrics") or {}).items():
        for key, value in samples.items():
            name = f"{service}|{_INSTANCE.sub('', key).replace('{,', '{').replace('{}', '')}"
            out[name] = max(out.get(name, 0.0), math.log1p(max(float(value), 0.0)))
    out["deploys"] = math.log1p(len(signals.get("deploys") or []))
    return out


class NumericMemory:
    """The recorded incidents as scaled metric vectors, searched by distance.

    `rows` are recorded incidents (findyfixy/recorded.py): each needs `id` and
    `signals["metrics"]`; the rows come back whole, so a caller reads their
    labels. A search holds out the incident `exclude` and its twin on the other
    path (findyfixy/recorded.py `storm_of`), and the scale is computed without
    them, so a held-out incident never shapes the distances to its neighbors.
    """

    def __init__(self, rows: Sequence[Mapping[str, Any]]) -> None:
        self._rows = list(rows)
        self._feats = [features(r["signals"]) for r in self._rows]
        self._names = sorted({name for f in self._feats for name in f})
        self._fitted: dict[str | None, tuple[dict[str, tuple[float, float]], list[list[float]]]] = {}

    def _fit(self, exclude: str | None) -> tuple[dict[str, tuple[float, float]], list[list[float]]]:
        """Each varying series' mean and spread without `exclude`'s storm, and every row scaled by them. Cached."""
        if exclude not in self._fitted:
            kept = [f for r, f in zip(self._rows, self._feats, strict=True) if not self._held(r, exclude)]
            scale = {}
            for name in self._names:
                values = [f.get(name, 0.0) for f in kept]
                mean = sum(values) / len(values) if values else 0.0
                spread = math.sqrt(sum((v - mean) ** 2 for v in values) / len(values)) if values else 0.0
                if spread > 0:
                    scale[name] = (mean, spread)
            self._fitted[exclude] = (scale, [_scaled(f, scale) for f in self._feats])
        return self._fitted[exclude]

    def nearest(self, signals: Mapping[str, Any], k: int, exclude: str | None = None) -> list[Mapping[str, Any]]:
        """The `k` rows whose signals are closest to `signals`, nearest first, `exclude` and its twin left out.

        Ties keep the memory's order, so the answer is the same on every run.
        """
        scale, vectors = self._fit(exclude)
        query = _scaled(features(signals), scale)
        scored = [
            (math.dist(query, vector), i)
            for i, (row, vector) in enumerate(zip(self._rows, vectors, strict=True))
            if not self._held(row, exclude)
        ]
        return [self._rows[i] for _, i in sorted(scored)[:k]]

    @staticmethod
    def _held(row: Mapping[str, Any], exclude: str | None) -> bool:
        """Whether a search holding out `exclude` leaves `row` out: the same storm, on either path."""
        return exclude is not None and storm_of(row["id"]) == storm_of(exclude)


def _scaled(feats: Mapping[str, float], scale: Mapping[str, tuple[float, float]]) -> list[float]:
    """A feature dict as a scaled vector over `scale`'s series; a series the incident lacks counts as 0. Pure."""
    return [(feats.get(name, 0.0) - mean) / spread for name, (mean, spread) in scale.items()]

"""Day 8: past incidents found by their numbers, beside the text search.

    every recorded incident's metrics ──► one vector each: log(1 + value) per (service, metric),
                                          scaled per metric by the memory's spread, the held-out row left out
    an incident's metrics ──► the same vector ──► the k nearest by distance, its own id held out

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
from typing import Any


def features(metrics: Mapping[str, Mapping[str, float]]) -> dict[str, float]:
    """One incident's metrics as named features: log(1 + value) per service and series. Pure."""
    return {
        f"{service}|{key}": math.log1p(max(float(value), 0.0))
        for service, samples in metrics.items()
        for key, value in samples.items()
    }


class NumericMemory:
    """The recorded incidents as scaled metric vectors, searched by distance.

    `rows` are recorded incidents (findyfixy/recorded.py): each needs `id` and
    `signals["metrics"]`; the rows come back whole, so a caller reads their
    labels. The scale is computed without the row a search holds out, so a
    held-out incident never shapes the distances to its own neighbors.
    """

    def __init__(self, rows: Sequence[Mapping[str, Any]]) -> None:
        self._rows = list(rows)
        self._feats = [features(r["signals"].get("metrics") or {}) for r in self._rows]
        self._names = sorted({name for f in self._feats for name in f})
        self._fitted: dict[str | None, tuple[dict[str, tuple[float, float]], list[list[float]]]] = {}

    def _fit(self, exclude: str | None) -> tuple[dict[str, tuple[float, float]], list[list[float]]]:
        """Each varying series' mean and spread over the rows but `exclude`, and every row scaled by them. Cached."""
        if exclude not in self._fitted:
            kept = [f for r, f in zip(self._rows, self._feats, strict=True) if r["id"] != exclude]
            scale = {}
            for name in self._names:
                values = [f.get(name, 0.0) for f in kept]
                mean = sum(values) / len(values) if values else 0.0
                spread = math.sqrt(sum((v - mean) ** 2 for v in values) / len(values)) if values else 0.0
                if spread > 0:
                    scale[name] = (mean, spread)
            self._fitted[exclude] = (scale, [_scaled(f, scale) for f in self._feats])
        return self._fitted[exclude]

    def nearest(
        self, metrics: Mapping[str, Mapping[str, float]], k: int, exclude: str | None = None
    ) -> list[Mapping[str, Any]]:
        """The `k` rows whose metrics are closest to `metrics`, nearest first, the row `exclude` left out.

        Ties keep the memory's order, so the answer is the same on every run.
        """
        scale, vectors = self._fit(exclude)
        query = _scaled(features(metrics), scale)
        scored = [
            (math.dist(query, vector), i)
            for i, (row, vector) in enumerate(zip(self._rows, vectors, strict=True))
            if row["id"] != exclude
        ]
        return [self._rows[i] for _, i in sorted(scored)[:k]]


def _scaled(feats: Mapping[str, float], scale: Mapping[str, tuple[float, float]]) -> list[float]:
    """A feature dict as a scaled vector over `scale`'s series; a series the incident lacks counts as 0. Pure."""
    return [(feats.get(name, 0.0) - mean) / spread for name, (mean, spread) in scale.items()]

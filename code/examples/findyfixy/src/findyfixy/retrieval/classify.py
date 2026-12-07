"""The cause named by a classifier trained on the recorded incidents, with no model call (ADR 12-01, Part 10).

    every recorded incident ──► the numeric recall's vector (findyfixy/retrieval/numeric.py `features`)
                                 ──► standardized ──► L2 multinomial logistic regression, C = 1.0
    an incident's signals ──► the same vector ──► a probability per cause, best first

Why a classifier answers first
    On the recorded incidents, left out one storm at a time, it names the cause
    on 217 of 217, and on the 80 gate cases it beat the model 80 to 73 (research
    log, 2026-12-05, Day 8, step 3, part 4). Code's answer is therefore the
    better first try on any kind the memory holds (ADR 12-01, Part 10).

Why its confidence decides nothing
    It cannot name a kind it was never trained on, and on such a case its top
    probability can still be 1.0: a held-out slow dependency was called a full
    disk at 1.0 on all 38 (same log, "does the classifier know a kind it never
    saw?"). So the loop never trusts the number. Its first answer goes through
    the policy and the customer check like any other, and a fix that does not
    bring customers back is undone and handed to the model.

Why this model and this C
    Supervised classification of one snapshot into a closed set of causes: a
    regularized linear model gives a probability per cause, is deterministic,
    and its weights can be read. C = 1.0 was fixed before the offline runs and
    never tuned on them. Standardizing first keeps the penalty fair across
    counters that differ by orders of magnitude.

Trade-offs and what changes at scale
    simprod's 8 kinds leave clean numeric fingerprints, so 217 of 217 will not
    carry over to a real system; the order of answers is what carries over.
    Fitting takes well under a second on a few hundred incidents and is cached
    per held-out storm; a memory of millions would fit once offline and ship
    the weights. A new kind joins only when incidents of it are recorded.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
from sklearn.feature_extraction import DictVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline, make_pipeline
from sklearn.preprocessing import StandardScaler

from findyfixy.recorded import storm_of
from findyfixy.retrieval.numeric import features

C = 1.0  # fixed before the offline runs (research log, 2026-12-05); never tuned on them
MAX_ITER = 20000  # lbfgs converges well before this on a few hundred rows; the cap only bounds a bad fit


class CauseClassifier:
    """Causes ranked by a classifier fit on recorded incidents (`rows`: each needs `id`, `cause`, `signals`).

    `rank(signals, exclude)` fits without `exclude`'s storm (both simprod
    paths), so a recorded case is never answered by a model that saw it. One
    fit per excluded storm is kept.
    """

    def __init__(self, rows: Sequence[Mapping[str, Any]]) -> None:
        if not rows:
            raise ValueError("the classifier needs recorded incidents to learn from")
        self._vec = DictVectorizer(sparse=False)
        self._x = self._vec.fit_transform([features(r["signals"]) for r in rows])
        self._y = np.array([r["cause"] for r in rows])
        self._storms = np.array([storm_of(r["id"]) for r in rows])
        self._fits: dict[str | None, Pipeline] = {}

    def _fit(self, storm: str | None) -> Pipeline:
        """The pipeline fit on every row outside `storm` (all rows when None), cached."""
        if storm not in self._fits:
            keep = self._storms != storm if storm is not None else np.ones(len(self._y), dtype=bool)
            fit = make_pipeline(StandardScaler(), LogisticRegression(C=C, max_iter=MAX_ITER))
            fit.fit(self._x[keep], self._y[keep])
            self._fits[storm] = fit
        return self._fits[storm]

    def rank(self, signals: Mapping[str, Any], exclude: str | None = None) -> list[tuple[str, float]]:
        """Every known cause with its probability, best first; ties by name. `exclude` is an incident id."""
        fit = self._fit(storm_of(exclude) if exclude is not None else None)
        x = self._vec.transform([features(signals)])
        probs = fit.predict_proba(x)[0]
        return sorted(
            ((str(c), float(p)) for c, p in zip(fit.classes_, probs, strict=True)), key=lambda cp: (-cp[1], cp[0])
        )

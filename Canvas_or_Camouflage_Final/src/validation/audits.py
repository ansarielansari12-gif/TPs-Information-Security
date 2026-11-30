"""Development-only shortcut, redundancy and grouped permutation diagnostics."""

import random
from itertools import combinations

import numpy as np

from src.detectors.logistic import D_FEATURES, materialize
from src.evaluation.metrics import metrics
from src.features.extract_canvas_features import CORE, METHOD, TIME
from src.validation.lofo import groups, out_of_fold

PERMUTATION_C = 1
PERMUTATION_WINDOW = 500
PERMUTATION_THRESHOLD = 0.5


def fixed_lofo_balanced_accuracy(rows, names):
    scores = out_of_fold(rows, names, PERMUTATION_C, PERMUTATION_WINDOW)
    return metrics([row["label"] for row in rows],
                   (int(score >= PERMUTATION_THRESHOLD) for score in scores))["balanced_accuracy"]


def audit(rows, permutations, seed=431):
    labels = groups(rows)
    rng = random.Random(seed)
    names = sorted(labels)
    observed = fixed_lofo_balanced_accuracy(rows, D_FEATURES)
    null = []
    for _ in range(permutations):
        shuffled = list(labels[name] for name in names)
        rng.shuffle(shuffled)
        assignment = dict(zip(names, shuffled, strict=True))
        permuted = [{**row, "label": assignment[row["family_id"]]} for row in rows]
        null.append(fixed_lofo_balanced_accuracy(permuted, D_FEATURES))
    single_feature = {feature: fixed_lofo_balanced_accuracy(rows, (feature,))
                      for feature in (*CORE, TIME)}
    return {"single_feature_balanced_accuracy": single_feature, **correlation_audit(rows, PERMUTATION_WINDOW),
            "permutation_seed": seed, "observed_balanced_accuracy": observed,
            "permutation_balanced_accuracy": null,
            "permutation_settings": {"C": PERMUTATION_C, "window_ms": PERMUTATION_WINDOW,
                                     "threshold": PERMUTATION_THRESHOLD},
            "one_sided_monte_carlo_p": (1 + sum(score >= observed for score in null)) / (len(null) + 1)}


def correlation_audit(rows, window):
    measured = [materialize(row, window) for row in rows]
    numeric = {name: np.array([row[name] for row in measured], dtype=float)
               for name in (*CORE, TIME) if name != METHOD}
    for value in sorted({row[METHOD] for row in measured}):
        numeric[f"{METHOD}={value}"] = np.array([row[METHOD] == value for row in measured], dtype=float)
    matrix = {name: {name: 1.0 if np.std(values) else None} for name, values in numeric.items()}
    flagged = []
    for left, right in combinations(numeric, 2):
        x, y = numeric[left], numeric[right]
        correlation = float(np.corrcoef(x, y)[0, 1]) if np.std(x) and np.std(y) else None
        matrix[left][right] = matrix[right][left] = correlation
        if correlation is not None and abs(correlation) > 0.8:
            flagged.append([left, right, correlation])
    return {"correlation_window_ms": window, "correlation": matrix,
            "abs_correlation_gt_0_8": flagged}

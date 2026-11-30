"""Nested leave-one-family-out selection and prediction."""

from itertools import product

import numpy as np
from sklearn.metrics import balanced_accuracy_score

from src.detectors.logistic import fit, probabilities
from src.features.extract_canvas_features import INTERACTION

C_GRID = (0.01, 0.1, 1, 10)
WINDOWS = (250, 500, 1000, 2000)
THRESHOLDS = (0.35, 0.5, 0.65)


def groups(rows):
    mapping = {}
    for row in rows:
        family = row["family_id"]
        if row.get("split") != "development" or row.get("label") not in (0, 1):
            raise ValueError("Validation requires labeled development rows")
        prior = mapping.setdefault(family, row["label"])
        if prior != row["label"]:
            raise ValueError("Controlled families must have a consistent label")
    return mapping


def splits(rows):
    for family in sorted(groups(rows)):
        yield ([i for i, row in enumerate(rows) if row["family_id"] != family],
               [i for i, row in enumerate(rows) if row["family_id"] == family])


def out_of_fold(rows, names, regularization, window):
    result = np.empty(len(rows))
    for train, test in splits(rows):
        model = fit([rows[i] for i in train], names, regularization, window)
        result[test] = probabilities(model, [rows[i] for i in test], names, window)
    return result


def select(rows, names):
    truth = [row["label"] for row in rows]
    windows = WINDOWS if INTERACTION in names else (500,)
    best_key, best_setting = None, None
    for c, window in product(C_GRID, windows):
        scores = out_of_fold(rows, names, c, window)
        for threshold in THRESHOLDS:
            score = balanced_accuracy_score(truth, scores >= threshold)
            key = (score, -abs(threshold - 0.5), -c, -abs(window - 500), -window)
            if best_key is None or key > best_key:
                best_key, best_setting = key, (c, window, threshold)
    return best_setting


def nested(rows, names):
    scores, predicted = np.empty(len(rows)), np.empty(len(rows), dtype=int)
    for train, test in splits(rows):
        fit_rows, test_rows = [rows[i] for i in train], [rows[i] for i in test]
        c, window, threshold = select(fit_rows, names)
        model = fit(fit_rows, names, c, window)
        scores[test] = probabilities(model, test_rows, names, window)
        predicted[test] = scores[test] >= threshold
    return scores, predicted



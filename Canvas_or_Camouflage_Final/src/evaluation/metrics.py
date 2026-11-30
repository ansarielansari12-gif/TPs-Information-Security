"""Confusion counts and classification metrics for labeled samples."""

from collections import defaultdict
from math import sqrt
from random import Random

import numpy as np


def divide(numerator, denominator):
    return numerator / denominator if denominator else None


def metrics(truth, predictions):
    pairs = list(zip(truth, predictions, strict=True))
    tp = sum(a == b == 1 for a, b in pairs)
    tn = sum(a == b == 0 for a, b in pairs)
    fp = sum(a == 0 and b == 1 for a, b in pairs)
    fn = sum(a == 1 and b == 0 for a, b in pairs)
    recall, specificity = divide(tp, tp + fn), divide(tn, tn + fp)
    return {
        "tp": tp, "fp": fp, "tn": tn, "fn": fn,
        "precision": divide(tp, tp + fp), "recall": recall,
        "f1": divide(2 * tp, 2 * tp + fp + fn), "fpr": divide(fp, fp + tn),
        "balanced_accuracy": (recall + specificity) / 2
        if recall is not None and specificity is not None else None,
    }


def adjusted_precision(result):
    recall, fpr = result["recall"], result["fpr"]
    if recall is None or fpr is None:
        return {}
    return {str(rate): divide(recall * rate, recall * rate + fpr * (1 - rate))
            for rate in (0.001, 0.01, 0.05, 0.1, 0.5)}


def family_metrics(rows, predictions):
    grouped = defaultdict(list)
    for row, prediction in zip(rows, predictions, strict=True):
        grouped[row["family_id"]].append((row["label"], prediction))
    return {family: metrics(*zip(*pairs)) for family, pairs in sorted(grouped.items())}


def wilson(positive, total):
    if not total:
        return None
    z = 1.959963984540054
    proportion = positive / total
    scale = 1 + z * z / total
    center = (proportion + z * z / (2 * total)) / scale
    radius = z * sqrt(proportion * (1 - proportion) / total + z * z / (4 * total**2)) / scale
    return [max(0.0, center - radius), min(1.0, center + radius)]


def cluster_intervals(rows, detectors, *, draws=2000, seed=431):
    """Resample complete groups, preserving class composition and paired predictions."""
    grouped = defaultdict(list)
    for row in rows:
        if row["label"] in (0, 1):
            grouped[row["family_id"]].append(row)
    strata = defaultdict(list)
    for family in sorted(grouped):
        cluster = grouped[family]
        strata[tuple(sorted({row["label"] for row in cluster}))].append(cluster)
    if len(grouped) < 2:
        return {}
    fields = ("balanced_accuracy", "f1", "fpr", "recall")
    values = {name: defaultdict(list) for name in (*detectors, "D_minus_D0")}
    rng = Random(seed)
    for _ in range(draws):
        sample = [row for stratum in strata.values()
                  for cluster in rng.choices(stratum, k=len(stratum)) for row in cluster]
        truth = [row["label"] for row in sample]
        scores = {name: metrics(truth, (row[name] for row in sample)) for name in detectors}
        for name, result in scores.items():
            for field in fields:
                if result[field] is not None:
                    values[name][field].append(result[field])
        if {"D", "D0"} <= scores.keys():
            for field in fields:
                a, b = scores["D"][field], scores["D0"][field]
                if a is not None and b is not None:
                    values["D_minus_D0"][field].append(a - b)
    return {name: {field: np.quantile(samples, [0.025, 0.975]).tolist()
                   for field, samples in result.items()}
            for name, result in values.items() if result}

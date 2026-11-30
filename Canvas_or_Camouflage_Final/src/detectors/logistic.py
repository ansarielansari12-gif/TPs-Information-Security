"""L2 logistic regression with deterministic fold-local preprocessing."""

from collections import Counter

from sklearn.compose import ColumnTransformer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from src.features.extract_canvas_features import CORE, DRAWING, GEOMETRY, INTERACTION, METHOD, PUBLISHED, TIME

D_FEATURES = tuple(name for name in CORE if name not in {
    "same_render_extracted_twice", "draw_before_readback",
})
FEATURE_SETS = {
    "D0": PUBLISHED,
    "D": D_FEATURES,
    "D_minus_interaction": tuple(name for name in D_FEATURES if name != INTERACTION),
    "D_plus_timing": (*D_FEATURES, TIME),
    "D_minus_drawing": tuple(name for name in D_FEATURES if name not in DRAWING),
    "D_minus_geometry": tuple(name for name in D_FEATURES if name not in GEOMETRY),
}
ALLOWED = frozenset((*CORE, TIME))


def materialize(row, window):
    delta = row["interaction_delta_ms"]
    return {**row["features"], INTERACTION: delta is not None and 0 <= delta <= window}


def matrix(rows, names, window):
    if not names or len(set(names)) != len(names) or set(names) - ALLOWED:
        raise ValueError("Training columns must be unique approved feature names")
    return [[materialize(row, window)[name] for name in names] for row in rows]


def fit(rows, names, regularization, window):
    categorical = [index for index, name in enumerate(names) if name == METHOD]
    scaled = [index for index, name in enumerate(names) if name in {GEOMETRY[0], TIME}]
    preprocess = ColumnTransformer([
        ("categorical", OneHotEncoder(handle_unknown="ignore"), categorical),
        ("continuous", StandardScaler(), scaled),
    ], remainder="passthrough")
    model = make_pipeline(preprocess, LogisticRegression(
        C=regularization, solver="liblinear", random_state=42, max_iter=1000,
    ))
    per_family = Counter(row["family_id"] for row in rows)
    per_label = Counter(dict((row["family_id"], row["label"]) for row in rows).values())
    weights = [len(rows) / (2 * per_label[row["label"]] * per_family[row["family_id"]])
               for row in rows]
    model.fit(matrix(rows, names, window), [row["label"] for row in rows],
              logisticregression__sample_weight=weights)
    return model


def probabilities(model, rows, names, window):
    return model.predict_proba(matrix(rows, names, window))[:, 1]

"""Fixed comparison rules and an interpretable contextual score."""

from src.features.extract_canvas_features import INTERACTION

MAIN_DETECTORS = ("B1", "B2", "C", "D0", "D")
SANITY_REFERENCES = ("Dummy", "A")


def b1(f):
    return (f["b1_canvas_minimum_size"]
            and (f["text_has_10_distinct_characters"] or f["text_uses_2plus_colors"])
            and not (f["save_or_restore_present"] or f["b1_direct_listener"])
            and f["b1_extraction"])


def b2(f):
    return not (f["lossy_output"] or not f["b1_canvas_minimum_size"]
                or f["save_or_restore_present"])


def context_score(f):
    return (
        2 * int(b1(f))
        + int(f["repeated_same_canvas_readback"])
        + int(f["hidden_or_off_dom"])
        + int(f["draw_before_readback"])
        - int(f["lossy_output"])
        - int(f["tiny_canvas_or_region"])
        - int(f["save_or_restore_present"])
        - int(f[INTERACTION])
    )


RULES = {
    "Dummy": lambda _: 0,
    "A": lambda _: 1,
    "B1": b1,
    "B2": b2,
    "C": lambda features: context_score(features) >= 2,
}

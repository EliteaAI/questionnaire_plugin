"""Side-by-side comparison of two evaluations of one gold set (pure, no database).

The pattern of ``core/configs/compare.py``: the caller loads the rows, this module only reads
their score dicts. A metric a score file does not hold (an older scores version) reads as ``None``.
"""

from __future__ import annotations

from typing import Any

# How bad the outcome of a matched question is; every other outcome (ok, gap, no_result) is not bad.
BADNESS = {"wrong": 5, "false_positive": 4, "false_not_found": 3, "partly_correct": 2, "reference_miss": 1}
MAX_ROWS = 200
CORRECTNESS_KEYS = frozenset({"correct_rate", "partly_correct_rate", "wrong_rate"})
# (key, label, kind): a rate is a share from 0 to 1, a count is a whole number
METRICS = (
    ("correct_rate", "Correct", "rate"),
    ("partly_correct_rate", "Partly correct", "rate"),
    ("wrong_rate", "Wrong", "rate"),
    ("reference_accuracy", "Reference accuracy", "rate"),
    ("coverage", "Coverage", "rate"),
    ("flag_rate", "Flag rate", "rate"),
    ("not_found_agreement", "Not-found agreement", "rate"),
    ("false_not_found_rate", "False not-found", "rate"),
    ("false_positive_rate", "False positive", "rate"),
    ("error_rate", "Error rate", "rate"),
    ("gold_gaps", "Gaps (not scored)", "count"),
    ("gaps_answered", "Gaps the app answered", "count"),
    ("gold_no_info", "Intended not found", "count"),
)


class CompareError(ValueError):
    """The two evaluations cannot be compared."""


def metric_value(scores: dict[str, Any], key: str) -> Any:
    source = (scores.get("correctness") or {}) if key in CORRECTNESS_KEYS else scores
    value = source.get(key)
    return None if isinstance(value, bool) or not isinstance(value, (int, float)) else value


def metric_rows(a_scores: dict[str, Any], b_scores: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per metric: the value of a, of b and ``b - a`` (``None`` when either is missing)."""
    rows = []
    for key, label, kind in METRICS:
        a, b = metric_value(a_scores, key), metric_value(b_scores, key)
        change = None if a is None or b is None else (round(b - a, 4) if kind == "rate" else b - a)
        rows.append({"key": key, "label": label, "kind": kind, "a": a, "b": b, "change": change})
    return rows


def _by_key(scores: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(str(i.get("group") or ""), str(i.get("client_number") or "")): i for i in scores.get("items") or []}


def _questions(a_scores: dict[str, Any], b_scores: dict[str, Any]) -> dict[str, Any]:
    a_items, b_items = _by_key(a_scores), _by_key(b_scores)
    counts = {"better": 0, "worse": 0, "same": 0}
    rows: list[dict[str, Any]] = []
    shown = {"better": 0, "worse": 0}
    for key, a in a_items.items():
        b = b_items.get(key)
        if b is None:
            continue
        gap = BADNESS.get(a.get("outcome"), 0) - BADNESS.get(b.get("outcome"), 0)
        change = "better" if gap > 0 else "worse" if gap < 0 else "same"
        counts[change] += 1
        if change != "same" and shown[change] < MAX_ROWS:
            shown[change] += 1
            rows.append({"group": key[0], "client_number": key[1], "a": a.get("outcome"), "b": b.get("outcome"),
                         "a_grade": a.get("grade"), "b_grade": b.get("grade"), "change": change})
    return {**counts, "only_a": len(a_items.keys() - b_items.keys()), "only_b": len(b_items.keys() - a_items.keys()),
            "rows": rows}


def _notes(a_scores: dict[str, Any], b_scores: dict[str, Any]) -> list[str]:
    a_judge, b_judge = a_scores.get("correctness") or {}, b_scores.get("correctness") or {}
    notes = []
    if bool(a_judge) != bool(b_judge):
        notes.append("Only one of the two evaluations has judge grades.")
    if a_judge.get("rubric_sha") and b_judge.get("rubric_sha") and a_judge["rubric_sha"] != b_judge["rubric_sha"]:
        notes.append("The judge prompt differs between the two evaluations: compare the grades with care.")
    if a_judge.get("judge_model") != b_judge.get("judge_model") and a_judge and b_judge:
        notes.append("The judge model differs between the two evaluations.")
    if a_scores.get("version") != b_scores.get("version"):
        notes.append("The scores versions differ: a metric that an older evaluation lacks shows as n/a.")
    if "items" not in a_scores or "items" not in b_scores:
        notes.append("An older evaluation has no per-question results, so the questions are not compared.")
    return notes


def compare_scores(a_scores: dict[str, Any], b_scores: dict[str, Any]) -> dict[str, Any]:
    """The metric rows, the question changes and the notes of two score files of one gold set."""
    return {"metrics": metric_rows(a_scores, b_scores), "questions": _questions(a_scores, b_scores),
            "notes": _notes(a_scores, b_scores)}


def compare_evaluations(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """``a`` and ``b`` hold ``gold_set_id`` and ``scores``. Two gold sets are refused: their questions differ."""
    if a.get("gold_set_id") != b.get("gold_set_id"):
        raise CompareError("the evaluations belong to two different gold sets")
    return compare_scores(a.get("scores") or {}, b.get("scores") or {})

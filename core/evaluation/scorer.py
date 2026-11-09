"""Scoring of a run against a gold set: pure code, plus an optional LLM judge for correctness.

Gold and run questions are matched by exact (stripped) client number. When several gold
questions share a number (two sheets may reuse them) the run question's group picks one;
a number that stays ambiguous is not scored and counted as ``unmatched_run``.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable, Sequence

from sqlalchemy.orm import Session

from ..db.models import Evaluation, GoldQuestion, Run, RunAnswer, RunQuestion
from ..db.scoped import new_scoped, scoped_select
from ..defaults import default_for
from .gold import is_no_info

SCORES_VERSION = 1
JUDGE_WORKERS = 4
MAX_DETAILS = 2000
ANSWERED = ("answered", "suggested")


def _basename(name: Any) -> str:
    return str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip().lower()


def _page(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def named_references(acceptable: Iterable[dict]) -> list[dict]:
    return [a for a in acceptable or [] if _basename(a.get("name"))]


def score_references(answer_refs: Sequence[dict], acceptable: Sequence[dict]) -> dict[str, Any]:
    """``doc_hit``: a reference names an acceptable document. ``page_hit``: its page is one of that
    document's acceptable pages (an acceptable entry without pages accepts any page)."""
    accepted: dict[str, list[dict]] = {}
    for entry in named_references(acceptable):
        accepted.setdefault(_basename(entry["name"]), []).append(entry)
    doc_hit = page_hit = False
    for ref in answer_refs or []:
        entries = accepted.get(_basename(ref.get("name")))
        if not entries:
            continue
        doc_hit = True
        page = _page(ref.get("page_number"))
        if any(not e.get("pages") or (page is not None and page in e["pages"]) for e in entries):
            page_hit = True
    return {"doc_hit": doc_hit, "page_hit": page_hit, "n_refs": len(answer_refs or [])}


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def _match(gold_questions: Sequence, pairs: Sequence[tuple]) -> tuple[list[tuple], int, int]:
    by_number: dict[str, list] = {}
    for gold in gold_questions:
        number = (gold.client_number or "").strip()
        if number:
            by_number.setdefault(number, []).append(gold)

    def group_of(gold) -> str:
        return next((str(r["group"]).strip().lower() for r in gold.acceptable_references or [] if r.get("group")), "")

    matched: list[tuple] = []
    used: set[int] = set()
    for question, answer in pairs:
        candidates = by_number.get((question.client_number or "").strip(), [])
        if len(candidates) > 1:
            group = (question.group or "").strip().lower()
            candidates = [g for g in candidates if group and group_of(g) == group]
        if len(candidates) == 1 and id(candidates[0]) not in used:
            used.add(id(candidates[0]))
            matched.append((candidates[0], question, answer))
    return matched, len(gold_questions) - len(matched), len(pairs) - len(matched)


def _has_answer(gold) -> bool:
    return bool((gold.approved_answer or "").strip()) and not is_no_info(gold.approved_answer)


def _judge_message(gold, answer) -> str:
    reference = "no information found" if is_no_info(gold.approved_answer) else gold.approved_answer
    return f"Question:\n{gold.text}\n\nApproved answer:\n{reference}\n\nAnswer to grade:\n{answer.answer_en}"


def _judge_one(judge, model, system: str, gold, answer) -> dict[str, Any]:
    messages = [{"role": "system", "content": system}, {"role": "user", "content": _judge_message(gold, answer)}]
    payload, _result = judge.complete_json(messages, model=model)
    score = payload.get("score") if isinstance(payload, dict) else None
    if isinstance(score, bool) or score not in (0, 1, 2):
        raise ValueError("judge answered without a 0/1/2 score")
    return {"client_number": gold.client_number, "score": int(score), "reason": str(payload.get("reason") or "")[:500]}


def _judge_all(judge, model, matched: list[tuple], max_judge: int | None) -> dict[str, Any]:
    system = default_for("prompt.judge")
    todo = [(g, a) for g, _q, a in matched
            if a is not None and (g.approved_answer or "").strip() and (a.answer_en or "").strip()]
    if max_judge is not None:
        todo = todo[:max_judge]

    def run(item):
        try:
            return _judge_one(judge, model, system, *item)
        except Exception:  # a failed judge call is an error, never a score
            return None

    with ThreadPoolExecutor(max_workers=JUDGE_WORKERS) as pool:
        outcomes = list(pool.map(run, todo))
    details = [o for o in outcomes if o is not None]
    histogram = {str(s): sum(1 for d in details if d["score"] == s) for s in (0, 1, 2)}
    return {
        "judge_model": model,
        "judged": len(details),
        "judge_errors": len(outcomes) - len(details),
        "correctness_mean": round(sum(d["score"] for d in details) / (2 * len(details)), 4) if details else None,
        "correctness_histogram": histogram,
        "details": details[:MAX_DETAILS],
    }


def evaluate(gold_questions: Sequence, pairs: Sequence[tuple], *, judge: Any = None,
             judge_model: str | None = None, max_judge: int | None = None) -> dict[str, Any]:
    """``pairs`` is ``[(RunQuestion, RunAnswer | None)]``. Returns a JSON-serialisable dict.

    Status histogram, flag and error rates describe the whole run; everything else is over the
    questions that matched a gold question.
    """
    matched, unmatched_gold, unmatched_run = _match(gold_questions, pairs)

    statuses: dict[str, int] = {}
    answered_rows = flagged = errors = 0
    for _question, answer in pairs:
        status = answer.status if answer is not None else "pending"
        statuses[status] = statuses.get(status, 0) + 1
        if answer is not None:
            answered_rows += 1
            flagged += bool(answer.flags)
            errors += status == "error"

    with_answer = covered = gold_no_info = nf_agree = false_nf = false_pos = 0
    ref_total = doc_hits = page_hits = 0
    for gold, _question, answer in matched:
        status = answer.status if answer is not None else "pending"
        if is_no_info(gold.approved_answer):
            gold_no_info += 1
            nf_agree += status == "not_found"
            false_pos += status in ANSWERED
        elif _has_answer(gold):
            with_answer += 1
            covered += status in ANSWERED
            false_nf += status == "not_found"
            if status in ANSWERED and named_references(gold.acceptable_references):
                ref_total += 1
                scored = score_references(answer.references or [], gold.acceptable_references)
                doc_hits += scored["doc_hit"]
                page_hits += scored["page_hit"]

    scores: dict[str, Any] = {
        "version": SCORES_VERSION,
        "gold_questions": len(gold_questions),
        "run_questions": len(pairs),
        "matched": len(matched),
        "unmatched_gold": unmatched_gold,
        "unmatched_run": unmatched_run,
        "gold_with_answer": with_answer,
        "gold_no_info": gold_no_info,
        "coverage": _ratio(covered, with_answer),
        "not_found_agreement": _ratio(nf_agree, gold_no_info),
        "false_not_found": false_nf,
        "false_not_found_rate": _ratio(false_nf, with_answer),
        "false_positive": false_pos,
        "false_positive_rate": _ratio(false_pos, gold_no_info),
        "reference_scored": ref_total,
        "reference_doc_accuracy": _ratio(doc_hits, ref_total),
        "reference_page_accuracy": _ratio(page_hits, ref_total),
        "flag_rate": _ratio(flagged, answered_rows),
        "error_rate": _ratio(errors, answered_rows),
        "status_histogram": statuses,
    }
    if judge is not None:
        scores["correctness"] = _judge_all(judge, judge_model, matched, max_judge)
    json.dumps(scores)  # fail early if something non-serialisable slipped in
    return scores


def load_pairs(session: Session, project_id: int, run_id: int) -> list[tuple]:
    """``(RunQuestion, final RunAnswer | None)`` for the run, in ordinal order; the newest attempt wins."""
    questions = session.execute(scoped_select(RunQuestion, project_id, RunQuestion.run_id == run_id)
                                .order_by(RunQuestion.ordinal)).scalars().all()
    latest: dict[int, RunAnswer] = {}
    for answer in session.execute(scoped_select(RunAnswer, project_id, RunAnswer.run_id == run_id,
                                                RunAnswer.is_final.is_(True))
                                  .order_by(RunAnswer.attempt)).scalars():
        latest[answer.run_question_id] = answer
    return [(q, latest.get(q.id)) for q in questions]


def run_configuration(run: Run, pairs: Sequence[tuple]) -> dict[str, Any]:
    """What produced the answers: the run's settings snapshot plus the models and prompt versions seen."""
    answers = [a for _q, a in pairs if a is not None]
    return {
        "run": {"id": run.id, "name": run.name, "status": run.status, "language": run.language,
                "config_version_id": run.config_version_id},
        "models": sorted({a.model for a in answers if a.model}),
        "prompt_versions": sorted({a.prompt_version for a in answers if a.prompt_version is not None}),
        "settings_snapshot": run.settings_snapshot or {},
    }


def evaluate_run(session: Session, project_id: int, gold_set_id: int, run: Run, *, judge: Any = None,
                 judge_model: str | None = None, max_judge: int | None = None) -> tuple[Evaluation, list[tuple]]:
    """Score ``run`` against the gold set and add the Evaluation row; the caller commits."""
    gold_questions = session.execute(scoped_select(GoldQuestion, project_id, GoldQuestion.gold_set_id == gold_set_id)
                                     .order_by(GoldQuestion.id)).scalars().all()
    pairs = load_pairs(session, project_id, run.id)
    scores = evaluate(gold_questions, pairs, judge=judge, judge_model=judge_model, max_judge=max_judge)
    evaluation = new_scoped(Evaluation, project_id, gold_set_id=gold_set_id, run_id=run.id, scores=scores)
    session.add(evaluation)
    session.flush()
    return evaluation, pairs


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def render_report(scores: dict[str, Any], *, run: Any, gold_set: Any, config: dict[str, Any]) -> str:
    """Markdown body of a baseline report."""
    rows = [
        ("Coverage (answered or suggested, gold has an answer)", _pct(scores.get("coverage")),
         f"{scores.get('gold_with_answer', 0)} questions"),
        ("Not-found agreement (gold: no information)", _pct(scores.get("not_found_agreement")),
         f"{scores.get('gold_no_info', 0)} questions"),
        ("False not-found", str(scores.get("false_not_found")), _pct(scores.get("false_not_found_rate"))),
        ("False positive", str(scores.get("false_positive")), _pct(scores.get("false_positive_rate"))),
        ("Reference document accuracy", _pct(scores.get("reference_doc_accuracy")),
         f"{scores.get('reference_scored', 0)} answers"),
        ("Reference page accuracy", _pct(scores.get("reference_page_accuracy")),
         f"{scores.get('reference_scored', 0)} answers"),
        ("Flag rate", _pct(scores.get("flag_rate")), ""),
        ("Error rate", _pct(scores.get("error_rate")), ""),
    ]
    correctness = scores.get("correctness")
    if correctness:
        rows.append(("Correctness (judge, mean of score/2)", _pct(correctness.get("correctness_mean")),
                     f"{correctness['judged']} judged, {correctness['judge_errors']} errors, "
                     f"model {correctness.get('judge_model') or 'default'}; "
                     f"0/1/2 = {'/'.join(str(correctness['correctness_histogram'][k]) for k in '012')}"))
    lines = [
        f"# Evaluation: run {getattr(run, 'id', '?')} ({getattr(run, 'name', '')}) against gold set "
        f"{getattr(gold_set, 'id', '?')} ({getattr(gold_set, 'name', '')})",
        "",
        f"Matched {scores.get('matched', 0)} of {scores.get('run_questions', 0)} run questions and "
        f"{scores.get('gold_questions', 0)} gold questions; unmatched gold {scores.get('unmatched_gold', 0)}, "
        f"unmatched run {scores.get('unmatched_run', 0)}.",
        "",
        "| Metric | Value | Basis |",
        "|---|---|---|",
        *[f"| {name} | {value} | {basis} |" for name, value, basis in rows],
        "",
        "Status histogram (whole run): " + ", ".join(f"{k} {v}" for k, v in sorted(scores.get("status_histogram", {}).items())),
        "",
        "## Run configuration",
        "",
        "```json",
        json.dumps(config, indent=2, sort_keys=True, default=str),
        "```",
        "",
    ]
    return "\n".join(lines)

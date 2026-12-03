"""Scoring of a run against a gold set: pure code, plus an optional LLM judge for correctness.

Gold and run questions are matched by exact (stripped) client number. When several gold
questions share a number (two sheets may reuse them) the run question's group picks one;
a number that stays ambiguous is not scored and counted as ``unmatched_run``.

A gold question is one of three kinds. ``answer``: it has an approved answer, so it is scored.
``not_found``: the file says on purpose that the documents hold no answer, so it is scored too.
``gap``: nobody reviewed it (empty answer), so it is never scored; only counted.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable, Sequence

from sqlalchemy.orm import Session

from ..db.models import Evaluation, GoldQuestion, Run, RunAnswer, RunQuestion
from ..db.scoped import new_scoped, scoped_select
from ..defaults import default_for
from .compare import BADNESS, compare_scores, metric_value
from .gold import is_no_info

SCORES_VERSION = 2
JUDGE_WORKERS = 4
MAX_DETAILS = 2000  # judge details kept, and per-question items kept
MAX_WORST = 20
DEFAULT_SAMPLE_SIZE = 50
MAX_SAMPLE_SIZE = 200
SAMPLE_TEXT_CHARS = 500
WORST_TEXT_CHARS = 200
ANSWERED = ("answered", "suggested")
PAGE_TOLERANCE = 1
GRADES = {2: "Correct", 1: "Partly correct", 0: "Wrong"}

_SECTION_WORD = re.compile(r"^sections?\s+", re.IGNORECASE)


def _basename(name: Any) -> str:
    return str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip().lower()


def _page(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _section_key(value: Any) -> str:
    """``Section 4.5.2`` and ``4.5.2.`` are one section; ``4.5`` is another."""
    return _SECTION_WORD.sub("", str(value or "").strip()).strip(" .").lower()


def named_references(acceptable: Iterable[dict]) -> list[dict]:
    return [a for a in acceptable or [] if _basename(a.get("name"))]


def _reference_hit(ref: dict, entries: Sequence[dict]) -> bool:
    """A cited reference to an acceptable document is right when one entry of that document accepts it:
    the entry names no page and no section (any place), or the page is within one of an acceptable page,
    or the cited section is an acceptable section."""
    page = _page(ref.get("page_number"))
    cited = {key for key in (_section_key(ref.get("section_number")), _section_key(ref.get("section_title"))) if key}
    for entry in entries:
        pages = entry.get("pages") or []
        sections = {key for key in (_section_key(s) for s in entry.get("sections") or []) if key}
        if not pages and not sections:
            return True
        if page is not None and any(abs(page - p) <= PAGE_TOLERANCE for p in pages):
            return True
        if cited & sections:
            return True
    return False


def score_references(answer_refs: Sequence[dict], acceptable: Sequence[dict]) -> dict[str, Any]:
    """``doc_hit``: a reference names an acceptable document. ``page_hit``: its page is one of that
    document's acceptable pages (an acceptable entry without pages accepts any page). ``ref_hits`` of
    ``ref_total`` cited references are right by the looser rule of ``_reference_hit``, which also reads sections."""
    accepted: dict[str, list[dict]] = {}
    for entry in named_references(acceptable):
        accepted.setdefault(_basename(entry["name"]), []).append(entry)
    doc_hit = page_hit = False
    ref_hits = 0
    for ref in answer_refs or []:
        entries = accepted.get(_basename(ref.get("name")))
        if not entries:
            continue
        doc_hit = True
        page = _page(ref.get("page_number"))
        if any(not e.get("pages") or (page is not None and page in e["pages"]) for e in entries):
            page_hit = True
        ref_hits += _reference_hit(ref, entries)
    return {"doc_hit": doc_hit, "page_hit": page_hit, "n_refs": len(answer_refs or []),
            "ref_hits": ref_hits, "ref_total": len(answer_refs or [])}


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def group_of(gold) -> str:
    """The group (sheet) of a gold question, kept on its references; empty when the file names none."""
    return next((str(r["group"]).strip() for r in gold.acceptable_references or [] if r.get("group")), "")


def _key(gold) -> tuple[str, str]:
    return group_of(gold), (gold.client_number or "").strip()


def _match(gold_questions: Sequence, pairs: Sequence[tuple]) -> tuple[list[tuple], int, int]:
    by_number: dict[str, list] = {}
    for gold in gold_questions:
        number = (gold.client_number or "").strip()
        if number:
            by_number.setdefault(number, []).append(gold)

    matched: list[tuple] = []
    used: set[int] = set()
    for question, answer in pairs:
        candidates = by_number.get((question.client_number or "").strip(), [])
        if len(candidates) > 1:
            group = (question.group or "").strip().lower()
            candidates = [g for g in candidates if group and group_of(g).lower() == group]
        if len(candidates) == 1 and id(candidates[0]) not in used:
            used.add(id(candidates[0]))
            matched.append((candidates[0], question, answer))
    return matched, len(gold_questions) - len(matched), len(pairs) - len(matched)


def _has_answer(gold) -> bool:
    return bool((gold.approved_answer or "").strip()) and not is_no_info(gold.approved_answer)


def _kind(gold) -> str:
    if is_no_info(gold.approved_answer):
        return "not_found"
    return "answer" if _has_answer(gold) else "gap"


def _judge_message(gold, answer) -> str:
    reference = "no information found" if is_no_info(gold.approved_answer) else gold.approved_answer
    return f"Question:\n{gold.text}\n\nApproved answer:\n{reference}\n\nAnswer to grade:\n{answer.answer_en}"


def _judge_one(judge, model, system: str, gold, answer) -> dict[str, Any]:
    messages = [{"role": "system", "content": system}, {"role": "user", "content": _judge_message(gold, answer)}]
    payload, _result = judge.complete_json(messages, model=model)
    score = payload.get("score") if isinstance(payload, dict) else None
    if isinstance(score, bool) or score not in (0, 1, 2):
        raise ValueError("judge answered without a 0/1/2 score")
    return {"group": group_of(gold), "client_number": gold.client_number, "score": int(score),
            "reason": str(payload.get("reason") or "")[:500]}


def _judge_all(judge, model, matched: list[tuple], max_judge: int | None) -> dict[str, Any]:
    system = default_for("prompt.judge")
    # a gap or an intended "not found" has no approved text to grade against, so it is never judged
    todo = [(g, a) for g, _q, a in matched if a is not None and _has_answer(g) and (a.answer_en or "").strip()]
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
    counts = {"correct": histogram["2"], "partly_correct": histogram["1"], "wrong": histogram["0"]}
    return {
        "judge_model": model,
        "judged": len(details),
        "judge_errors": len(outcomes) - len(details),
        "correctness_mean": round(sum(d["score"] for d in details) / (2 * len(details)), 4) if details else None,
        "correctness_histogram": histogram,
        **counts,
        "correct_rate": _ratio(counts["correct"], len(details)),
        "partly_correct_rate": _ratio(counts["partly_correct"], len(details)),
        "wrong_rate": _ratio(counts["wrong"], len(details)),
        "rubric_sha": hashlib.sha256(system.encode("utf-8")).hexdigest()[:12],
        "details": details[:MAX_DETAILS],
    }


def _outcome(kind: str, status: str, grade: str | None, reference_hit: bool | None) -> str:
    if kind == "gap":
        return "gap"
    if kind == "not_found":
        if status in ANSWERED:
            return "false_positive"
        return "ok" if status == "not_found" else "no_result"
    if status == "not_found":
        return "false_not_found"
    if status not in ANSWERED:
        return "no_result"
    if grade == GRADES[0]:
        return "wrong"
    if grade == GRADES[1]:
        return "partly_correct"
    return "reference_miss" if reference_hit is False else "ok"


def _cut(text: Any, limit: int) -> str:
    return str(text or "")[:limit]


def _sample(gold_questions: Sequence, judged: dict, texts: dict, size: int, seed: int) -> list[dict[str, Any]]:
    """The picks of the shuffled gold questions that have an approved answer and that this evaluation judged.
    The shuffle depends on the gold questions and the seed only, so two evaluations of one gold set draw
    the same questions and a person can compare their grades."""
    keys = sorted({_key(g) for g in gold_questions if _has_answer(g)})
    random.Random(seed).shuffle(keys)
    picks = [key for key in keys if key in judged][:size]
    return [{"group": key[0], "client_number": key[1], "question": _cut(texts[key][0], SAMPLE_TEXT_CHARS),
             "approved_answer": _cut(texts[key][1], SAMPLE_TEXT_CHARS),
             "answer": _cut(texts[key][2], SAMPLE_TEXT_CHARS), "grade": GRADES[judged[key]["score"]],
             "reason": _cut(judged[key]["reason"], SAMPLE_TEXT_CHARS)} for key in picks]


def _groups(gold_questions: Sequence) -> tuple[dict[str, dict[str, int]], list[dict[str, Any]]]:
    groups: dict[str, dict[str, int]] = {}
    for gold in gold_questions:
        entry = groups.setdefault(group_of(gold), {"questions": 0, "scored": 0, "gaps": 0})
        entry["questions"] += 1
        gap = _kind(gold) == "gap"
        entry["gaps"] += gap
        entry["scored"] += not gap
    unscored = [{"group": name, "questions": entry["questions"]} for name, entry in groups.items() if not entry["scored"]]
    return groups, unscored


def evaluate(gold_questions: Sequence, pairs: Sequence[tuple], *, judge: Any = None,
             judge_model: str | None = None, max_judge: int | None = None,
             sample_size: int = DEFAULT_SAMPLE_SIZE, sample_seed: int | None = None) -> dict[str, Any]:
    """``pairs`` is ``[(RunQuestion, RunAnswer | None)]``. Returns a JSON-serialisable dict.

    Status histogram, flag and error rates describe the whole run; everything else is over the
    questions that matched a gold question, except ``groups``, which describe the gold file.
    Gaps stay out of every rate and out of the judge; ``gold_gaps`` and ``gaps_answered`` count them.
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

    correctness = _judge_all(judge, judge_model, matched, max_judge) if judge is not None else None
    judged = {_key_of_detail(d): d for d in correctness["details"]} if correctness else {}

    with_answer = covered = gold_no_info = nf_agree = false_nf = false_pos = gaps = gaps_answered = 0
    ref_total = doc_hits = page_hits = cited = cited_hits = 0
    items: list[dict[str, Any]] = []
    texts: dict[tuple[str, str], tuple[Any, Any, Any]] = {}
    for gold, _question, answer in matched:
        status = answer.status if answer is not None else "pending"
        kind, key = _kind(gold), _key(gold)
        reference_hit = None
        if kind == "not_found":
            gold_no_info += 1
            nf_agree += status == "not_found"
            false_pos += status in ANSWERED
        elif kind == "gap":
            gaps += 1
            gaps_answered += status in ANSWERED
        else:
            with_answer += 1
            covered += status in ANSWERED
            false_nf += status == "not_found"
            if status in ANSWERED and named_references(gold.acceptable_references):
                ref_total += 1
                scored = score_references(answer.references or [], gold.acceptable_references)
                doc_hits += scored["doc_hit"]
                page_hits += scored["page_hit"]
                cited += scored["ref_total"]
                cited_hits += scored["ref_hits"]
                reference_hit = scored["ref_hits"] > 0
            if answer is not None:
                texts[key] = (gold.text, gold.approved_answer, answer.answer_en)
        detail = judged.get(key)
        grade = GRADES[detail["score"]] if detail else None
        items.append({"group": key[0], "client_number": key[1], "kind": kind, "status": status, "grade": grade,
                      "reference_hit": reference_hit, "outcome": _outcome(kind, status, grade, reference_hit),
                      "text": _cut(gold.text, WORST_TEXT_CHARS)})

    bad = sorted((i for i in items if i["outcome"] in BADNESS), key=lambda i: -BADNESS[i["outcome"]])
    groups, unscored_groups = _groups(gold_questions)
    seed = 0 if sample_seed is None else sample_seed
    sample = _sample(gold_questions, judged, texts, max(0, min(sample_size, MAX_SAMPLE_SIZE)), seed) if judged else []

    scores: dict[str, Any] = {
        "version": SCORES_VERSION,
        "gold_questions": len(gold_questions),
        "run_questions": len(pairs),
        "matched": len(matched),
        "unmatched_gold": unmatched_gold,
        "unmatched_run": unmatched_run,
        "gold_with_answer": with_answer,
        "gold_no_info": gold_no_info,
        "gold_gaps": gaps,
        "gaps_answered": gaps_answered,
        "coverage": _ratio(covered, with_answer),
        "not_found_agreement": _ratio(nf_agree, gold_no_info),
        "false_not_found": false_nf,
        "false_not_found_rate": _ratio(false_nf, with_answer),
        "false_positive": false_pos,
        "false_positive_rate": _ratio(false_pos, gold_no_info),
        "reference_scored": ref_total,
        "reference_doc_accuracy": _ratio(doc_hits, ref_total),
        "reference_page_accuracy": _ratio(page_hits, ref_total),
        "references_cited": cited,
        "reference_accuracy": _ratio(cited_hits, cited),
        "flag_rate": _ratio(flagged, answered_rows),
        "error_rate": _ratio(errors, answered_rows),
        "status_histogram": statuses,
        "groups": groups,
        "unscored_groups": unscored_groups,
        "items": [{k: v for k, v in i.items() if k != "text"} for i in items[:MAX_DETAILS]],
        "items_truncated": len(items) > MAX_DETAILS,
        "worst": bad[:MAX_WORST],
        "sample_seed": seed,
        "sample": sample,
    }
    if correctness is not None:
        scores["correctness"] = correctness
    json.dumps(scores)  # fail early if something non-serialisable slipped in
    return scores


def _key_of_detail(detail: dict[str, Any]) -> tuple[str, str]:
    return str(detail.get("group") or ""), str(detail.get("client_number") or "").strip()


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


def previous_evaluation(session: Session, project_id: int, gold_set_id: int) -> Evaluation | None:
    """The newest evaluation of the gold set in the project: what a new evaluation compares itself with."""
    return session.execute(scoped_select(Evaluation, project_id, Evaluation.gold_set_id == gold_set_id)
                           .order_by(Evaluation.id.desc()).limit(1)).scalars().first()


def evaluate_run(session: Session, project_id: int, gold_set_id: int, run: Run, *, judge: Any = None,
                 judge_model: str | None = None, max_judge: int | None = None,
                 sample_size: int = DEFAULT_SAMPLE_SIZE) -> tuple[Evaluation, list[tuple]]:
    """Score ``run`` against the gold set and add the Evaluation row; the caller commits.
    The gold set id seeds the review sample, so every evaluation of one gold set draws the same questions."""
    gold_questions = session.execute(scoped_select(GoldQuestion, project_id, GoldQuestion.gold_set_id == gold_set_id)
                                     .order_by(GoldQuestion.id)).scalars().all()
    pairs = load_pairs(session, project_id, run.id)
    scores = evaluate(gold_questions, pairs, judge=judge, judge_model=judge_model, max_judge=max_judge,
                      sample_size=sample_size, sample_seed=gold_set_id)
    previous = previous_evaluation(session, project_id, gold_set_id)
    evaluation = new_scoped(Evaluation, project_id, gold_set_id=gold_set_id, run_id=run.id, scores=scores,
                            compared_to_evaluation_id=previous.id if previous else None)
    session.add(evaluation)
    session.flush()
    return evaluation, pairs


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _signed(row: dict[str, Any]) -> str:
    change = row["change"]
    if change is None:
        return "n/a"
    return f"{change * 100:+.1f} points" if row["kind"] == "rate" else f"{change:+d}"


def _cell(value: Any, kind: str) -> str:
    if value is None:
        return "n/a"
    return _pct(value) if kind == "rate" else str(value)


def _report_rows(scores: dict[str, Any]) -> list[tuple[str, str, str]]:
    rows = [
        ("Coverage (answered or suggested, gold has an answer)", _pct(scores.get("coverage")),
         f"{scores.get('gold_with_answer', 0)} questions"),
        ("Not-found agreement (gold: intended not found)", _pct(scores.get("not_found_agreement")),
         f"{scores.get('gold_no_info', 0)} questions"),
        ("False not-found", str(scores.get("false_not_found")), _pct(scores.get("false_not_found_rate"))),
        ("False positive", str(scores.get("false_positive")), _pct(scores.get("false_positive_rate"))),
        ("Gap (not scored)", str(scores.get("gold_gaps", 0)),
         f"{scores.get('gaps_answered', 0)} answered by the app"),
        ("Reference accuracy (cited references that are acceptable)", _pct(scores.get("reference_accuracy")),
         f"{scores.get('references_cited', 0)} cited"),
        ("Reference document accuracy", _pct(scores.get("reference_doc_accuracy")),
         f"{scores.get('reference_scored', 0)} answers"),
        ("Reference page accuracy", _pct(scores.get("reference_page_accuracy")),
         f"{scores.get('reference_scored', 0)} answers"),
        ("Flag rate", _pct(scores.get("flag_rate")), ""),
        ("Error rate", _pct(scores.get("error_rate")), ""),
    ]
    correctness = scores.get("correctness")
    if correctness:
        basis = (f"{correctness['judged']} judged, {correctness['judge_errors']} errors, "
                 f"model {correctness.get('judge_model') or 'default'}, rubric {correctness.get('rubric_sha') or 'n/a'}")
        rows.append(("Correct (judge, share of Correct)", _pct(metric_value(scores, "correct_rate")), basis))
        rows.append(("Partly correct", _pct(metric_value(scores, "partly_correct_rate")),
                     f"{correctness.get('partly_correct', 0)} answers"))
        rows.append(("Wrong", _pct(metric_value(scores, "wrong_rate")), f"{correctness.get('wrong', 0)} answers"))
    return rows


def _report_sections(scores: dict[str, Any], previous: dict[str, Any] | None) -> list[str]:
    lines: list[str] = []
    unscored = scores.get("unscored_groups") or []
    if unscored:
        lines += ["## Groups with no scored question", "",
                  *[f"- {g['group'] or '(no group)'}: {g['questions']} questions" for g in unscored], ""]
    worst = scores.get("worst") or []
    if worst:
        lines += ["## Worst questions", "", "| Group | Number | Outcome | Grade | Question |", "|---|---|---|---|---|",
                  *[f"| {w['group']} | {w['client_number']} | {w['outcome']} | {w.get('grade') or ''} | "
                    f"{str(w.get('text') or '').replace('|', '/')} |" for w in worst], ""]
    sample = scores.get("sample") or []
    if sample:
        lines += [f"## Review sample ({len(sample)} judged answers, seed {scores.get('sample_seed')})", ""]
        for item in sample:
            lines += [f"- {item['group']} {item['client_number']}: {item['grade']}. {item['reason']}"]
        lines.append("")
    if previous is not None:
        rows = compare_scores(previous, scores)
        lines += ["## Comparison with the previous evaluation", "", "| Metric | Previous | This | Change |", "|---|---|---|---|",
                  *[f"| {r['label']} | {_cell(r['a'], r['kind'])} | {_cell(r['b'], r['kind'])} | {_signed(r)} |"
                    for r in rows["metrics"]],
                  "", (f"Questions better {rows['questions']['better']}, worse {rows['questions']['worse']}, "
                       f"same {rows['questions']['same']}."), *[f"Note: {n}" for n in rows["notes"]], ""]
    return lines


def render_report(scores: dict[str, Any], *, run: Any, gold_set: Any, config: dict[str, Any],
                  previous: dict[str, Any] | None = None) -> str:
    """Markdown body of a baseline report. ``previous`` is the scores of the earlier evaluation of the gold set."""
    rows = _report_rows(scores)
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
        *_report_sections(scores, previous),
        "## Run configuration",
        "",
        "```json",
        json.dumps(config, indent=2, sort_keys=True, default=str),
        "```",
        "",
    ]
    return "\n".join(lines)

"""The context a question is answered with: the run snapshot and the pure join.

A run keeps the context texts it used, once, when answering starts (``build_snapshot``).
``join_question_context`` reads only that snapshot and one question, so a resumed run, a
test and a later look at the run get the same text. The settings value can change in
between, which is why the limit is stored in the snapshot too.

Order in the prompt, the earlier block wins when contexts disagree: question, group, run,
overall, file. Over the limit the overall block is cut first, then the group block. The
question, run and file blocks are never cut: they are what the person wrote for this
question or this run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from ..db.models import ConfigVersion, Context, ContextVersion, Run, RunQuestion
from ..db.scoped import scoped_select

LEVELS = ("question", "group", "run", "overall", "file")
LABELS = {
    "question": "Question context", "group": "Group context", "run": "Run context",
    "overall": "Overall context", "file": "Context from the file",
}
CUT_ORDER = ("overall", "group")
SEPARATOR = "\n\n"

DEFAULT_LIMIT = 30000
MIN_LIMIT, MAX_LIMIT = 2000, 200000
# Key of a cut record: the joined text is still longer than the limit after both cuts.
UNCUT_KEY = "uncut_chars"


@dataclass
class JoinedContext:
    text: str = ""
    # Level -> characters kept (0 means the block was dropped). Empty when nothing was cut.
    cut: dict[str, int] = field(default_factory=dict)


def clamp_limit(value: Any) -> int:
    """The per-question size limit from the settings, held inside a range a model window can take."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_LIMIT
    return max(MIN_LIMIT, min(int(value), MAX_LIMIT))


def _assemble(bodies: dict[str, str]) -> str:
    return SEPARATOR.join(f"{LABELS[level]}:\n{bodies[level]}" for level in LEVELS if bodies.get(level))


def _fit(bodies: dict[str, str], limit: int) -> tuple[dict[str, str], dict[str, int]]:
    """Cut the overall block, then the group block, until the joined text fits ``limit``."""
    cut: dict[str, int] = {}
    for level in CUT_ORDER:
        if len(_assemble(bodies)) <= limit:
            return bodies, cut
        if not bodies[level]:
            continue
        without = {**bodies, level: ""}
        rest = _assemble(without)
        overhead = len(LABELS[level]) + 2 + (len(SEPARATOR) if rest else 0)
        kept = max(0, min(len(bodies[level]), limit - len(rest) - overhead))
        bodies = {**without, level: bodies[level][:kept]} if kept else without
        cut[level] = kept
    over = len(_assemble(bodies)) - limit
    if over > 0:
        cut[UNCUT_KEY] = len(_assemble(bodies))
    return bodies, cut


def join_question_context(snapshot: dict[str, Any], question: Any) -> JoinedContext:
    """The context text of one question, from the stored snapshot only.

    ``question`` needs ``id``, ``group`` and ``file_context`` (a ``RunQuestion`` or a ``QuestionInput``).
    """
    texts = snapshot.get("texts") or {}

    def block(ids: list[Any]) -> str:
        return SEPARATOR.join(texts[str(i)]["text"] for i in ids if str(i) in texts and texts[str(i)].get("text"))

    attached = (snapshot.get("questions") or {}).get(str(question.id)) or {}
    bodies = {
        "question": block(attached.get("ids") or []),
        "group": block((snapshot.get("groups") or {}).get(question.group or "") or []),
        "run": snapshot.get("run") or "",
        "overall": block(snapshot.get("overall") or []),
        "file": question.file_context or "",
    }
    # The stored limit was clamped when the snapshot was built; the join trusts it.
    fitted, cut = _fit(bodies, int(snapshot.get("limit") or DEFAULT_LIMIT))
    return JoinedContext(text=_assemble(fitted), cut=cut)


def texts_of(session: Session, project_id: int, version_ids: set[int]) -> dict[str, dict[str, Any]]:
    """Version text and name, deleted contexts included: a past run must keep its text."""
    if not version_ids:
        return {}
    rows = session.execute(
        scoped_select(ContextVersion, project_id, ContextVersion.id.in_(sorted(version_ids)))
    ).scalars().all()
    names = {c.id: c.name for c in session.execute(
        scoped_select(Context, project_id, Context.id.in_(sorted({r.context_id for r in rows})))).scalars()}
    return {str(r.id): {"context_id": r.context_id, "version": r.version, "name": names.get(r.context_id), "text": r.text}
            for r in rows}


def build_snapshot(session: Session, run: Run, *, limit: int) -> dict[str, Any]:
    """Collect every context text the run uses; the answering stage stores the result once."""
    overall: list[int] = []
    groups: dict[str, list[int]] = {}
    if run.config_version_id is not None:
        version = session.execute(scoped_select(ConfigVersion, run.project_id, ConfigVersion.id == run.config_version_id)
                                  ).scalar_one_or_none()
        if version is not None:
            overall = [int(i) for i in version.overall_context_version_ids or []]
            for entry in version.group_contexts or []:
                groups[str(entry.get("group"))] = [int(i) for i in entry.get("context_version_ids") or []]
    # Contexts chosen for a group in the review add to the configured ones; one in both lists is sent once.
    for group, ids in (run.review_group_contexts or {}).items():
        groups[group] = list(dict.fromkeys(groups.get(group, []) + [int(i) for i in ids or []]))
    questions = session.execute(
        scoped_select(RunQuestion, run.project_id, RunQuestion.run_id == run.id, RunQuestion.excluded_by_user.is_(False))
        .order_by(RunQuestion.ordinal)).scalars().all()
    wanted = set(overall) | {i for ids in groups.values() for i in ids}
    wanted |= {int(i) for q in questions for i in q.context_version_ids or []}
    snapshot: dict[str, Any] = {
        "limit": limit, "run": run.extra_context or None, "texts": texts_of(session, run.project_id, wanted),
        "overall": overall, "groups": groups, "questions": {},
    }
    # A question entry exists only when it has an attachment or a cut, so the record stays small.
    for q in questions:
        ids = [int(i) for i in q.context_version_ids or []]
        snapshot["questions"][str(q.id)] = {"ids": ids}
        cut = join_question_context(snapshot, q).cut
        if cut:
            snapshot["questions"][str(q.id)]["cut"] = cut
        elif not ids:
            del snapshot["questions"][str(q.id)]
    return snapshot


def cut_questions(snapshot: dict[str, Any]) -> list[int]:
    """Ids of the questions whose overall or group context was shortened."""
    return [int(qid) for qid, entry in (snapshot.get("questions") or {}).items()
            if set(entry.get("cut") or {}) - {UNCUT_KEY}]


def over_limit_questions(snapshot: dict[str, Any]) -> list[int]:
    """Ids of the questions whose text is sent whole although it passes the limit."""
    return [int(qid) for qid, entry in (snapshot.get("questions") or {}).items() if UNCUT_KEY in (entry.get("cut") or {})]


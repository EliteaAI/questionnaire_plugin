#!/usr/bin/python3
# coding=utf-8

"""Evaluation API (PLAN.md §6.5): gold sets and evaluations of a run against one.

GET  /backend/gold-sets                list
POST /backend/gold-sets                multipart: file (.xlsx), name
GET  /backend/gold-sets/<id>           detail with the first questions
POST /backend/evaluations              {gold_set_id, run_id, judge?}
GET  /backend/evaluations?run_id=      list
GET  /backend/evaluations/<id>         one, with scores

The whole area is admin-only (``core/access.py``); queries still use the actor's project.
"""

import flask
from sqlalchemy import func, select

from pylon.core.tools import log, web

from ..core.db.models import Evaluation, GoldQuestion, GoldSet, Run
from ..core.db.scoped import scoped_get, scoped_select
from ..core.evaluation.gold import GoldError, load_gold_set
from ..core.evaluation.scorer import evaluate_run
from ..core.runs.settings_store import effective_settings
from ..web.auth import current_actor
from .api import _error, _json_body

MAX_GOLD_BYTES = 20 * 1024 * 1024
MAX_NAME_LENGTH = 255
DETAIL_QUESTIONS = 50
API_MAX_JUDGE = 200
LIST_LIMIT = 200


def _iso(value):
    return value.isoformat() if value else None


def _evaluation_dict(evaluation: Evaluation) -> dict:
    return {"id": evaluation.id, "gold_set_id": evaluation.gold_set_id, "run_id": evaluation.run_id,
            "scores": evaluation.scores, "created_at": _iso(evaluation.created_at)}


def _question_count(session, project_id: int, gold_set_id: int) -> int:
    return session.execute(
        select(func.count()).select_from(scoped_select(GoldQuestion, project_id,
                                                       GoldQuestion.gold_set_id == gold_set_id).subquery())
    ).scalar_one()


def _positive_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


class Route:
    @web.route("/backend/gold-sets", methods=["GET"])
    def api_gold_sets_list(self):
        actor = current_actor()
        with self.session_factory() as session:
            rows = session.execute(scoped_select(GoldSet, actor.project_id).order_by(GoldSet.id.desc())
                                   .limit(LIST_LIMIT)).scalars().all()
            counts = dict(session.execute(
                scoped_select(GoldQuestion, actor.project_id)
                .with_only_columns(GoldQuestion.gold_set_id, func.count()).group_by(GoldQuestion.gold_set_id)
            ).all())
            items = [{"id": g.id, "name": g.name, "description": g.description,
                      "question_count": counts.get(g.id, 0), "created_at": _iso(g.created_at)} for g in rows]
        return {"items": items}

    @web.route("/backend/gold-sets", methods=["POST"])
    def api_gold_sets_create(self):
        actor = current_actor()
        if flask.request.content_length and flask.request.content_length > MAX_GOLD_BYTES + 64 * 1024:
            return _error(413, "file too large")
        upload = flask.request.files.get("file")
        name = (flask.request.form.get("name") or "").strip()
        if upload is None:
            return _error(400, "multipart field 'file' is required")
        if not name or len(name) > MAX_NAME_LENGTH:
            return _error(400, f"name is required and at most {MAX_NAME_LENGTH} characters")
        if not (upload.filename or "").lower().endswith(".xlsx"):
            return _error(400, "only .xlsx files are accepted")
        data = upload.read(MAX_GOLD_BYTES + 1)
        if len(data) > MAX_GOLD_BYTES:
            return _error(413, "file too large")
        with self.session_factory() as session:
            try:
                gold = load_gold_set(session, actor.project_id, name, data)
            except GoldError as exc:
                session.rollback()
                return _error(400, str(exc))
            session.commit()
            body = {"id": gold.id, "name": gold.name,
                    "question_count": _question_count(session, actor.project_id, gold.id)}
        log.info("project %s: gold set %s loaded by user %s", actor.project_id, body["id"], actor.user_id)
        return body, 201

    @web.route("/backend/gold-sets/<int:gold_set_id>", methods=["GET"])
    def api_gold_set_get(self, gold_set_id):
        actor = current_actor()
        with self.session_factory() as session:
            gold = scoped_get(session, GoldSet, actor.project_id, gold_set_id)
            if gold is None:
                return _error(404, "not found")
            questions = session.execute(
                scoped_select(GoldQuestion, actor.project_id, GoldQuestion.gold_set_id == gold.id)
                .order_by(GoldQuestion.id).limit(DETAIL_QUESTIONS)
            ).scalars().all()
            return {"id": gold.id, "name": gold.name, "description": gold.description,
                    "question_count": _question_count(session, actor.project_id, gold.id),
                    "questions": [{"id": q.id, "client_number": q.client_number, "text": q.text,
                                   "approved_answer": q.approved_answer,
                                   "acceptable_references": q.acceptable_references} for q in questions]}

    @web.route("/backend/evaluations", methods=["POST"])
    def api_evaluations_create(self):
        actor = current_actor()
        payload = _json_body()
        if (not isinstance(payload, dict) or not set(payload) <= {"gold_set_id", "run_id", "judge"}
                or not _positive_int(payload.get("gold_set_id")) or not _positive_int(payload.get("run_id"))
                or not isinstance(payload.get("judge", False), bool)):
            return _error(400, "body must be {gold_set_id, run_id, judge?}")
        judge = judge_model = None
        if payload.get("judge"):
            factory = getattr(self, "llm_client", None)
            judge = factory(actor.project_id) if factory is not None else None
            if judge is None:
                return _error(400, "judge not available")
        with self.session_factory() as session:
            gold = scoped_get(session, GoldSet, actor.project_id, payload["gold_set_id"])
            run = scoped_get(session, Run, actor.project_id, payload["run_id"])
            if gold is None or run is None:
                return _error(404, "not found")
            if judge is not None:
                settings = {s["key"]: s["value"] for s in effective_settings(session, actor.project_id)}
                judge_model = settings.get("model.judge") or getattr(judge, "default_model", "") or None
                if not judge_model:
                    try:
                        judge_model = self.platform_client().default_llm_model(actor.project_id)
                    except Exception:  # pylint: disable=W0703
                        judge_model = None
                if not judge_model:
                    return _error(400, "no judge model configured (setting model.judge)")
            evaluation, _pairs = evaluate_run(session, actor.project_id, gold.id, run, judge=judge,
                                              judge_model=judge_model, max_judge=API_MAX_JUDGE)
            session.commit()
            body = _evaluation_dict(evaluation)
        log.info("project %s: evaluation %s of run %s created by user %s", actor.project_id, body["id"],
                 body["run_id"], actor.user_id)
        return body, 201

    @web.route("/backend/evaluations", methods=["GET"])
    def api_evaluations_list(self):
        actor = current_actor()
        criteria = []
        run_id = flask.request.args.get("run_id")
        if run_id is not None:
            if not run_id.isdigit():
                return _error(400, "run_id must be a number")
            criteria.append(Evaluation.run_id == int(run_id))
        with self.session_factory() as session:
            rows = session.execute(scoped_select(Evaluation, actor.project_id, *criteria)
                                   .order_by(Evaluation.id.desc()).limit(LIST_LIMIT)).scalars().all()
            return {"items": [_evaluation_dict(e) for e in rows]}

    @web.route("/backend/evaluations/<int:evaluation_id>", methods=["GET"])
    def api_evaluation_get(self, evaluation_id):
        actor = current_actor()
        with self.session_factory() as session:
            evaluation = scoped_get(session, Evaluation, actor.project_id, evaluation_id)
            if evaluation is None:
                return _error(404, "not found")
            return _evaluation_dict(evaluation)

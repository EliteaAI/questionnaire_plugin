#!/usr/bin/python3
# coding=utf-8

"""Evaluation API (PLAN.md §6.5): gold sets and evaluations of a run against one.

Gold files do not pass through this API (see routes/sources.py): the browser uploads to the
platform artifacts API under ``gold/<user id>/`` in the run bucket, then names the file here.
The file is deleted after a load, whether it loaded or was refused; a preview keeps it.

GET  /backend/gold-sets                list
POST /backend/gold-sets/uploads        where the browser uploads a gold file (ensures the bucket)
POST /backend/gold-sets/preview        {file, sheets?}: the first rows of each sheet by column letter
POST /backend/gold-sets                {name, file, mapping?, description?}, or multipart: file (.xlsx), name, mapping?
GET  /backend/gold-sets/<id>           detail with the first questions
POST /backend/evaluations              {gold_set_id, run_id, judge?, sample_size?}
GET  /backend/evaluations              ?run_id= and ?gold_set_id= (no per-question items, sample or judge details)
GET  /backend/evaluations/compare      ?a=&b= two evaluations of one gold set side by side
GET  /backend/evaluations/<id>         one, with the full scores

The whole area is admin-only (``core/access.py``); queries still use the actor's project.
"""

import json

import flask
from sqlalchemy import func, select

from pylon.core.tools import log, web

from ..core.db.models import Evaluation, GoldQuestion, GoldSet, Run
from ..core.db.scoped import scoped_get, scoped_select
from ..core.evaluation.compare import CompareError, compare_evaluations
from ..core.evaluation.gold import GoldError, load_gold_set, preview_workbook
from ..core.evaluation.scorer import DEFAULT_SAMPLE_SIZE, MAX_SAMPLE_SIZE, evaluate_run
from ..core.pipeline.runtime import runs_bucket
from ..core.platform.errors import NotFound, PlatformError
from ..core.runs.settings_store import effective_settings
from ..web.auth import current_actor
from .api import _error, _json_body
from .sources import _platform, _platform_error

MAX_GOLD_BYTES = 20 * 1024 * 1024
MAX_NAME_LENGTH = 255
MAX_DESCRIPTION_LENGTH = 2000
MAX_MAPPING_BYTES = 8 * 1024
MAX_PREVIEW_SHEETS = 50
DETAIL_QUESTIONS = 50
API_MAX_JUDGE = 200
LIST_LIMIT = 200


def _iso(value):
    return value.isoformat() if value else None


def _evaluation_dict(evaluation: Evaluation, brief: bool = False) -> dict:
    """One evaluation. ``brief`` leaves out the parts that grow with the questions (``scores.items``,
    ``scores.sample`` and ``scores.correctness.details``): a list of many evaluations stays small, and the
    detail route still returns them."""
    scores = evaluation.scores
    if brief and isinstance(scores, dict):
        scores = {k: v for k, v in scores.items() if k not in ("items", "sample")}
        if isinstance(scores.get("correctness"), dict):
            scores["correctness"] = {k: v for k, v in scores["correctness"].items() if k != "details"}
    return {"id": evaluation.id, "gold_set_id": evaluation.gold_set_id, "run_id": evaluation.run_id,
            "compared_to_evaluation_id": evaluation.compared_to_evaluation_id, "scores": scores,
            "created_at": _iso(evaluation.created_at)}


def _question_count(session, project_id: int, gold_set_id: int) -> int:
    return session.execute(
        select(func.count()).select_from(scoped_select(GoldQuestion, project_id,
                                                       GoldQuestion.gold_set_id == gold_set_id).subquery())
    ).scalar_one()


def _positive_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _id_arg(name: str):
    """The query value as a positive whole number below 2**31, or ``None`` when it is missing or not one.
    The length is checked before ``int()``: Python refuses to convert a string of over 4300 digits."""
    value = flask.request.args.get(name)
    if value is None or not value.isascii() or not value.isdigit() or len(value) > 10:
        return None
    number = int(value)
    return number if 0 < number < 2 ** 31 else None


def _gold_key(actor, name) -> str:
    """The bucket key of a gold file the caller named. The user id is part of the key, so one admin never
    reads a file another admin uploaded; a name with a path part is refused."""
    if (not isinstance(name, str) or not name.strip() or not name.lower().endswith(".xlsx")
            or "/" in name or "\\" in name or ".." in name or len(name) > MAX_NAME_LENGTH):
        flask.abort(_error(400, "file must be a plain .xlsx file name"))
    return f"gold/{actor.user_id}/{name.strip()}"


def _fetch_gold_file(module, actor, name) -> tuple[bytes, str, str]:
    """``(bytes, bucket, key)`` of an uploaded gold file; aborts with a fixed text when it is missing or too big."""
    key = _gold_key(actor, name)
    bucket = runs_bucket(actor.project_id)
    platform = _platform(module)
    try:
        present = {f.get("name"): f for f in platform.list_artifacts(actor.project_id, bucket)}
    except NotFound:
        present = {}
    except PlatformError as exc:
        flask.abort(_platform_error(exc))
    if key not in present:
        flask.abort(_error(400, "the file was not uploaded"))
    size = present[key].get("size")
    if isinstance(size, (int, float)) and size > MAX_GOLD_BYTES:
        flask.abort(_error(413, f"file is larger than {MAX_GOLD_BYTES // (1024 * 1024)} MB"))
    try:
        data = platform.download_artifact(actor.project_id, bucket, key)
    except NotFound:
        flask.abort(_error(400, "the file was not uploaded"))
    except PlatformError as exc:
        flask.abort(_platform_error(exc))
    if len(data) > MAX_GOLD_BYTES:
        flask.abort(_error(413, f"file is larger than {MAX_GOLD_BYTES // (1024 * 1024)} MB"))
    return data, bucket, key


def _delete_gold_file(module, actor, bucket: str, key: str) -> None:
    """Remove the uploaded file once its rows are read. A failed delete never fails the load: the rows are saved."""
    try:
        _platform(module).delete_artifact(actor.project_id, bucket, key)
    except PlatformError as exc:
        log.warning("gold file could not be deleted: %s", exc.kind)


def _mapping_from_text(text):
    if text is None or not text.strip():
        return None
    if len(text.encode("utf-8")) > MAX_MAPPING_BYTES:
        flask.abort(_error(400, f"mapping is larger than {MAX_MAPPING_BYTES // 1024} KB"))
    try:
        mapping = json.loads(text)
    except (ValueError, RecursionError):
        # The parser raises RecursionError, not ValueError, for deeply nested brackets, which fit in the size cap.
        flask.abort(_error(400, "mapping is not valid JSON"))
    return mapping


# The two helpers below take the module as first argument, like _fetch_gold_file: Pylon binds only the routes to the
# module, so a helper that is a method of the route class does not exist on the module at run time.
def _create_gold_set(module, actor, name, data, description, mapping):
    with module.session_factory() as session:
        try:
            gold = load_gold_set(session, actor.project_id, name, data, description, mapping)
        except GoldError as exc:
            session.rollback()
            return _error(400, str(exc))
        session.commit()
        body = {"id": gold.id, "name": gold.name,
                "question_count": _question_count(session, actor.project_id, gold.id)}
    log.info("project %s: gold set %s loaded by user %s", actor.project_id, body["id"], actor.user_id)
    return body, 201


def _gold_set_from_multipart(module, actor):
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
    mapping = _mapping_from_text(flask.request.form.get("mapping"))
    data = upload.read(MAX_GOLD_BYTES + 1)
    if len(data) > MAX_GOLD_BYTES:
        return _error(413, "file too large")
    return _create_gold_set(module, actor, name, data, None, mapping)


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

    @web.route("/backend/gold-sets/uploads", methods=["POST"])
    def api_gold_sets_uploads(self):
        """Where the browser uploads a gold file: the descriptor of the run bucket and the prefix of this user."""
        actor = current_actor()
        bucket = runs_bucket(actor.project_id)
        try:
            _platform(self).ensure_bucket(actor.project_id, bucket)
        except PlatformError as exc:
            return _platform_error(exc)
        return {"bucket": bucket, "path": f"/api/v2/artifacts/artifacts/default/{actor.project_id}/{bucket}",
                "prefix": f"gold/{actor.user_id}/", "field": "file"}

    @web.route("/backend/gold-sets/preview", methods=["POST"])
    def api_gold_sets_preview(self):
        """The first rows of each sheet by column letter, so the form can name the columns. The file stays."""
        actor = current_actor()
        payload = _json_body()
        sheets = payload.get("sheets") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict) or not set(payload) <= {"file", "sheets"}
                or (sheets is not None and (not isinstance(sheets, list) or len(sheets) > MAX_PREVIEW_SHEETS
                                            or any(not isinstance(s, str) for s in sheets)))):
            return _error(400, 'body must be {"file": name, "sheets"?: [names]}')
        data, _bucket, _key = _fetch_gold_file(self, actor, payload.get("file"))
        try:
            return preview_workbook(data, sheets)
        except GoldError as exc:
            return _error(400, str(exc))

    @web.route("/backend/gold-sets", methods=["POST"])
    def api_gold_sets_create(self):
        actor = current_actor()
        if flask.request.mimetype == "multipart/form-data":
            return _gold_set_from_multipart(self, actor)
        payload = _json_body()
        if (not isinstance(payload, dict) or not set(payload) <= {"name", "file", "mapping", "description"}
                or not isinstance(payload.get("name"), str) or "file" not in payload):
            return _error(400, 'body must be {"name": text, "file": name, "mapping"?: object, "description"?: text}')
        name, description = payload["name"].strip(), payload.get("description")
        if not name or len(name) > MAX_NAME_LENGTH:
            return _error(400, f"name is required and at most {MAX_NAME_LENGTH} characters")
        if description is not None and (not isinstance(description, str) or len(description) > MAX_DESCRIPTION_LENGTH):
            return _error(400, f"description is text of at most {MAX_DESCRIPTION_LENGTH} characters")
        data, bucket, key = _fetch_gold_file(self, actor, payload["file"])
        try:
            body = _create_gold_set(self, actor, name, data, description, payload.get("mapping"))
        finally:
            # a refused file is deleted too: the admin uploads the corrected file again
            _delete_gold_file(self, actor, bucket, key)
        return body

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
        sample_size = payload.get("sample_size", DEFAULT_SAMPLE_SIZE) if isinstance(payload, dict) else None
        if (not isinstance(payload, dict) or not set(payload) <= {"gold_set_id", "run_id", "judge", "sample_size"}
                or not _positive_int(payload.get("gold_set_id")) or not _positive_int(payload.get("run_id"))
                or not isinstance(payload.get("judge", False), bool)
                or isinstance(sample_size, bool) or not isinstance(sample_size, int)
                or not 0 <= sample_size <= MAX_SAMPLE_SIZE):
            return _error(400, f"body must be {{gold_set_id, run_id, judge?, sample_size? (0 to {MAX_SAMPLE_SIZE})}}")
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
                                              judge_model=judge_model, max_judge=API_MAX_JUDGE,
                                              sample_size=sample_size)
            session.commit()
            body = _evaluation_dict(evaluation)
        log.info("project %s: evaluation %s of run %s created by user %s", actor.project_id, body["id"],
                 body["run_id"], actor.user_id)
        return body, 201

    @web.route("/backend/evaluations", methods=["GET"])
    def api_evaluations_list(self):
        actor = current_actor()
        criteria = []
        for arg, column in (("run_id", Evaluation.run_id), ("gold_set_id", Evaluation.gold_set_id)):
            if flask.request.args.get(arg) is not None:
                number = _id_arg(arg)
                if number is None:
                    return _error(400, f"{arg} must be a number")
                criteria.append(column == number)
        with self.session_factory() as session:
            rows = session.execute(scoped_select(Evaluation, actor.project_id, *criteria)
                                   .order_by(Evaluation.id.desc()).limit(LIST_LIMIT)).scalars().all()
            return {"items": [_evaluation_dict(e, brief=True) for e in rows]}

    @web.route("/backend/evaluations/compare", methods=["GET"])
    def api_evaluations_compare(self):
        """Two evaluations of one gold set: a metric table with the change, and the questions that got better or worse."""
        actor = current_actor()
        a_id, b_id = _id_arg("a"), _id_arg("b")
        if a_id is None or b_id is None:
            return _error(400, "a and b must be evaluation ids")
        with self.session_factory() as session:
            a = scoped_get(session, Evaluation, actor.project_id, a_id)
            b = scoped_get(session, Evaluation, actor.project_id, b_id)
            if a is None or b is None:
                return _error(404, "not found")
            try:
                table = compare_evaluations({"gold_set_id": a.gold_set_id, "scores": a.scores},
                                            {"gold_set_id": b.gold_set_id, "scores": b.scores})
            except CompareError as exc:
                return _error(400, str(exc))
            return {"a": _evaluation_dict(a, brief=True), "b": _evaluation_dict(b, brief=True), **table}

    @web.route("/backend/evaluations/<int:evaluation_id>", methods=["GET"])
    def api_evaluation_get(self, evaluation_id):
        actor = current_actor()
        with self.session_factory() as session:
            evaluation = scoped_get(session, Evaluation, actor.project_id, evaluation_id)
            if evaluation is None:
                return _error(404, "not found")
            return _evaluation_dict(evaluation)

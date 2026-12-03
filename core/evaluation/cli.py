"""Command line for the evaluation harness (PLAN.md §6.5).

    python -m plugins.questionnaire_plugin.core.evaluation.cli --database-url URL --project-id N \\
        load-gold --name NAME --file gold.xlsx [--mapping mapping.json]
    ... evaluate --gold-set-id G --run-id R [--sample-size N --judge-model M --platform-url U
        --session-cookie-file F]
    ... compare --a old.xlsx --b new.xlsx

``--mapping`` is a JSON file that names the columns of the gold workbook (see ``gold.py``); the report of
``evaluate`` ends with the comparison against the earlier evaluation of the same gold set.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..db.base import make_engine, make_session_factory
from ..db.models import Evaluation, GoldSet, Run
from ..db.scoped import scoped_get
from .gold import GoldError, compare_gold_files, load_gold_set, parse_gold_workbook
from .scorer import (
    DEFAULT_SAMPLE_SIZE,
    MAX_SAMPLE_SIZE,
    evaluate_run,
    render_report,
    run_configuration,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="evaluation")
    parser.add_argument("--database-url")
    parser.add_argument("--project-id", type=int)
    commands = parser.add_subparsers(dest="command", required=True)
    load = commands.add_parser("load-gold")
    load.add_argument("--name", required=True)
    load.add_argument("--file", required=True)
    load.add_argument("--description")
    load.add_argument("--mapping", help="JSON file that names the columns of the workbook")
    evaluate = commands.add_parser("evaluate")
    evaluate.add_argument("--gold-set-id", type=int, required=True)
    evaluate.add_argument("--run-id", type=int, required=True)
    evaluate.add_argument("--judge-model")
    evaluate.add_argument("--platform-url")
    evaluate.add_argument("--session-cookie-file")
    evaluate.add_argument("--max-judge", type=int)
    evaluate.add_argument("--sample-size", type=int, default=DEFAULT_SAMPLE_SIZE,
                          help=f"judged answers listed for a person to check (0 to {MAX_SAMPLE_SIZE})")
    compare = commands.add_parser("compare")
    compare.add_argument("--a", required=True)
    compare.add_argument("--b", required=True)
    return parser


def _judge(args):
    if not (args.platform_url and args.session_cookie_file):
        raise SystemExit("--judge-model needs --platform-url and --session-cookie-file")
    from ..platform.client import PlatformAuth
    from ..platform.llm import LlmClient
    cookie = Path(args.session_cookie_file).read_text(encoding="utf-8").strip()  # never echoed
    auth = PlatformAuth(session_cookie=cookie, session_cookie_name="centry_auth_session")
    return LlmClient(args.platform_url, auth, args.project_id)


def _read_mapping(path: str | None):
    """The mapping file as JSON, or ``None`` for the layout of the first reviewed file."""
    if not path:
        return None
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError as exc:
        raise GoldError("the mapping file is not valid JSON") from exc


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "evaluate" and not 0 <= args.sample_size <= MAX_SAMPLE_SIZE:
        raise SystemExit(f"--sample-size is a number from 0 to {MAX_SAMPLE_SIZE}")
    if args.command == "compare":
        a = parse_gold_workbook(Path(args.a).read_bytes())
        b = parse_gold_workbook(Path(args.b).read_bytes())
        print(json.dumps(compare_gold_files(a, b), indent=2))
        return 0
    if not args.database_url or not args.project_id:
        raise SystemExit("--database-url and --project-id are required")
    engine = make_engine(args.database_url)
    try:
        with make_session_factory(engine)() as session:
            if args.command == "load-gold":
                try:
                    gold = load_gold_set(session, args.project_id, args.name, Path(args.file).read_bytes(),
                                         args.description, _read_mapping(args.mapping))
                except GoldError as exc:
                    raise SystemExit(f"gold set refused: {exc}")
                session.commit()
                print(f"gold set {gold.id} loaded")
                return 0
            gold = scoped_get(session, GoldSet, args.project_id, args.gold_set_id)
            run = scoped_get(session, Run, args.project_id, args.run_id)
            if gold is None or run is None:
                raise SystemExit("gold set or run not found in this project")
            judge = _judge(args) if args.judge_model else None
            try:
                evaluation, pairs = evaluate_run(session, args.project_id, gold.id, run, judge=judge,
                                                 judge_model=args.judge_model, max_judge=args.max_judge,
                                                 sample_size=args.sample_size)
            finally:
                if judge is not None:
                    judge.close()
            session.commit()
            earlier = (scoped_get(session, Evaluation, args.project_id, evaluation.compared_to_evaluation_id)
                       if evaluation.compared_to_evaluation_id else None)
            print(render_report(evaluation.scores, run=run, gold_set=gold, config=run_configuration(run, pairs),
                                previous=earlier.scores if earlier else None))
            print(f"\nEvaluation row: {evaluation.id}", file=sys.stderr)
            return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())

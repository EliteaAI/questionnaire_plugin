"""Run Alembic programmatically (the API container runs ``upgrade head`` on start;
the worker waits until the schema is at head). No alembic.ini: the URL comes from
settings and is never written to disk."""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from .base import normalize_database_url

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def alembic_config(database_url: str) -> Config:
    database_url = normalize_database_url(database_url)
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    cfg.set_main_option("version_table", "alembic_version")
    return cfg


MIGRATION_LOCK_KEY = 7351_0002


def upgrade_head(database_url: str) -> None:
    """``alembic upgrade head``, serialised across API replicas: on PostgreSQL a
    session-level advisory lock is held for the whole upgrade, so two containers
    starting together never run the same migration at once."""
    database_url = normalize_database_url(database_url)
    if not database_url.startswith("postgresql"):
        command.upgrade(alembic_config(database_url), "head")
        return
    from sqlalchemy import text
    engine = create_engine(database_url, poolclass=__import__("sqlalchemy.pool", fromlist=["NullPool"]).NullPool)
    try:
        with engine.connect() as lock_connection:
            lock_connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
            try:
                command.upgrade(alembic_config(database_url), "head")
            finally:
                lock_connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_KEY})
    finally:
        engine.dispose()


def downgrade_base(database_url: str) -> None:
    command.downgrade(alembic_config(database_url), "base")


def head_revision() -> str | None:
    return ScriptDirectory.from_config(alembic_config("sqlite://")).get_current_head()


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def is_at_head(engine: Engine) -> bool:
    return current_revision(engine) == head_revision()


def wait_for_head(engine: Engine, timeout_seconds: float = 300.0, poll_seconds: float = 2.0,
                  sleep=time.sleep, clock=time.monotonic) -> None:
    """Block until the API container has applied the latest migration."""
    deadline = clock() + timeout_seconds
    while True:
        try:
            if is_at_head(engine):
                return
            log.info("database schema not at head yet (%s != %s); waiting", current_revision(engine), head_revision())
        except Exception as exc:  # pylint: disable=W0703
            log.warning("database not reachable yet: %s", exc.__class__.__name__)
        if clock() >= deadline:
            raise TimeoutError("database schema did not reach head in time")
        sleep(poll_seconds)


def main(argv: list[str] | None = None) -> int:
    """CLI: ``python -m plugins.questionnaire_plugin.core.db.migrate [upgrade|current|revision -m msg]``."""
    import os
    argv = sys.argv[1:] if argv is None else argv
    url = os.environ.get("QUESTIONNAIRE_DATABASE_URL", "")
    if not url:
        print("QUESTIONNAIRE_DATABASE_URL is not set", file=sys.stderr)
        return 2
    url = normalize_database_url(url)
    cmd = argv[0] if argv else "upgrade"
    cfg = alembic_config(url)
    if cmd == "upgrade":
        command.upgrade(cfg, "head")
    elif cmd == "downgrade":
        command.downgrade(cfg, argv[1] if len(argv) > 1 else "-1")
    elif cmd == "current":
        print(current_revision(create_engine(url)))
    elif cmd == "revision":
        message = argv[argv.index("-m") + 1] if "-m" in argv else "change"
        command.revision(cfg, message=message, autogenerate=True)
    else:
        print(f"unknown command {cmd}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

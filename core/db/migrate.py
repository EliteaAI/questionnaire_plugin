"""Run Alembic programmatically (the API container runs ``upgrade head`` on start;
the worker waits until the schema is at head). No alembic.ini: the URL comes from
settings and is never written to disk."""

from __future__ import annotations

import logging
import re
import sys
import time
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.pool import NullPool

from .base import normalize_database_url

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
MAINTENANCE_DATABASE = "postgres"
_SYSTEM_DATABASES = frozenset({"postgres", "template0", "template1"})
_SAFE_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,62}$")
_URL_CREDS_RE = re.compile(r"://[^@\s]+@")


def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", exc)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def _safe_db_error_summary(exc: BaseException, max_len: int = 200) -> str:
    """Return a single-line, credential-free summary of a DB connection/migration error."""
    orig = getattr(exc, "orig", exc)
    text_msg = str(orig).strip()
    first_line = next((line.strip() for line in text_msg.splitlines() if line.strip()), "")
    if not first_line:
        return exc.__class__.__name__
    redacted = _URL_CREDS_RE.sub("://***@", first_line)
    collapsed = " ".join(redacted.split())
    if len(collapsed) > max_len:
        return collapsed[: max_len - 3] + "..."
    return collapsed


def _is_missing_database_error(exc: BaseException, db_name: str) -> bool:
    if _sqlstate(exc) == "3D000":
        return True
    if not db_name:
        return False
    orig_msg = str(getattr(exc, "orig", exc))
    return f'database "{db_name}" does not exist' in orig_msg


def ensure_database_exists(database_url: str, *, maintenance_db: str = MAINTENANCE_DATABASE) -> bool:
    """Create the target PostgreSQL database if it does not exist yet.

    Returns ``True`` when the database was created, ``False`` if it already existed
    (or if ``database_url`` is non-PostgreSQL). Raises ``ValueError`` for unsafe or
    system database names, and re-raises database permission/connection failures.
    """
    database_url = normalize_database_url(database_url)
    if not database_url.startswith("postgresql"):
        return False
    parsed = make_url(database_url)
    db_name = parsed.database or ""
    if not db_name or db_name in _SYSTEM_DATABASES or not _SAFE_DB_NAME_RE.match(db_name):
        raise ValueError(f"Refusing to auto-create unsafe or reserved database name: {db_name!r}")

    admin_url = parsed.set(database=maintenance_db)
    admin_engine = create_engine(admin_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        try:
            with admin_engine.connect() as conn:
                exists = conn.execute(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": db_name},
                ).scalar()
                if exists:
                    return False
                quoted = admin_engine.dialect.identifier_preparer.quote(db_name)
                try:
                    conn.execute(text(f"CREATE DATABASE {quoted}"))
                except Exception as create_exc:
                    if _sqlstate(create_exc) in ("42P04", "23505"):
                        log.info("PostgreSQL database %r was created concurrently", db_name)
                        return False
                    raise
                log.info("Created PostgreSQL database %r", db_name)
                return True
        except Exception as exc:
            log.error(
                "Database %r does not exist and automatic creation failed (%s: %s); "
                "create the database manually or grant CREATEDB",
                db_name,
                exc.__class__.__name__,
                _safe_db_error_summary(exc),
            )
            raise
    finally:
        admin_engine.dispose()


def alembic_config(database_url: str) -> Config:
    database_url = normalize_database_url(database_url)
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    cfg.set_main_option("version_table", "alembic_version")
    return cfg


MIGRATION_LOCK_KEY = 7351_0002


def upgrade_head(database_url: str) -> None:
    """``alembic upgrade head``, serialised across API replicas: on PostgreSQL, creates
    the target database if missing and holds a session-level advisory lock for the
    whole upgrade so two containers starting together never run the same migration at once."""
    database_url = normalize_database_url(database_url)
    if not database_url.startswith("postgresql"):
        command.upgrade(alembic_config(database_url), "head")
        return
    target_db = make_url(database_url).database or ""
    engine = create_engine(database_url, poolclass=NullPool)
    try:
        try:
            lock_connection = engine.connect()
        except Exception as exc:
            if not _is_missing_database_error(exc, target_db):
                raise
            engine.dispose()
            log.info("Database %r does not exist yet; attempting to create it", target_db)
            ensure_database_exists(database_url)
            engine = create_engine(database_url, poolclass=NullPool)
            lock_connection = engine.connect()
        with lock_connection:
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
            log.warning("database not reachable yet (%s): %s", exc.__class__.__name__, _safe_db_error_summary(exc))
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
        upgrade_head(url)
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

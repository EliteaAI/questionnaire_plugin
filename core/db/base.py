"""SQLAlchemy base, engine and session factory.

Everything in the application database is scoped to a project: ``ProjectScoped``
adds the indexed ``project_id`` column that ``scoped.py`` applies to every query.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import BigInteger, DateTime, Integer, JSON, MetaData, create_engine, event, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

# Deterministic constraint names keep Alembic diffs readable.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

# JSONB on PostgreSQL (production, integration tests); the JSON variant exists only for the SQLite unit-test fixtures.
JSONType = JSON().with_variant(JSONB(), "postgresql")
# BigInteger primary keys on PostgreSQL; the Integer variant exists only for the SQLite unit-test fixtures.
PkType = BigInteger().with_variant(Integer(), "sqlite")


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def as_utc(value: dt.datetime | None) -> dt.datetime | None:
    """SQLite (unit-test fixtures only) hands back naive datetimes; treat them as UTC. A no-op on PostgreSQL."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=dt.timezone.utc)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {dict[str, Any]: JSONType, list[Any]: JSONType}


class ProjectScoped:
    """Mixin: every row belongs to exactly one platform project (PLAN.md §3)."""

    project_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)


class Timestamped:
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now()
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow, server_default=func.now()
    )


def normalize_database_url(database_url: str) -> str:
    """Route bare PostgreSQL URLs to the installed ``psycopg`` (v3) driver.

    SQLAlchemy defaults bare ``postgresql://`` URLs to ``psycopg2`` (not installed
    in the worker image) and rejects legacy ``postgres://`` schemes. Explicit driver
    schemes (e.g. ``postgresql+psycopg://``) and non-PostgreSQL URLs are unchanged.
    """
    if "://" not in database_url:
        return database_url
    scheme, rest = database_url.split("://", 1)
    if scheme.lower() in ("postgresql", "postgres"):
        return f"postgresql+psycopg://{rest}"
    return database_url


def make_engine(database_url: str, **kwargs: Any) -> Engine:
    """Engine with sane pool defaults. Production and integration tests use PostgreSQL; the SQLite
    branch serves the unit-test fixtures only (``tests/conftest.py``) and switches foreign keys on."""
    database_url = normalize_database_url(database_url)
    options: dict[str, Any] = {"pool_pre_ping": True}
    if database_url.startswith("sqlite"):
        options["connect_args"] = {"check_same_thread": False}
    else:
        options.setdefault("pool_size", 5)
        options.setdefault("max_overflow", 5)
        options.setdefault("pool_recycle", 1800)
    options.update(kwargs)
    engine = create_engine(database_url, **options)
    if database_url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _fk_on(dbapi_connection, _record):  # pragma: no cover - sqlite only
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
    return engine


def make_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine, expire_on_commit=False)

import pytest

from plugins.questionnaire_plugin.core.db import make_engine, normalize_database_url
from plugins.questionnaire_plugin.core.db.migrate import alembic_config


@pytest.mark.parametrize("raw,expected", [
    ("postgresql://u:p@h:5432/db", "postgresql+psycopg://u:p@h:5432/db"),
    ("postgres://u:p@h:5432/db?sslmode=require", "postgresql+psycopg://u:p@h:5432/db?sslmode=require"),
    ("POSTGRESQL://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("postgresql+psycopg://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("postgresql+asyncpg://u:p@h/db", "postgresql+asyncpg://u:p@h/db"),
    ("sqlite:///:memory:", "sqlite:///:memory:"),
])
def test_normalize_database_url(raw, expected):
    assert normalize_database_url(raw) == expected


@pytest.mark.parametrize("url", [
    "postgresql://u:p@localhost:5432/db",
    "postgres://u:p@localhost:5432/db",
    "postgresql+psycopg://u:p@localhost:5432/db",
])
def test_make_engine_uses_psycopg_v3_for_bare_postgres_urls(url):
    engine = make_engine(url)
    try:
        assert engine.dialect.driver == "psycopg"
    finally:
        engine.dispose()


def test_alembic_config_normalizes_url_and_escapes_percent():
    cfg = alembic_config("postgresql://u:p%40ss@h:5432/db")
    assert cfg.get_main_option("sqlalchemy.url") == "postgresql+psycopg://u:p%40ss@h:5432/db"

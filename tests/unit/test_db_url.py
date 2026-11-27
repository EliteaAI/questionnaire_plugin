import pytest
from sqlalchemy.exc import OperationalError

from plugins.questionnaire_plugin.core.db import make_engine, normalize_database_url
from plugins.questionnaire_plugin.core.db import migrate as migrate_mod
from plugins.questionnaire_plugin.core.db.migrate import (
    _is_missing_database_error,
    _safe_db_error_summary,
    alembic_config,
    ensure_database_exists,
    upgrade_head,
)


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


def test_is_missing_database_error():
    class _FakeOrig(Exception):
        def __init__(self, msg, sqlstate=None):
            super().__init__(msg)
            self.sqlstate = sqlstate

    # libpq connection-time FATAL has sqlstate=None
    missing = OperationalError("connect", {}, _FakeOrig('FATAL:  database "questionnaire" does not exist'))
    assert _is_missing_database_error(missing, "questionnaire") is True
    assert _is_missing_database_error(missing, "other_db") is False

    # explicit SQLSTATE 3D000
    coded = OperationalError("connect", {}, _FakeOrig("missing", sqlstate="3D000"))
    assert _is_missing_database_error(coded, "other_db") is True

    # unrelated auth/network errors must not match
    auth_err = OperationalError("connect", {}, _FakeOrig("FATAL:  password authentication failed"))
    assert _is_missing_database_error(auth_err, "questionnaire") is False


def test_safe_db_error_summary_redacts_credentials_and_truncates():
    err = RuntimeError("failed connecting to postgresql://centry:supersecret@postgres:5432/questionnaire\nsecond line")
    summary = _safe_db_error_summary(err)
    assert "supersecret" not in summary
    assert "://***@postgres:5432/questionnaire" in summary
    assert "\n" not in summary
    long_summary = _safe_db_error_summary(RuntimeError("x" * 250), max_len=40)
    assert len(long_summary) == 40 and long_summary.endswith("...")


@pytest.mark.parametrize("bad_db", [
    "",
    "postgres",
    "template0",
    "template1",
    'bad"name',
    "a; DROP TABLE x",
    "a" * 64,
])
def test_ensure_database_exists_refuses_unsafe_or_reserved_names(bad_db):
    with pytest.raises(ValueError):
        ensure_database_exists(f"postgresql://u:p@localhost:5432/{bad_db}")


class _FakeConn:
    def __init__(self, exists_row, create_exc=None):
        self.exists_row = exists_row
        self.create_exc = create_exc
        self.sql_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.sql_calls.append((sql, params))
        if "SELECT 1 FROM pg_database" in sql:
            return type("_Res", (), {"scalar": lambda _self: self.exists_row})()
        if "CREATE DATABASE" in sql and self.create_exc is not None:
            raise self.create_exc
        return None


class _FakeAdminEngine:
    def __init__(self, conn):
        self._conn = conn
        self.disposed = False
        self.dialect = type("_Dialect", (), {
            "identifier_preparer": type("_Prep", (), {"quote": staticmethod(lambda ident: f'"{ident}"')})()
        })()

    def connect(self):
        return self._conn

    def dispose(self):
        self.disposed = True


def test_ensure_database_exists_creates_when_absent_and_skips_when_present(monkeypatch):
    absent_conn = _FakeConn(exists_row=None)
    absent_engine = _FakeAdminEngine(absent_conn)
    captured = {}

    def fake_create_engine(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return absent_engine

    monkeypatch.setattr(migrate_mod, "create_engine", fake_create_engine)
    assert ensure_database_exists("postgresql://u:p@h:5432/questionnaire") is True
    assert captured["url"].database == "postgres"
    assert absent_engine.disposed is True
    assert any('CREATE DATABASE "questionnaire"' in sql for sql, _ in absent_conn.sql_calls)

    present_conn = _FakeConn(exists_row=1)
    present_engine = _FakeAdminEngine(present_conn)
    monkeypatch.setattr(migrate_mod, "create_engine", lambda *a, **kw: present_engine)
    assert ensure_database_exists("postgresql://u:p@h:5432/questionnaire") is False
    assert not any("CREATE DATABASE" in sql for sql, _ in present_conn.sql_calls)


def test_ensure_database_exists_handles_concurrent_create_and_reraises_perm_error(monkeypatch):
    class _DupOrig(Exception):
        sqlstate = "42P04"

    dup_conn = _FakeConn(exists_row=None, create_exc=OperationalError("create", {}, _DupOrig("exists")))
    monkeypatch.setattr(migrate_mod, "create_engine", lambda *a, **kw: _FakeAdminEngine(dup_conn))
    assert ensure_database_exists("postgresql://u:p@h:5432/questionnaire") is False

    class _PermOrig(Exception):
        sqlstate = "42501"

    perm_conn = _FakeConn(exists_row=None, create_exc=OperationalError("create", {}, _PermOrig("permission denied")))
    monkeypatch.setattr(migrate_mod, "create_engine", lambda *a, **kw: _FakeAdminEngine(perm_conn))
    with pytest.raises(OperationalError):
        ensure_database_exists("postgresql://u:p@h:5432/questionnaire")


def test_upgrade_head_creates_missing_db_and_retries(monkeypatch):
    class _MissingOrig(Exception):
        sqlstate = None

    attempts = {"count": 0}
    ensured = []
    upgraded = []

    class _FakeTargetConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *_args, **_kwargs):
            return None

    class _FakeTargetEngine:
        def connect(self):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise OperationalError("connect", {}, _MissingOrig('FATAL:  database "questionnaire" does not exist'))
            return _FakeTargetConn()

        def dispose(self):
            return None

    monkeypatch.setattr(migrate_mod, "create_engine", lambda *a, **kw: _FakeTargetEngine())
    monkeypatch.setattr(migrate_mod, "ensure_database_exists", lambda url: ensured.append(url) or True)
    monkeypatch.setattr(migrate_mod.command, "upgrade", lambda cfg, rev: upgraded.append((cfg.get_main_option("sqlalchemy.url"), rev)))

    upgrade_head("postgresql://u:p@h:5432/questionnaire")
    assert len(ensured) == 1
    assert attempts["count"] == 2
    assert upgraded == [("postgresql+psycopg://u:p@h:5432/questionnaire", "head")]


def test_upgrade_head_does_not_create_db_on_auth_error(monkeypatch):
    class _AuthOrig(Exception):
        sqlstate = "28P01"

    ensured = []

    class _AuthFailEngine:
        def connect(self):
            raise OperationalError("connect", {}, _AuthOrig("password authentication failed"))

        def dispose(self):
            return None

    monkeypatch.setattr(migrate_mod, "create_engine", lambda *a, **kw: _AuthFailEngine())
    monkeypatch.setattr(migrate_mod, "ensure_database_exists", lambda url: ensured.append(url) or True)

    with pytest.raises(OperationalError):
        upgrade_head("postgresql://u:p@h:5432/questionnaire")
    assert ensured == []

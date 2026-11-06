import pytest

from plugins.questionnaire_plugin.core.settings import Settings, SettingsError


def test_env_defaults_and_redaction():
    s = Settings.from_env({"QUESTIONNAIRE_DATABASE_URL": "postgresql+psycopg://u:hunter2@h/db",
                           "UI_HOST_SHARED_SECRET": "x" * 20})
    assert s.worker_max_runs == 2 and s.installation_max_runs == 4
    assert s.lease_seconds == 60 and s.heartbeat_seconds == 20
    red = s.redacted()
    assert "hunter2" not in red["database_url"] and red["ui_host_shared_secret"] == "<set>"
    assert "hunter2" not in repr(s)


def test_missing_database_fails_closed():
    with pytest.raises(SettingsError):
        Settings.from_env({})


@pytest.mark.parametrize("env", [
    {"QUESTIONNAIRE_WORKER_MAX_RUNS": "0"},
    {"QUESTIONNAIRE_WORKER_MAX_RUNS": "999"},
    {"QUESTIONNAIRE_HEARTBEAT_SECONDS": "60"},
    {"QUESTIONNAIRE_LEASE_SECONDS": "0"},
    {"QUESTIONNAIRE_INSTALLATION_MAX_RUNS": "abc"},
])
def test_ceilings_are_bounded(env):
    with pytest.raises(SettingsError):
        Settings.from_env({"QUESTIONNAIRE_DATABASE_URL": "sqlite://", **env})


def test_api_secret_required_and_minimum_length():
    s = Settings.from_config({"database_url": "sqlite://", "ui_host_shared_secret": "short"})
    with pytest.raises(SettingsError):
        s.require_api_secret()
    Settings.from_config({"database_url": "sqlite://", "ui_host_shared_secret": "a" * 16}).require_api_secret()

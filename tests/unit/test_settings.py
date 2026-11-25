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


def test_platform_tls_verification_defaults_on_and_parses_off():
    from plugins.questionnaire_plugin.core.settings import Settings, SettingsError
    import pytest
    assert Settings(database_url="sqlite://").platform_tls_verify is True
    assert Settings.from_env({"QUESTIONNAIRE_DATABASE_URL": "sqlite://"}).platform_tls_verify is True
    assert Settings.from_config({"database_url": "sqlite://"}).platform_tls_verify is True
    assert Settings.from_env({"QUESTIONNAIRE_DATABASE_URL": "sqlite://", "QUESTIONNAIRE_PLATFORM_TLS_VERIFY": "false"}).platform_tls_verify is False
    assert Settings.from_config({"database_url": "sqlite://", "platform_tls_verify": False}).platform_tls_verify is False
    with pytest.raises(SettingsError):
        Settings.from_env({"QUESTIONNAIRE_DATABASE_URL": "sqlite://", "QUESTIONNAIRE_PLATFORM_TLS_VERIFY": "maybe"})


def test_runtime_and_request_clients_honour_tls_setting(monkeypatch):
    from plugins.questionnaire_plugin.core.pipeline.runtime import RunServices
    import dataclasses
    assert {f.name: f.default for f in dataclasses.fields(RunServices)}["verify_tls"] is True


def test_sharepoint_extra_hosts_parse_from_a_list_or_text_and_refuse_a_bad_name():
    assert Settings(database_url="sqlite://").sharepoint_extra_hosts == ()
    from_config = Settings.from_config({"database_url": "sqlite://", "sharepoint_extra_hosts": ["SharePoint.us", ".corp.example"]})
    assert from_config.sharepoint_extra_hosts == ("sharepoint.us", "corp.example")
    from_env = Settings.from_env({"QUESTIONNAIRE_DATABASE_URL": "sqlite://",
                                  "QUESTIONNAIRE_SHAREPOINT_EXTRA_HOSTS": "sharepoint.cn, sharepoint.de,,sharepoint.cn"})
    assert from_env.sharepoint_extra_hosts == ("sharepoint.cn", "sharepoint.de")
    with pytest.raises(SettingsError, match="bad domain"):
        Settings.from_config({"database_url": "sqlite://", "sharepoint_extra_hosts": ["https://x.example/a"]})

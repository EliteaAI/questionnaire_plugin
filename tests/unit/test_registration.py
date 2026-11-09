"""The registration call carries the proxy secret: TLS verification is on unless explicitly turned off."""

from types import SimpleNamespace

from plugins.questionnaire_plugin.events.init import registration_tls_verify


def test_registration_verifies_tls_by_default():
    on, off = SimpleNamespace(platform_tls_verify=True), SimpleNamespace(platform_tls_verify=False)
    assert registration_tls_verify({}, on) is True
    assert registration_tls_verify({"ai_run_platform_verify": ""}, on) is True
    assert registration_tls_verify({}, off) is False
    assert registration_tls_verify({"ai_run_platform_verify": False}, on) is False
    assert registration_tls_verify({"ai_run_platform_verify": "false"}, on) is False
    assert registration_tls_verify({"ai_run_platform_verify": "true"}, off) is True

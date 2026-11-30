"""Registration TLS policy and one-shot registration CLI behavior."""

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from plugins.questionnaire_plugin import register
from plugins.questionnaire_plugin.core.descriptor import REDACTED, build_descriptor, redact_descriptor
from plugins.questionnaire_plugin.events.init import registration_tls_verify
from plugins.questionnaire_plugin.methods import descriptor as methods_descriptor

SECRET = "proxy-secret-0123456789abcdef"
ADMIN_PAT = "platform-admin-pat-xyz"


def test_registration_verifies_tls_by_default():
    on, off = SimpleNamespace(platform_tls_verify=True), SimpleNamespace(platform_tls_verify=False)
    assert registration_tls_verify({}, on) is True
    assert registration_tls_verify({"ai_run_platform_verify": ""}, on) is True
    assert registration_tls_verify({}, off) is False
    assert registration_tls_verify({"ai_run_platform_verify": False}, on) is False
    assert registration_tls_verify({"ai_run_platform_verify": "false"}, on) is False
    assert registration_tls_verify({"ai_run_platform_verify": "true"}, off) is True


def test_methods_descriptor_reexports_core_builders():
    assert methods_descriptor.build_descriptor is build_descriptor
    assert methods_descriptor.redact_descriptor is redact_descriptor
    built = build_descriptor("http://pylon_questionnaire:8080", SECRET)
    assert built["configuration"]["provided_ui"][0]["headers"]["X-Questionnaire-Proxy-Secret"] == SECRET
    assert redact_descriptor(built)["configuration"]["provided_ui"][0]["headers"]["X-Questionnaire-Proxy-Secret"] == REDACTED


def _start_server(responder):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append({
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "content_type": self.headers.get("Content-Type"),
                "body": json.loads(body.decode("utf-8")) if body else None,
            })
            status, headers, payload = responder(self.path)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, received


def _base_env(platform_url: str = "") -> dict[str, str]:
    env = {
        "UI_HOST_SHARED_SECRET": SECRET,
        "SERVICE_LOCATION_URL": "http://pylon_questionnaire:8080",
    }
    if platform_url:
        env["PLATFORM_API_URL"] = platform_url
    return env


def test_cli_registers_descriptor_via_stdin_without_leaking_secrets():
    server, received = _start_server(lambda _path: (200, {"Content-Type": "application/json"}, b'{"ok": true}'))
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        out, err = io.StringIO(), io.StringIO()
        code = register.main(
            ["--project-id", "7"],
            env=_base_env(base_url),
            stdin=io.StringIO(f"  {ADMIN_PAT}\n"),
            stdout=out,
            stderr=err,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert code == 0
    assert err.getvalue() == ""
    assert "Registration successful (HTTP 200)" in out.getvalue()
    assert SECRET not in out.getvalue() and ADMIN_PAT not in out.getvalue()
    assert len(received) == 1
    req = received[0]
    assert req["path"] == "/api/v2/elitea_core/register_descriptor/7"
    assert req["auth"] == f"Bearer {ADMIN_PAT}"
    assert req["content_type"] == "application/json"
    assert req["body"]["service_location_url"] == "http://pylon_questionnaire:8080"
    assert req["body"]["configuration"]["provided_ui"][0]["headers"]["X-Questionnaire-Proxy-Secret"] == SECRET
    assert req["body"]["configuration"]["provided_ui"][1]["headers"]["X-Questionnaire-Proxy-Secret"] == SECRET


def test_cli_registers_via_token_env_and_url_override():
    server, received = _start_server(lambda _path: (200, {"Content-Type": "application/json"}, b'{"ok": true}'))
    try:
        custom_url = f"http://127.0.0.1:{server.server_port}/custom/register/9"
        env = _base_env()
        env["ADMIN_PAT"] = ADMIN_PAT
        out, err = io.StringIO(), io.StringIO()
        code = register.main(
            ["--url", custom_url, "--token-env", "ADMIN_PAT"],
            env=env,
            stdin=io.StringIO(""),
            stdout=out,
            stderr=err,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert code == 0
    assert received[0]["path"] == "/custom/register/9"
    assert received[0]["auth"] == f"Bearer {ADMIN_PAT}"


def test_cli_blocks_redirect_without_following():
    target_server, target_received = _start_server(lambda _path: (200, {}, b'{"ok": true}'))
    redirect_url = f"http://127.0.0.1:{target_server.server_port}/login"
    server, received = _start_server(lambda _path: (302, {"Location": redirect_url}, b""))
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        out, err = io.StringIO(), io.StringIO()
        code = register.main(
            ["--project-id", "1"],
            env=_base_env(base_url),
            stdin=io.StringIO(ADMIN_PAT),
            stdout=out,
            stderr=err,
        )
    finally:
        server.shutdown()
        server.server_close()
        target_server.shutdown()
        target_server.server_close()

    assert code == 1
    assert len(received) == 1
    assert len(target_received) == 0
    assert "HTTP 302" in err.getvalue() and "redirect" in err.getvalue()
    assert SECRET not in err.getvalue() and ADMIN_PAT not in err.getvalue()


@pytest.mark.parametrize(
    ("status", "body", "expected_fragment"),
    [
        (200, b'{"ok": false, "errors": [{"loc": ["name"]}]}', "ok=false"),
        (403, b'{"error": "forbidden secret echo ' + ADMIN_PAT.encode() + b'"}', "HTTP 403"),
        (500, b"internal error", "HTTP 500"),
    ],
)
def test_cli_reports_platform_rejections_without_echoing_secrets(status, body, expected_fragment):
    server, _ = _start_server(lambda _path: (status, {"Content-Type": "application/json"}, body))
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        out, err = io.StringIO(), io.StringIO()
        code = register.main(
            [],
            env=_base_env(base_url),
            stdin=io.StringIO(ADMIN_PAT),
            stdout=out,
            stderr=err,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert code == 1
    assert expected_fragment in err.getvalue()
    assert SECRET not in err.getvalue() and ADMIN_PAT not in err.getvalue()


def test_cli_fails_closed_when_token_or_secret_missing():
    out, err = io.StringIO(), io.StringIO()
    assert register.main([], env=_base_env("http://127.0.0.1:8080"), stdin=io.StringIO("   "), stdout=out, stderr=err) == 2
    assert "empty" in err.getvalue()

    bad_env = _base_env("http://127.0.0.1:8080")
    bad_env["UI_HOST_SHARED_SECRET"] = "too-short"
    out2, err2 = io.StringIO(), io.StringIO()
    assert register.main([], env=bad_env, stdin=io.StringIO(ADMIN_PAT), stdout=out2, stderr=err2) == 2
    assert "16 characters" in err2.getvalue()


def test_cli_dry_run_prints_redacted_descriptor_only():
    out, err = io.StringIO(), io.StringIO()
    code = register.main(
        ["--project-id", "3", "--dry-run"],
        env=_base_env("http://pylon_main:8080"),
        stdin=io.StringIO(""),
        stdout=out,
        stderr=err,
    )
    assert code == 0
    assert err.getvalue() == ""
    payload = json.loads(out.getvalue())
    assert payload["target_url"] == "http://pylon_main:8080/api/v2/elitea_core/register_descriptor/3"
    assert payload["descriptor"]["configuration"]["provided_ui"][0]["headers"]["X-Questionnaire-Proxy-Secret"] == REDACTED
    assert SECRET not in out.getvalue()

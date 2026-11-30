"""One-shot CLI to register the Questionnaire provider descriptor with pylon_main.

Reads the provider's own ``UI_HOST_SHARED_SECRET`` and URLs from the container environment,
accepts a one-time platform admin PAT via stdin (or ``--token-env``), builds the descriptor
in-process, and POSTs it directly to ``/api/v2/elitea_core/register_descriptor/<project_id>``.

Example (Docker Compose)::

    printf '%s' "$ADMIN_TOKEN" | docker compose exec -T -e PYTHONPATH=/data \\
        pylon_questionnaire python3 -m plugins.questionnaire_plugin.register --project-id 1
"""

from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Mapping, Sequence, TextIO

from .core.descriptor import REDACTED, build_descriptor
from .core.settings import SettingsError, _bool

DEFAULT_TIMEOUT_SECONDS = 30.0
MIN_PROXY_SECRET_LEN = 16


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse 3xx redirects so unauthenticated login redirects fail closed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _valid_http_url(value: str) -> bool:
    parsed = urllib.parse.urlsplit(value)
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _ssl_context(verify: bool) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _build_parser(default_verify: bool, default_platform_url: str, default_service_url: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m plugins.questionnaire_plugin.register",
        description="Register the Questionnaire provider descriptor with pylon_main.",
    )
    parser.add_argument(
        "--project-id",
        type=int,
        default=1,
        help="Target ELITEA project ID (default: 1 = global/all projects).",
    )
    parser.add_argument(
        "--platform-url",
        default=default_platform_url,
        help="Base platform API URL (default: $PLATFORM_API_URL).",
    )
    parser.add_argument(
        "--url",
        default="",
        help="Full registration URL overriding --platform-url and --project-id.",
    )
    parser.add_argument(
        "--service-url",
        default=default_service_url,
        help="Provider URL reachable from pylon_main (default: $SERVICE_LOCATION_URL or $APP_URL).",
    )
    parser.add_argument(
        "--token-env",
        default="",
        help="Environment variable name holding the platform admin PAT (otherwise read from stdin).",
    )
    parser.add_argument(
        "--verify",
        action=argparse.BooleanOptionalAction,
        default=default_verify,
        help="Verify TLS certificates when posting the descriptor (default: $QUESTIONNAIRE_PLATFORM_TLS_VERIFY or true).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"HTTP request timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS:g}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate configuration and print the redacted descriptor and target URL without posting.",
    )
    return parser


def _resolve_target_url(explicit_url: str, platform_url: str, project_id: int) -> str:
    if explicit_url.strip():
        target = explicit_url.strip()
        if not _valid_http_url(target):
            raise ValueError("--url must be a valid http:// or https:// URL")
        return target
    if project_id <= 0:
        raise ValueError("--project-id must be a positive integer")
    base = platform_url.strip().rstrip("/")
    if not _valid_http_url(base):
        raise ValueError("--platform-url (or PLATFORM_API_URL) must be a valid http:// or https:// URL")
    return f"{base}/api/v2/elitea_core/register_descriptor/{project_id}"


def _read_token(token_env: str, env: Mapping[str, str], stdin: TextIO) -> str:
    if token_env:
        token = (env.get(token_env) or "").strip()
        if not token:
            raise ValueError(f"environment variable {token_env!r} is empty or unset")
        return token
    isatty = getattr(stdin, "isatty", None)
    if callable(isatty) and isatty():
        raise ValueError("platform admin PAT required on stdin (or pass --token-env)")
    token = stdin.read().strip()
    if not token:
        raise ValueError("platform admin PAT on stdin is empty")
    return token


def _post_descriptor(
    *,
    target_url: str,
    token: str,
    descriptor: dict,
    verify: bool,
    timeout: float,
) -> tuple[int, bytes]:
    req = urllib.request.Request(
        target_url,
        data=json.dumps(descriptor).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    handlers: list[urllib.request.BaseHandler] = [_NoRedirectHandler()]
    if target_url.lower().startswith("https://"):
        handlers.append(urllib.request.HTTPSHandler(context=_ssl_context(verify)))
    opener = urllib.request.build_opener(*handlers)
    with opener.open(req, timeout=timeout) as resp:
        return int(resp.status), resp.read()


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    env = os.environ if env is None else env
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr

    try:
        default_verify = _bool(env.get("QUESTIONNAIRE_PLATFORM_TLS_VERIFY"), True)
    except SettingsError as exc:
        print(f"Configuration error: {exc}", file=stderr)
        return 2

    default_platform_url = (env.get("PLATFORM_API_URL") or "").strip()
    default_service_url = (env.get("SERVICE_LOCATION_URL") or env.get("APP_URL") or "").strip()

    parser = _build_parser(default_verify, default_platform_url, default_service_url)
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.timeout <= 0:
        print("Configuration error: --timeout must be positive", file=stderr)
        return 2

    proxy_secret = (env.get("UI_HOST_SHARED_SECRET") or "").strip()
    if len(proxy_secret) < MIN_PROXY_SECRET_LEN:
        print(
            f"Configuration error: UI_HOST_SHARED_SECRET must be at least {MIN_PROXY_SECRET_LEN} characters",
            file=stderr,
        )
        return 2

    service_url = (args.service_url or "").strip()
    if not _valid_http_url(service_url):
        print(
            "Configuration error: --service-url (or SERVICE_LOCATION_URL / APP_URL) must be a valid http:// or https:// URL",
            file=stderr,
        )
        return 2

    try:
        target_url = _resolve_target_url(args.url, args.platform_url, args.project_id)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=stderr)
        return 2

    if args.dry_run:
        preview = build_descriptor(service_location_url=service_url, proxy_secret=REDACTED)
        print(
            json.dumps({"target_url": target_url, "descriptor": preview}, indent=2),
            file=stdout,
        )
        return 0

    try:
        token = _read_token(args.token_env, env, stdin)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=stderr)
        return 2

    descriptor = build_descriptor(service_location_url=service_url, proxy_secret=proxy_secret)

    try:
        status, raw_body = _post_descriptor(
            target_url=target_url,
            token=token,
            descriptor=descriptor,
            verify=bool(args.verify),
            timeout=float(args.timeout),
        )
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        try:
            exc.close()
        except Exception:  # pylint: disable=W0703
            pass
        if 300 <= code < 400:
            print(
                f"Registration refused (HTTP {code}): platform admin token not accepted (redirect)",
                file=stderr,
            )
            return 1
        print(f"Registration failed (HTTP {code})", file=stderr)
        return 1
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        print(f"Registration failed ({exc.__class__.__name__})", file=stderr)
        return 1

    if raw_body.strip():
        try:
            parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and parsed.get("ok") is False:
            errors = parsed.get("errors")
            suffix = f" ({len(errors)} validation error(s))" if isinstance(errors, list) and errors else ""
            print(f"Registration rejected by platform (ok=false){suffix}", file=stderr)
            return 1

    print(f"Registration successful (HTTP {status}): {target_url}", file=stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

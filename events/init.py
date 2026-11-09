#!/usr/bin/python3
# coding=utf-8

"""Register the provider descriptor with the platform on startup (PLAN.md §9.1)."""

import time

from pylon.core.tools import log, web

from ..methods.descriptor import redact_descriptor


def registration_tls_verify(config, settings) -> bool:
    """TLS verification for the registration call, which carries the proxy secret: on unless the
    deployment explicitly turns it off (``ai_run_platform_verify``), following ``platform_tls_verify``."""
    value = config.get("ai_run_platform_verify")
    if value is None or value == "":
        return bool(getattr(settings, "platform_tls_verify", True))
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("0", "false", "no", "off")


class Event:
    """Event Resource. self is the Module instance."""

    @web.event("pylon_modules_initialized")
    def handle_pylon_modules_initialized(self, _context, _event, payload):
        if self.context.id != payload:
            return
        import requests  # shipped by the Pylon base image
        config = self.descriptor.config
        url = config.get("ai_run_platform_url") or ""
        token = config.get("ai_run_platform_token") or ""
        verify = registration_tls_verify(config, self.settings)
        timeout = config.get("ai_run_platform_timeout", 120)
        delay = config.get("ai_run_platform_delay", 5)
        if not url:
            log.info("No ai_run_platform_url configured; skipping provider registration")
            return
        log.info("Will register Questionnaire provider in %s seconds", delay)
        time.sleep(delay)
        descriptor = self.provider_descriptor()
        log.info("Registering Questionnaire provider: %s", redact_descriptor(descriptor))
        headers = {"Authorization": f"Bearer {token}"} if token else None
        attempts = int(config.get("ai_run_platform_attempts", 6))
        backoff = float(config.get("ai_run_platform_backoff", 10))
        for attempt in range(1, attempts + 1):
            try:
                result = requests.post(url, headers=headers, json=descriptor, verify=verify, timeout=timeout,
                                       allow_redirects=False)
                if 300 <= result.status_code < 400:
                    # The platform redirects an unauthenticated call to its login page.
                    log.error("Questionnaire provider registration refused: token not accepted (redirect)")
                    return
                result.raise_for_status()
                log.info("Questionnaire provider registration successful: %s", result.status_code)
                return
            except requests.RequestException as exc:
                # Never log the response body wholesale: it could echo the request.
                status = getattr(getattr(exc, "response", None), "status_code", None)
                log.error("Failed to register Questionnaire provider (attempt %s/%s, status %s): %s",
                          attempt, attempts, status, exc.__class__.__name__)
                if status is not None and 400 <= status < 500:
                    return   # a client error will not get better by retrying
            time.sleep(backoff * attempt)

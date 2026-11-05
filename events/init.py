#!/usr/bin/python3
# coding=utf-8

"""Register the provider descriptor with the platform on startup (PLAN.md §9.1)."""

import time

import requests

from pylon.core.tools import log, web

from ..methods.descriptor import redact_descriptor


class Event:
    """Event Resource. self is the Module instance."""

    @web.event("pylon_modules_initialized")
    def handle_pylon_modules_initialized(self, _context, _event, payload):
        if self.context.id != payload:
            return
        config = self.descriptor.config
        url = config.get("ai_run_platform_url") or ""
        token = config.get("ai_run_platform_token") or ""
        verify = config.get("ai_run_platform_verify", False)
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
        try:
            result = requests.post(url, headers=headers, json=descriptor, verify=verify, timeout=timeout)
            result.raise_for_status()
            log.info("Questionnaire provider registration successful: %s", result.status_code)
        except requests.RequestException as exc:
            # Never log the response body wholesale: it could echo the request.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            log.error("Failed to register Questionnaire provider (status %s): %s", status, exc.__class__.__name__)

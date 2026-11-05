#!/usr/bin/python3
# coding=utf-8

"""Questionnaire Plugin Module"""

from pylon.core.tools import log, module


class Module(module.ModuleModel):
    """Questionnaire Plugin Module"""

    def __init__(self, context, descriptor):
        self.context = context
        self.descriptor = descriptor

    def init(self):
        """Initialize the plugin"""
        log.info("Initializing Questionnaire Plugin")
        self.descriptor.init_all(
            url_prefix="/",
            static_url_prefix="/static",
        )
        log.info("Questionnaire Plugin initialized")

    def deinit(self):
        """Cleanup when plugin is disabled"""
        log.info("Deinitializing Questionnaire Plugin")
        shutdown = getattr(self, "shutdown_hooks", None) or []
        for hook in shutdown:
            try:
                hook()
            except Exception:  # pylint: disable=W0703
                log.exception("Shutdown hook failed")

#!/usr/bin/python3
# coding=utf-8

"""Plugin initialisation: settings, database, migrations, role resolver, user names, request guard."""

import functools
import time

from pylon.core.tools import log, web

from ..core.db.base import make_engine, make_session_factory
from ..core.db.migrate import upgrade_head
from ..core.platform.roles import CachingRoleResolver, RpcRoleResolver, display_name
from ..core.settings import Settings, SettingsError
from ..web.auth import install_guard

RPC_TIMEOUT_SECONDS = 10


class Method:
    """Initialization methods"""

    @web.init()
    def init_core(self):
        """Fail closed: no database URL or no proxy secret means the plugin does not start."""
        log.info("Initializing Questionnaire Plugin core")
        self.start_time = time.time()
        try:
            self.settings = Settings.from_config(self.descriptor.config)
            self.settings.require_api_secret()
        except SettingsError as exc:
            log.error("Questionnaire Plugin configuration invalid: %s", exc)
            raise
        log.info("Questionnaire settings: %s", self.settings.redacted())
        #
        self.engine = make_engine(self.settings.database_url)
        log.info("Applying database migrations")
        upgrade_head(self.settings.database_url)
        self.session_factory = make_session_factory(self.engine)
        #
        rpc_call = self.context.rpc_manager.timeout(RPC_TIMEOUT_SECONDS)
        self.role_resolver = CachingRoleResolver(
            RpcRoleResolver(rpc_call), ttl_seconds=self.settings.roles_cache_seconds,
        )
        self.user_name_of = functools.partial(display_name, rpc_call)
        install_guard(self.descriptor.app, self.settings, self.role_resolver)
        #
        self.shutdown_hooks = [self.engine.dispose]
        log.info("Questionnaire Plugin core ready")

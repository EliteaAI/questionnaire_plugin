#!/usr/bin/python3
# coding=utf-8

"""Health route (unauthenticated; the only one)."""

import datetime
import time

from sqlalchemy import text

from pylon.core.tools import web

from ..core.db.migrate import is_at_head


class Route:
    @web.route("/health", methods=["GET"])
    def health_route(self):
        uptime = int(time.time() - getattr(self, "start_time", time.time()))
        database = "unknown"
        status = "UP"
        try:
            with self.engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            database = "at_head" if is_at_head(self.engine) else "migrating"
        except Exception:  # pylint: disable=W0703
            database = "unreachable"
            status = "DEGRADED"
        body = {
            "status": status,
            "providerVersion": "0.1.0",
            "uptime": uptime,
            "timestamp": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "plugin": "questionnaire",
            "database": database,
        }
        return body, (200 if status == "UP" else 503)

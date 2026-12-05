"""Questionnaire worker: leases runs from the database and executes their stages.

Ceilings (PLAN.md §4.1): at most ``worker_max_runs`` runs in this process and
``installation_max_runs`` leased runs across all workers. A lease lasts
``lease_seconds`` and is renewed every ``heartbeat_seconds``; a worker that dies stops
renewing, and any other worker claims the run once the lease expires.

Besides the runs, a worker refreshes one due source knowledge map at a time, in its own thread.

Run with ``WORKER_MODE=1`` (refuses to start otherwise, so the API container cannot
start a worker loop by accident).
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import sys
import threading
import time
import uuid

from sqlalchemy.orm import sessionmaker

from ..core.db.base import make_engine, make_session_factory
from ..core.db.migrate import wait_for_head
from ..core.db.models import Run
from ..core.crypto import CredentialBox, CredentialError
from ..core.pipeline.runtime import RunServices
from ..core.pipeline.stages import LeaseHandle, RunContext, StageRunner, stage_set_by_name
from ..core.runs.leasing import claim_run, heartbeat
from ..core.settings import Settings, SettingsError
from ..core.sources.knowledge_map import claim_map_refresh, run_map_refresh

log = logging.getLogger("questionnaire.worker")

DEFAULT_SHUTDOWN_GRACE_SECONDS = 30.0


def make_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


class Worker:
    def __init__(self, settings: Settings, session_factory: sessionmaker, *, worker_id: str | None = None,
                 shutdown_grace_seconds: float = DEFAULT_SHUTDOWN_GRACE_SECONDS, services=None) -> None:
        self.settings = settings
        self.services = services
        self.session_factory = session_factory
        self.worker_id = worker_id or make_worker_id()
        self.shutdown_grace_seconds = shutdown_grace_seconds
        self.stages = stage_set_by_name(settings.stage_set)
        self.runner = StageRunner(self.stages, session_factory)
        self.stop_event = threading.Event()
        # One daemon thread per leased run (bounded by worker_max_runs): after the
        # shutdown grace the process exits even if a stage is still running; its lease
        # then expires and another worker resumes the run.
        self._active: dict[int, tuple[LeaseHandle, threading.Thread]] = {}
        self._lock = threading.Lock()
        self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop, name="heartbeat", daemon=True)
        self.claimed_total = 0
        self._map_thread: threading.Thread | None = None

    # ---------------------------------------------------------------- lifecycle

    def request_stop(self, *_args) -> None:
        if not self.stop_event.is_set():
            log.info("worker %s: stop requested", self.worker_id)
            self.stop_event.set()

    def serve_forever(self) -> None:
        log.info("worker %s: starting with %s", self.worker_id, self.settings.redacted())
        self._heartbeat_thread.start()
        try:
            while not self.stop_event.is_set():
                self._refresh_map_if_due()
                claimed = self._claim_if_capacity()
                if not claimed:
                    self.stop_event.wait(self.settings.poll_seconds)
        finally:
            self._shutdown()

    def _shutdown(self) -> None:
        deadline = time.monotonic() + self.shutdown_grace_seconds
        with self._lock:
            active = list(self._active.items())
        if active:
            log.info("worker %s: waiting up to %.0fs for %d active run(s)", self.worker_id,
                     self.shutdown_grace_seconds, len(active))
        for run_id, (handle, thread) in active:
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                # Hand the run over: stop renewing, the lease expires, another worker resumes.
                handle.stop.set()
                log.warning("worker %s: run %s not finished within grace; lease will expire", self.worker_id, run_id)
        if self._map_thread is not None:
            # A refresh cut off here is claimed again once its map lease runs out.
            self._map_thread.join(max(0.0, deadline - time.monotonic()))
        log.info("worker %s: stopped", self.worker_id)

    # ------------------------------------------------------------------- claiming

    def _claim_if_capacity(self) -> bool:
        with self._lock:
            if len(self._active) >= self.settings.worker_max_runs:
                return False
        with self.session_factory() as session:
            try:
                run = claim_run(
                    session, self.worker_id, lease_seconds=self.settings.lease_seconds,
                    installation_max_runs=self.settings.installation_max_runs,
                )
            except Exception:  # pylint: disable=W0703
                log.exception("worker %s: claim failed", self.worker_id)
                return False
            if run is None:
                return False
            run_id, project_id = run.id, run.project_id
        self.claimed_total += 1
        log.info("worker %s: claimed run %s (project %s, attempt %s)", self.worker_id, run_id, project_id, run.attempt)
        handle = LeaseHandle(worker_id=self.worker_id)
        ctx = RunContext(run_id=run_id, project_id=project_id, session_factory=self.session_factory, lease=handle,
                         services=self.services)
        thread = threading.Thread(target=self._execute, args=(ctx,), name=f"run-{run_id}", daemon=True)
        with self._lock:
            self._active[run_id] = (handle, thread)
        thread.start()
        return True

    def _execute(self, ctx: RunContext) -> str:
        try:
            final = self.runner.run(ctx)
            log.info("worker %s: run %s -> %s", self.worker_id, ctx.run_id, final)
            return final
        finally:
            with self._lock:
                self._active.pop(ctx.run_id, None)

    # ------------------------------------------------------------- knowledge map

    def _refresh_map_if_due(self) -> bool:
        """Claim one due map refresh and run it beside the runs; the next one waits until it ends."""
        if self.services is None or self.stop_event.is_set():
            return False
        if self._map_thread is not None and self._map_thread.is_alive():
            return False
        try:
            with self.session_factory() as session:
                claim = claim_map_refresh(session)
                session.commit()
        except Exception:  # pylint: disable=W0703
            log.exception("worker %s: map claim failed", self.worker_id)
            return False
        if claim is None:
            return False
        log.info("worker %s: refreshing the map of source %s (sync %s)", self.worker_id, claim.source_id,
                 claim.sync_id)
        self._map_thread = threading.Thread(target=run_map_refresh, args=(self.session_factory, claim, self.services),
                                            name=f"map-{claim.sync_id}", daemon=True)
        self._map_thread.start()
        return True

    # ------------------------------------------------------------------ heartbeat

    def _heartbeat_loop(self) -> None:
        interval = self.settings.heartbeat_seconds
        while not self.stop_event.wait(interval):
            self._heartbeat_once()

    def _heartbeat_once(self) -> None:
        with self._lock:
            run_ids = [rid for rid, (handle, _) in self._active.items() if not handle.stop.is_set()]
        if not run_ids:
            return
        try:
            with self.session_factory() as session:
                kept = heartbeat(session, self.worker_id, run_ids, lease_seconds=self.settings.lease_seconds)
        except Exception:  # pylint: disable=W0703
            log.exception("worker %s: heartbeat failed; leases may expire", self.worker_id)
            return
        lost = set(run_ids) - kept
        if lost:
            with self._lock:
                for run_id in lost:
                    entry = self._active.get(run_id)
                    if entry:
                        entry[0].lost.set()
            log.warning("worker %s: lease lost for run(s) %s", self.worker_id, sorted(lost))


def configure_logging() -> None:
    logging.basicConfig(
        level=os.environ.get("QUESTIONNAIRE_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )


def production_services(settings: Settings):
    """Platform and model clients for the real stage sets; ``None`` for the scaffold sets."""
    if settings.stage_set in ("noop", "block_forever"):
        return None
    if not settings.platform_api_url:
        raise SettingsError(f"PLATFORM_API_URL is required for stage set {settings.stage_set}")
    try:
        return RunServices(settings.platform_api_url, CredentialBox(settings.credential_key),
                           verify_tls=settings.platform_tls_verify)
    except CredentialError as exc:
        raise SettingsError(str(exc)) from exc


def main(services_factory=None) -> int:
    """Worker entrypoint. ``services_factory(settings)`` builds the services; the production
    entrypoint always uses ``production_services`` (tests pass their own factory in code,
    never through the environment)."""
    configure_logging()
    if os.environ.get("WORKER_MODE", "") != "1":
        log.error("refusing to start: WORKER_MODE is not 1")
        return 2
    try:
        settings = Settings.from_env()
        services = (services_factory or production_services)(settings)
    except SettingsError as exc:
        log.error("invalid settings: %s", exc)
        return 2
    engine = make_engine(settings.database_url)
    wait_for_head(engine, timeout_seconds=float(os.environ.get("QUESTIONNAIRE_SCHEMA_WAIT_SECONDS", "300")))
    worker = Worker(
        settings, make_session_factory(engine),
        shutdown_grace_seconds=float(os.environ.get("QUESTIONNAIRE_SHUTDOWN_GRACE_SECONDS", DEFAULT_SHUTDOWN_GRACE_SECONDS)),
        services=services,
    )
    signal.signal(signal.SIGTERM, worker.request_stop)
    signal.signal(signal.SIGINT, worker.request_stop)
    worker.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

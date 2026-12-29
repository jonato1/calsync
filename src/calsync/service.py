"""The unattended loop: sync, report to healthchecks.io, wait, repeat."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from urllib.parse import urlsplit

import requests

from .accounts import SetupError
from .config import ConfigError
from .engine import Report
from .ledger import LedgerError
from .providers.base import ProviderError

log = logging.getLogger("calsync")

BAD_RUNS_BEFORE_FAIL = 3  # one dropped connection is not worth an alert
MAX_WAIT = 3600.0


class Monitor:
    """Pings a healthchecks.io address. The address is a secret, so it is never logged."""

    def __init__(self, url: str | None, post: Callable = requests.post):
        if url and (urlsplit(url).scheme != "https" or not urlsplit(url).netloc):
            raise SetupError("HEALTHCHECK_URL must start with https://")
        self.url = url.rstrip("/") if url else None
        self.post = post

    def ping(self, ok: bool) -> None:
        if not self.url:
            return
        try:
            response = self.post(self.url + ("" if ok else "/fail"), timeout=10)
            if response.status_code != 200:
                log.warning("the monitoring service returned %s", response.status_code)
        except requests.RequestException as e:
            log.warning("could not reach the monitoring service (%s)", type(e).__name__)


class Service:
    def __init__(
        self,
        sync: Callable[[], Report],
        monitor: Monitor,
        interval: float,
        stop: threading.Event | None = None,
    ):
        self.sync = sync
        self.monitor = monitor
        self.interval = interval
        self.stop = stop or threading.Event()
        self.bad_runs = 0
        self.blocked_runs = 0

    def run_forever(self) -> None:
        log.info("started; syncing every %g minutes", self.interval / 60)
        while not self.stop.is_set():
            self.stop.wait(self.run_once())
        log.info("stopped")

    def run_once(self) -> float:
        """Sync once and return how many seconds to wait. Only a bug could make this raise."""
        try:
            report = self.sync()
        except (ConfigError, SetupError, LedgerError) as e:
            # A person has to fix this, so alert at once and slow down rather than hammer away.
            return self._blocked(str(e))
        except ProviderError as e:
            return self._bad([str(e)], urgent=False)
        except Exception:
            # Keep the service alive, but never print the message: it could hold event details.
            log.error("unexpected error", exc_info=_without_message())
            return self._bad([], urgent=True)

        self.blocked_runs = 0
        if report.applied:
            log.info("%d steps done", report.applied)
        for note in report.plan.notes:
            log.info("%s", note)
        if report.ok:
            if not report.applied:
                log.info("nothing to do")
            if self.bad_runs:
                log.info("working normally again")
            self.bad_runs = 0
            self.monitor.ping(ok=True)
            return self.interval
        if report.failed:
            log.warning("%d events failed and will be retried", report.failed)
        return self._bad(report.alerts, urgent=report.sign_in_rejected or bool(report.plan.guarded))

    def _bad(self, problems: list[str], urgent: bool) -> float:
        self.bad_runs += 1
        for problem in problems:
            log.warning("%s", problem)
        if urgent or self.bad_runs >= BAD_RUNS_BEFORE_FAIL:
            self.monitor.ping(ok=False)
        return self.interval

    def _blocked(self, problem: str) -> float:
        self.blocked_runs += 1
        wait = min(self.interval * 2 ** (self.blocked_runs - 1), max(MAX_WAIT, self.interval))
        log.error("%s", problem)
        log.error("next try in %g minutes", wait / 60)
        self.monitor.ping(ok=False)
        return wait


def _without_message():
    """The current exception with its type and location, but not its text."""
    import sys

    kind, _, trace = sys.exc_info()
    return RuntimeError, RuntimeError(kind.__name__), trace

"""HTTP with the safety limits both adapters share."""

from __future__ import annotations

import time
from collections.abc import Callable
from urllib.parse import urljoin, urlsplit

import requests

from .base import AuthError, ProviderError, Rejected

ATTEMPTS = 4
MAX_WAIT = 30.0
MAX_REDIRECTS = 3
READS = frozenset({"GET", "PROPFIND", "REPORT"})


class Http:
    """Sends only allowed methods, only over HTTPS, only to the provider's own hosts.

    Errors never contain URLs or response text, which could include private details.
    """

    def __init__(
        self,
        session: requests.Session,
        name: str,
        host: str,
        methods: frozenset[str],
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.session = session
        self.name = name
        self.host = host
        self.methods = methods
        self.sleep = sleep

    def _allowed_host(self, url: str) -> bool:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return parts.scheme == "https" and (host == self.host or host.endswith("." + self.host))

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        if method not in self.methods:
            raise Rejected(f"{self.name}: {method} is blocked; this connection is read-only")
        for _ in range(MAX_REDIRECTS + 1):
            if not self._allowed_host(url):
                raise ProviderError(f"{self.name}: refused to contact an unexpected server")
            response = self._send(method, url, kwargs)
            if response.status_code not in (301, 302, 307, 308):
                return response
            url = urljoin(url, response.headers.get("Location", ""))
        raise ProviderError(f"{self.name}: too many redirects")

    def _send(self, method: str, url: str, kwargs: dict) -> requests.Response:
        problem = ""
        for attempt in range(ATTEMPTS):
            wait = 2.0**attempt
            try:
                response = self.session.request(
                    method, url, timeout=30, allow_redirects=False, **kwargs
                )
            except requests.RequestException as e:
                problem = f"could not connect ({type(e).__name__})"
                if method not in READS:
                    raise ProviderError(f"{self.name}: {problem}") from None
            else:
                if response.status_code == 401:
                    raise AuthError(f"{self.name}: sign-in rejected")
                if not _temporary(response):
                    return response
                if method not in READS and not _throttled(response):
                    # It may have been carried out. Repeating it blindly is not safe.
                    raise ProviderError(f"{self.name}: returned {response.status_code}")
                problem = f"returned {response.status_code}"
                after = response.headers.get("Retry-After", "")
                wait = float(after) if after.isdigit() else wait
            if attempt < ATTEMPTS - 1:
                self.sleep(min(wait, MAX_WAIT))
        raise ProviderError(f"{self.name}: {problem}")


def _throttled(response: requests.Response) -> bool:
    """Turned away for going too fast, so certainly not carried out."""
    if response.status_code == 403:
        return "ateLimitExceeded" in response.text  # Google's rateLimit- and userRateLimit-
    return response.status_code == 429


def _temporary(response: requests.Response) -> bool:
    return _throttled(response) or response.status_code >= 500

"""What a calendar provider must offer.

Rules for adapters:
- Never notify anyone (Google: sendUpdates=none) and never write attendees or an organizer.
- A write that may have been partly carried out must raise a plain ProviderError. Rejected,
  NotFound, AlreadyExists and EtagMismatch all promise that nothing was changed.
- `update` changes only the fields in `Content`; anything else on the event is preserved.
- Return the event as the provider stored it, not as it was sent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from ..model import Content, Marker, RemoteEvent


class ProviderError(Exception):
    """A request failed. Safe to retry on the next run."""


class AuthError(ProviderError):
    """Credentials are missing, expired or revoked."""


class NotFound(ProviderError):
    pass


class AlreadyExists(ProviderError):
    """The id is in use, possibly by a deleted event."""


class EtagMismatch(ProviderError):
    """The event changed since it was last read."""


class TokenInvalid(ProviderError):
    """The sync token was rejected (Google's 410). Fetch again without one."""


class Rejected(ProviderError):
    """The provider refused a write outright, so nothing was changed."""


class Unreadable(ProviderError):
    """One event could not be understood. It is reported and left alone, never guessed at."""


@dataclass(frozen=True)
class Changes:
    """The result of a fetch.

    `gone` lists only deletions the provider reported. When `full` is true, `events` is a complete
    listing, and an event missing from it is NOT assumed deleted: the engine checks each one.
    `unchanged` are listed events whose etag matched, so they were not read again.
    """

    events: list[RemoteEvent] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)
    token: str | None = None
    full: bool = False
    unchanged: frozenset[str] = frozenset()
    unreadable: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CalendarInfo:
    id: str
    title: str
    managed_as: str | None = None  # the config name, if calsync created this calendar
    writable: bool = True


@dataclass(frozen=True)
class Saved:
    """One event from a backup. For iCloud, whose backups have no file names, `id` is the UID."""

    event: RemoteEvent
    raw: object  # the provider's own form, which has details such as alarms


class Provider(Protocol):
    def list_calendars(self) -> list[CalendarInfo]: ...

    def title(self, cal_id: str) -> str: ...

    def create_calendar(self, title: str, managed_as: str) -> str: ...

    def fetch(self, cal_id: str, token: str | None, known: dict[str, str]) -> Changes:
        """`known` maps the ids we hold to their etags, for providers without sync tokens."""
        ...

    def get(self, cal_id: str, event_id: str) -> RemoteEvent:
        """Raises NotFound if the event is deleted or never existed."""
        ...

    def export(self, cal_id: str) -> dict[str, str]:
        """Complete backups of a calendar, by file extension."""
        ...

    def create(
        self, cal_id: str, event_id: str, content: Content, marker: Marker | None
    ) -> RemoteEvent: ...

    def update(
        self, cal_id: str, event_id: str, content: Content, marker: Marker | None, etag: str
    ) -> RemoteEvent:
        """`marker=None` leaves any existing marker alone."""
        ...

    def delete(self, cal_id: str, event_id: str, etag: str) -> None: ...

    def saved(self, files: dict[str, str]) -> tuple[list[Saved], list[str]]:
        """Read back what `export` made: the events, and the ids of any it cannot understand."""
        ...

    def restore(self, cal_id: str, event_id: str, saved: Saved) -> RemoteEvent:
        """Create a saved event again under a new id, without its guests or marker."""
        ...


class Guarded:
    """Lets writes through only to approved calendars and to test calendars.

    A test calendar is one whose title, read from the provider, starts with the prefix. Others
    must be approved one by one, by name and title, so a wrong id in the config cannot point a
    write at the wrong calendar.
    """

    def __init__(self, provider: Provider, prefix: str):
        self._provider = provider
        self._prefix = prefix
        self._allowed: dict[str, bool] = {}

    def __getattr__(self, name: str):
        if name not in ("list_calendars", "fetch", "get", "export", "title", "saved"):
            raise AttributeError(name)
        return getattr(self._provider, name)

    def approve(self, cal_id: str, title: str) -> str | None:
        """Allow writing if the calendar really has this title. Otherwise return its real one."""
        actual = self._provider.title(cal_id)
        if actual.strip() != title.strip():
            return actual
        self._allowed[cal_id] = True
        return None

    def _check(self, cal_id: str) -> None:
        if cal_id not in self._allowed:
            self._allowed[cal_id] = self._provider.title(cal_id).startswith(self._prefix)
        if not self._allowed[cal_id]:
            raise Rejected("writing to this calendar is locked; it has not been approved")

    def create_calendar(self, title: str, managed_as: str) -> str:
        if not title.startswith(self._prefix):
            raise Rejected("creating this calendar is locked; only test calendars are allowed")
        return self._provider.create_calendar(title, managed_as)

    def create(self, cal_id, event_id, content, marker) -> RemoteEvent:
        self._check(cal_id)
        return self._provider.create(cal_id, event_id, content, marker)

    def update(self, cal_id, event_id, content, marker, etag) -> RemoteEvent:
        self._check(cal_id)
        return self._provider.update(cal_id, event_id, content, marker, etag)

    def delete(self, cal_id, event_id, etag) -> None:
        self._check(cal_id)
        self._provider.delete(cal_id, event_id, etag)

    def restore(self, cal_id, event_id, saved) -> RemoteEvent:
        self._check(cal_id)
        return self._provider.restore(cal_id, event_id, saved)

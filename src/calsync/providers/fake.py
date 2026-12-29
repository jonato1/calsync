"""In-memory provider for tests, imitating either Google or iCloud."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from ..model import Content, Marker, RemoteEvent
from .base import (
    AlreadyExists,
    AuthError,
    CalendarInfo,
    Changes,
    EtagMismatch,
    NotFound,
    Rejected,
    TokenInvalid,
)


class Killed(BaseException):
    """Stands in for the process dying. Not an Exception, so nothing can handle it."""


@dataclass
class Clock:
    """Shared by all fakes so that 'latest edit' is meaningful across providers."""

    now: datetime = datetime(2027, 1, 4, 12, 0, tzinfo=UTC)

    def tick(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


@dataclass
class _Calendar:
    info: CalendarInfo
    events: dict[str, RemoteEvent] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)  # event ids, in order of change


class FakeProvider:
    """kind='google': incremental tokens, reports deletions, never lets an id be reused.
    kind='icloud': always lists everything, so deletions only show up as absences.
    """

    def __init__(self, kind: str, clock: Clock):
        self.kind = kind
        self.clock = clock
        self.calendars: dict[str, _Calendar] = {}
        self.writes: list[tuple[str, str, str]] = []  # (operation, calendar id, event id)
        self.epoch = 0
        self.auth_ok = True
        self.hidden: set[str] = set()  # events a flaky listing leaves out
        self.broken: set[str] = set()  # event ids whose writes always fail
        self.before_write: Callable[[], None] = lambda: None
        self.after_write: Callable[[], None] = lambda: None
        self.normalize: Callable[[Content], Content] = lambda c: c

    # --- what a person does in their calendar app --------------------------------------------

    def add_calendar(self, cal_id: str, title: str | None = None) -> None:
        self.calendars[cal_id] = _Calendar(CalendarInfo(cal_id, title or cal_id))

    def user_put(self, cal_id: str, event_id: str, content: Content, **fields) -> RemoteEvent:
        old = self.calendars[cal_id].events.get(event_id)
        base = old or RemoteEvent(event_id, event_id, "", self.clock.now, content)
        return self._store(cal_id, replace(base, content=content, deleted=False, **fields))

    def user_delete(self, cal_id: str, event_id: str) -> None:
        self._store(cal_id, replace(self.calendars[cal_id].events[event_id], deleted=True))

    def live(self, cal_id: str) -> dict[str, RemoteEvent]:
        return {i: e for i, e in self.calendars[cal_id].events.items() if not e.deleted}

    def expire_tokens(self) -> None:
        self.epoch += 1

    # --- the Provider interface --------------------------------------------------------------

    def list_calendars(self) -> list[CalendarInfo]:
        self._check()
        return [c.info for c in self.calendars.values()]

    def title(self, cal_id: str) -> str:
        return self._calendar(cal_id).info.title

    def create_calendar(self, title: str, managed_as: str) -> str:
        self._check()
        self.before_write()
        cal_id = f"created-{len(self.calendars) + 1}"
        self.calendars[cal_id] = _Calendar(CalendarInfo(cal_id, title, managed_as))
        self.writes.append(("create_calendar", cal_id, ""))
        self.after_write()
        return cal_id

    def fetch(self, cal_id: str, token: str | None, known: dict[str, str]) -> Changes:
        cal = self._calendar(cal_id)
        position = f"{self.epoch}:{len(cal.log)}"
        if self.kind == "icloud" or token is None:
            listed = [e for i, e in self.live(cal_id).items() if i not in self.hidden]
            same = frozenset(e.id for e in listed if known.get(e.id) == e.etag)
            changed = [e for e in listed if e.id not in same]
            return Changes(changed, [], position, full=True, unchanged=same)
        epoch, start = token.split(":")
        if int(epoch) != self.epoch:
            raise TokenInvalid("410")
        changed = [cal.events[i] for i in dict.fromkeys(cal.log[int(start) :])]
        return Changes(
            [e for e in changed if not e.deleted], [e.id for e in changed if e.deleted], position
        )

    def get(self, cal_id: str, event_id: str) -> RemoteEvent:
        event = self._calendar(cal_id).events.get(event_id)
        if event is None or event.deleted:
            raise NotFound(event_id)
        return event

    def create(
        self, cal_id: str, event_id: str, content: Content, marker: Marker | None
    ) -> RemoteEvent:
        old = self._calendar(cal_id).events.get(event_id)
        if old and (self.kind == "google" or not old.deleted):
            raise AlreadyExists(event_id)
        event = RemoteEvent(event_id, event_id, "", self.clock.now, content, marker=marker)
        return self._write("create", cal_id, event)

    def update(
        self, cal_id: str, event_id: str, content: Content, marker: Marker | None, etag: str
    ) -> RemoteEvent:
        old = self._current(cal_id, event_id, etag)
        return self._write(
            "update", cal_id, replace(old, content=content, marker=marker or old.marker)
        )

    def delete(self, cal_id: str, event_id: str, etag: str) -> None:
        old = self._current(cal_id, event_id, etag)
        self._write("delete", cal_id, replace(old, deleted=True))

    # --- internals ---------------------------------------------------------------------------

    def _check(self) -> None:
        if not self.auth_ok:
            raise AuthError("credentials expired")

    def _calendar(self, cal_id: str) -> _Calendar:
        self._check()
        if cal_id not in self.calendars:
            raise NotFound(cal_id)
        return self.calendars[cal_id]

    def _current(self, cal_id: str, event_id: str, etag: str) -> RemoteEvent:
        event = self.get(cal_id, event_id)
        if event.etag != etag:
            raise EtagMismatch(event_id)
        return event

    def _write(self, operation: str, cal_id: str, event: RemoteEvent) -> RemoteEvent:
        self.before_write()
        if event.id in self.broken:
            raise Rejected("400")
        content = self.normalize(event.content)
        if self.kind == "google" and content.overrides and operation != "delete":
            # Like the real API: the series is one request, its changed occurrences are others.
            event = self._store(cal_id, replace(event, content=replace(content, overrides=())))
            self.after_write()
            self.before_write()
        stored = self._store(cal_id, replace(event, content=content))
        self.writes.append((operation, cal_id, event.id))
        self.after_write()
        return stored

    def _store(self, cal_id: str, event: RemoteEvent) -> RemoteEvent:
        cal = self.calendars[cal_id]
        cal.log.append(event.id)
        stored = replace(event, etag=f"etag-{len(cal.log)}", updated=self.clock.tick())
        cal.events[event.id] = stored
        return stored

"""Provider-neutral event model.

Times are stored as local wall-clock time plus a zone name, never converted to UTC, so a weekly
09:00 meeting stays at 09:00 across a daylight saving change.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr


class Key(NamedTuple):
    """An event's address: the calendar's name in the config, and the provider's event id."""

    cal: str
    id: str


@dataclass(frozen=True)
class EventTime:
    """A `date` for all-day events, otherwise a naive local datetime plus zone (None = floating)."""

    value: date | datetime
    tz: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.value, datetime):
            if self.value.tzinfo is not None:
                raise ValueError("EventTime takes a naive local datetime; pass the zone as tz")
        elif self.tz is not None:
            raise ValueError("all-day times have no zone")

    @property
    def all_day(self) -> bool:
        return not isinstance(self.value, datetime)

    def local(self) -> datetime:
        return datetime.combine(self.value, time()) if self.all_day else self.value

    def instant(self) -> datetime:
        return self.local().replace(tzinfo=ZoneInfo(self.tz) if self.tz else UTC)

    def to_json(self) -> list:
        return [self.value.isoformat(), self.tz]

    @classmethod
    def from_json(cls, data: list) -> EventTime:
        text, tz = data
        return cls(datetime.fromisoformat(text) if "T" in text else date.fromisoformat(text), tz)


@dataclass(frozen=True)
class Override:
    """A changed occurrence of a series, or a cancelled one when `content` is None.

    Adapters turn EXDATEs into cancelled overrides so both providers look the same.
    """

    recurrence_id: EventTime
    content: Content | None = None


@dataclass(frozen=True)
class Content:
    """Everything calsync copies. Attendees are deliberately not part of it."""

    title: str
    start: EventTime
    end: EventTime  # exclusive, as in iCalendar
    description: str = ""
    location: str = ""
    shows_busy: bool = True
    recurrence: tuple[str, ...] = ()  # RRULE / RDATE lines on the series master
    overrides: tuple[Override, ...] = ()

    def to_json(self) -> dict:
        return {
            "title": self.title,
            "start": self.start.to_json(),
            "end": self.end.to_json(),
            "description": self.description,
            "location": self.location,
            "shows_busy": self.shows_busy,
            "recurrence": list(self.recurrence),
            "overrides": [
                [o.recurrence_id.to_json(), o.content.to_json() if o.content else None]
                for o in self.overrides
            ],
        }

    @classmethod
    def from_json(cls, data: dict) -> Content:
        return cls(
            title=data["title"],
            start=EventTime.from_json(data["start"]),
            end=EventTime.from_json(data["end"]),
            description=data["description"],
            location=data["location"],
            shows_busy=data["shows_busy"],
            recurrence=tuple(data["recurrence"]),
            overrides=tuple(
                Override(EventTime.from_json(rid), cls.from_json(c) if c else None)
                for rid, c in data["overrides"]
            ),
        )


def _canonical(content: Content) -> dict:
    """JSON form with differences that carry no meaning removed."""
    data = content.to_json()
    for field in ("title", "description", "location"):
        data[field] = data[field].replace("\r\n", "\n").strip()
    data["recurrence"] = sorted(_canonical_rule(r) for r in content.recurrence)
    data["overrides"] = sorted(
        (
            [o.recurrence_id.to_json(), _canonical(o.content) if o.content else None]
            for o in content.overrides
            if not _is_unchanged(o, content)
        ),
        key=lambda pair: json.dumps(pair[0]),
    )
    return data


def occurrence(series: Content, at: EventTime) -> Content:
    """What the occurrence at `at` looks like when it has not been changed."""
    end = EventTime(at.value + (series.end.value - series.start.value), series.end.tz)
    return replace(series, start=at, end=end, recurrence=(), overrides=())


def _is_unchanged(override: Override, series: Content) -> bool:
    """Providers sometimes keep an 'exception' that is identical to the series."""
    if override.content is None or series.start.tz != series.end.tz:
        return False
    if override.recurrence_id.all_day != series.start.all_day:
        return False
    return _canonical(override.content) == _canonical(occurrence(series, override.recurrence_id))


def same_schedule(a: Content, b: Content) -> bool:
    """Whether two events happen at the same times. Floating times cannot be compared."""

    def times(c: Content):
        data = _canonical(c)
        changed = [[rid, o and [o["start"], o["end"]]] for rid, o in data["overrides"]]
        return [data["start"], data["end"], data["recurrence"], changed]

    if any(t.tz is None and not t.all_day for c in (a, b) for t in (c.start, c.end)):
        return True
    return times(a) == times(b)


def _canonical_rule(line: str) -> str:
    name, sep, value = line.strip().partition(":")
    if name.upper() != "RRULE" or not sep:
        return line.strip()
    return "RRULE:" + ";".join(sorted(value.upper().split(";")))


def content_hash(content: Content) -> str:
    raw = json.dumps(_canonical(content), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def render(mode: str, content: Content) -> Content:
    """What a mirror should contain for a route's mode."""
    if mode == "full":
        return content
    if mode != "busy":
        raise ValueError(f"unknown mode {mode!r}")
    return replace(
        content,
        title="Busy",
        description="",
        location="",
        overrides=tuple(
            replace(o, content=render(mode, o.content) if o.content else None)
            for o in content.overrides
        ),
    )


def ends_before(content: Content, cutoff: datetime) -> bool:
    """True only if every occurrence is certainly over by `cutoff` (an aware datetime)."""
    try:
        if content.end.instant() > cutoff:
            return False
        if any(o.content and not ends_before(o.content, cutoff) for o in content.overrides):
            return False
        if not content.recurrence:
            return True
        if any(not r.upper().startswith("RRULE") for r in content.recurrence):
            return False
        length = content.end.local() - content.start.local()
        # Compare in naive UTC-ish time with a day of slack: being generous here is harmless.
        limit = cutoff.astimezone(UTC).replace(tzinfo=None) - length - timedelta(days=1)
        rules = "\n".join(content.recurrence)
        rule = rrulestr(rules, dtstart=content.start.local(), ignoretz=True)
        return rule.after(limit) is None
    except (ValueError, KeyError, OSError):
        return False  # cannot tell, so keep it in scope


@dataclass(frozen=True)
class Marker:
    """Written on every mirror so it is recognizable without the ledger."""

    origin: Key
    target: str
    mirror_id: str
    generation: int = 0

    def belongs_to(self, key: Key) -> bool:
        """False if a person copied or moved the mirror, carrying the marker along with it."""
        return self.target == key.cal and self.mirror_id == key.id

    def to_json(self) -> list:
        return [*self.origin, self.target, self.mirror_id, self.generation]

    @classmethod
    def from_json(cls, data: list) -> Marker:
        return cls(Key(data[0], data[1]), data[2], data[3], data[4])


@dataclass(frozen=True)
class RemoteEvent:
    """An event as last seen on a provider. `deleted` keeps the last known content."""

    id: str
    uid: str
    etag: str
    updated: datetime
    content: Content
    other_attendees: bool = False
    marker: Marker | None = None
    deleted: bool = False


def derived_id(*parts: object) -> str:
    """Short deterministic id using only 0-9a-f, valid for both Google ids and iCloud UIDs."""
    raw = json.dumps([str(p) for p in parts])
    return "c5" + hashlib.sha256(raw.encode()).hexdigest()[:30]


def mirror_id(origin: Key, target: str, generation: int) -> str:
    return derived_id("mirror", *origin, target, generation)

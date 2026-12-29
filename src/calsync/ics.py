"""Reading and writing iCalendar text."""

from __future__ import annotations

import base64
import json
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import icalendar

from .model import Content, EventTime, Marker, Override
from .providers.base import Unreadable

MARKER_PROPERTY = "X-CALSYNC"


def zone_name(name: str | None) -> str | None:
    """A zone name Python knows, with the spellings of UTC folded together."""
    if not name:
        return None
    if name.upper() in ("UTC", "ETC/UTC", "GMT", "Z"):
        return "UTC"
    try:
        return ZoneInfo(name).key
    except (ValueError, OSError, KeyError):
        return None


def in_zone(moment: datetime, zone: str) -> EventTime:
    return EventTime(moment.astimezone(ZoneInfo(zone)).replace(tzinfo=None), zone)


def align(time: EventTime, start: EventTime) -> EventTime:
    """Express an occurrence's id the way its series does, so both providers' ids compare equal."""
    if start.all_day:
        return EventTime(time.local().date())
    if time.all_day:
        return EventTime(datetime.combine(time.value, start.value.time()), start.tz)
    if time.tz and start.tz and time.tz != start.tz:
        return in_zone(time.instant(), start.tz)
    return EventTime(time.value, start.tz)


def split_recurrence(
    lines: Iterable[str], start: EventTime
) -> tuple[tuple[str, ...], list[Override]]:
    """Separate rules from EXDATEs, which become cancelled occurrences."""
    rules: list[str] = []
    cancelled: list[Override] = []
    for line in lines:
        head, _, value = line.partition(":")
        name, *params = head.split(";")
        if name.upper() != "EXDATE":
            rules.append(line)
            continue
        tzid = next((p[5:].strip('"') for p in params if p.upper().startswith("TZID=")), None)
        for text in value.split(","):
            cancelled.append(Override(align(_exdate(text.strip(), tzid, start), start)))
    return tuple(rules), cancelled


def _exdate(text: str, tzid: str | None, start: EventTime) -> EventTime:
    try:
        if "T" not in text:
            return EventTime(datetime.strptime(text, "%Y%m%d").date())
        moment = datetime.strptime(text.rstrip("Z"), "%Y%m%dT%H%M%S")
    except ValueError as e:
        raise Unreadable("bad EXDATE") from e
    if text.endswith("Z"):
        return EventTime(moment, "UTC")
    zone = zone_name(tzid) if tzid else start.tz
    if tzid and zone is None:
        raise Unreadable("EXDATE in an unknown time zone")
    return EventTime(moment, zone)


def merge_overrides(changed: list[Override], cancelled: list[Override]) -> tuple[Override, ...]:
    merged = {o.recurrence_id: o for o in [*changed, *cancelled]}
    return tuple(merged.values())


# --- reading ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Parsed:
    uid: str
    content: Content
    updated: datetime
    protected: bool  # has other attendees, or someone else organizes it
    marker: Marker | None


def parse(text: str, my_addresses: Collection[str] = ()) -> Parsed | None:
    """Read one event with all its changed occurrences. None if the event is cancelled."""
    try:
        return _parse(text, {a.casefold() for a in my_addresses})
    except Unreadable:
        raise
    except Exception as e:  # malformed input can fail anywhere inside the library
        raise Unreadable(f"could not parse ({type(e).__name__})") from e


def _parse(text: str, mine: set[str]) -> Parsed | None:
    parts = icalendar.Calendar.from_ical(text).walk("VEVENT")
    masters = [p for p in parts if "RECURRENCE-ID" not in p]
    changed = [p for p in parts if "RECURRENCE-ID" in p]
    if len(masters) > 1 or (not masters and len(changed) != 1):
        raise Unreadable("unexpected event structure")
    # With no master, this is a single occurrence of someone else's series.
    master = masters[0] if masters else changed.pop()
    if _status(master) == "CANCELLED":
        return None

    repeats = any(k in master for k in ("RRULE", "RDATE", "EXRULE"))
    start = _time(master["DTSTART"], repeats)
    rules, cancelled = split_recurrence(_recurrence_lines(master), start)
    overrides = []
    for part in changed:
        rid = align(_time(part["RECURRENCE-ID"], False), start)
        gone = _status(part) == "CANCELLED"
        overrides.append(Override(rid, None if gone else _content(part)))
    raw_marker = master.get(MARKER_PROPERTY)
    return Parsed(
        uid=str(master["UID"]),
        content=_content(master, rules, merge_overrides(overrides, cancelled), repeats),
        updated=max(_updated(p) for p in parts),
        protected=any(_protected(p, mine) for p in parts),
        marker=decode_marker(str(raw_marker)) if raw_marker else None,
    )


def _content(
    part, rules: tuple[str, ...] = (), overrides: tuple[Override, ...] = (), repeats: bool = False
) -> Content:
    start = _time(part["DTSTART"], repeats)
    if "DTEND" in part:
        end = _time(part["DTEND"], repeats)
    else:
        default = timedelta(days=1 if start.all_day else 0)
        length = part["DURATION"].dt if "DURATION" in part else default
        end = EventTime(start.value + length, start.tz)
    if start.all_day and end.value <= start.value:  # some clients write a zero-length day
        end = EventTime(start.value + timedelta(days=1))
    return Content(
        title=str(part.get("SUMMARY", "")),
        start=start,
        end=end,
        description=str(part.get("DESCRIPTION", "")),
        location=str(part.get("LOCATION", "")),
        shows_busy=str(part.get("TRANSP", "OPAQUE")).upper() != "TRANSPARENT",
        recurrence=rules,
        overrides=overrides,
    )


def _time(prop, repeats: bool) -> EventTime:
    value = prop.dt
    if not isinstance(value, datetime):
        return EventTime(value)
    if value.tzinfo is None:
        if "TZID" in prop.params:
            raise Unreadable("unknown time zone")
        return EventTime(value)
    zone = zone_name(getattr(value.tzinfo, "key", None)) or zone_name(prop.params.get("TZID"))
    if zone:
        return EventTime(value.replace(tzinfo=None), zone)
    if value.utcoffset() == timedelta(0) and "TZID" not in prop.params:
        return EventTime(value.replace(tzinfo=None), "UTC")
    if repeats:
        # Converting to UTC would shift later occurrences at the next clock change.
        raise Unreadable("repeating event in a custom time zone")
    return in_zone(value, "UTC")


def _recurrence_lines(part) -> list[str]:
    lines = []
    for name in ("RRULE", "RDATE", "EXRULE", "EXDATE"):
        props = part.get(name, [])
        for prop in props if isinstance(props, list) else [props]:
            params = prop.params.to_ical().decode()
            head = f"{name};{params}" if params else name
            lines.append(f"{head}:{prop.to_ical().decode()}")
    return lines


def _status(part) -> str:
    return str(part.get("STATUS", "")).upper()


def _updated(part) -> datetime:
    for name in ("LAST-MODIFIED", "DTSTAMP"):
        if name in part and isinstance(value := part[name].dt, datetime):
            return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime(1970, 1, 1, tzinfo=UTC)


def _protected(part, mine: set[str]) -> bool:
    people = []
    for name in ("ATTENDEE", "ORGANIZER"):
        value = part.get(name, [])
        people += value if isinstance(value, list) else [value]
    for person in people:
        names = {str(person).casefold(), f"mailto:{person.params.get('EMAIL', '')}".casefold()}
        if not names & mine:
            return True
    return False


# --- markers ---------------------------------------------------------------------------------


def encode_marker(marker: Marker) -> str:
    """Letters, digits, - and _ only, so no server or library has anything to escape."""
    raw = json.dumps(marker.to_json(), separators=(",", ":"), ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_marker(text: str) -> Marker:
    try:
        padded = text.strip() + "=" * (-len(text.strip()) % 4)
        return Marker.from_json(json.loads(base64.urlsafe_b64decode(padded)))
    except (ValueError, IndexError, TypeError, KeyError) as e:
        # Reading it as unmarked would turn a mirror into an origin, so refuse it instead.
        raise Unreadable("damaged calsync marker") from e


# --- writing ---------------------------------------------------------------------------------


def build(events: Iterable[tuple[str, Content, datetime]]) -> str:
    """An .ics file of (uid, content, updated) events. Attendees are never included."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//calsync//EN"]
    for uid, content, updated in events:
        lines += _vevent(uid, content, updated)
        for o in content.overrides:
            if o.content:
                lines += _vevent(uid, o.content, updated, o.recurrence_id)
    lines.append("END:VCALENDAR")
    calendar = icalendar.Calendar.from_ical("\r\n".join(lines) + "\r\n")
    calendar.add_missing_timezones()
    return calendar.to_ical().decode()


def _vevent(
    uid: str, content: Content, updated: datetime, recurrence_id: EventTime | None = None
) -> list[str]:
    lines = [
        "BEGIN:VEVENT",
        f"UID:{_escape(uid)}",
        f"DTSTAMP:{updated.astimezone(UTC):%Y%m%dT%H%M%SZ}",
        _time_line("DTSTART", content.start),
        _time_line("DTEND", content.end),
        f"SUMMARY:{_escape(content.title)}",
        f"TRANSP:{'OPAQUE' if content.shows_busy else 'TRANSPARENT'}",
    ]
    if recurrence_id:
        lines.append(_time_line("RECURRENCE-ID", recurrence_id))
    if content.description:
        lines.append(f"DESCRIPTION:{_escape(content.description)}")
    if content.location:
        lines.append(f"LOCATION:{_escape(content.location)}")
    lines += content.recurrence
    lines += [_time_line("EXDATE", o.recurrence_id) for o in content.overrides if not o.content]
    return [*lines, "END:VEVENT"]


def exdate_line(when: EventTime) -> str:
    return _time_line("EXDATE", when)


def _time_line(name: str, time: EventTime) -> str:
    if time.all_day:
        return f"{name};VALUE=DATE:{date.strftime(time.value, '%Y%m%d')}"
    stamp = time.value.strftime("%Y%m%dT%H%M%S")
    if time.tz == "UTC":
        return f"{name}:{stamp}Z"
    return f"{name};TZID={time.tz}:{stamp}" if time.tz else f"{name}:{stamp}"


def _escape(text: str) -> str:
    text = text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return text.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")


MANAGED = (
    "SUMMARY", "DESCRIPTION", "LOCATION", "TRANSP", "DTSTART", "DTEND", "DURATION",
    "RRULE", "RDATE", "EXRULE", "EXDATE", "RECURRENCE-ID",
)  # fmt: skip


def new_resource(uid: str, content: Content, marker: Marker | None, now: datetime) -> str:
    calendar = icalendar.Calendar.from_ical(build([(uid, content, now)]))
    if marker:
        for part in calendar.walk("VEVENT"):
            part.add(MARKER_PROPERTY, encode_marker(marker))
    return calendar.to_ical().decode()


def edit_resource(text: str, content: Content, marker: Marker | None, now: datetime) -> str:
    """Apply `content` to an existing event, keeping alarms, links and anything else it holds."""
    calendar = icalendar.Calendar.from_ical(text)
    old = {_slot(p): p for p in calendar.walk("VEVENT")}
    uid = str(next(iter(old.values()))["UID"])
    fresh = icalendar.Calendar.from_ical(build([(uid, content, now)]))
    keep = []
    for new in fresh.walk("VEVENT"):
        part = old.get(_slot(new), new)
        if part is not new:
            moved = str(part.get("LOCATION", "")) != str(new.get("LOCATION", ""))
            described = str(part.get("DESCRIPTION", "")) != str(new.get("DESCRIPTION", ""))
            for name in MANAGED:
                part.pop(name, None)
                if name in new:
                    part[name] = new[name]
            if moved:  # Apple's map pin for the old place
                part.pop("X-APPLE-STRUCTURED-LOCATION", None)
            if described:
                part.pop("X-ALT-DESC", None)
            part["DTSTAMP"] = new["DTSTAMP"]
            sequence = int(part.pop("SEQUENCE", 0))
            part.add("SEQUENCE", sequence + 1)
        part.pop("LAST-MODIFIED", None)
        part.add("LAST-MODIFIED", now.astimezone(UTC).replace(microsecond=0))
        if marker:
            part.pop(MARKER_PROPERTY, None)
            part.add(MARKER_PROPERTY, encode_marker(marker))
        keep.append(part)
    others = [c for c in calendar.subcomponents if c.name != "VEVENT"]
    calendar.subcomponents = [*others, *keep]
    calendar.add_missing_timezones()
    return calendar.to_ical().decode()


def _slot(part) -> datetime | date | None:
    """Which occurrence a component describes: None for the series itself."""
    if "RECURRENCE-ID" not in part:
        return None
    value = part["RECURRENCE-ID"].dt
    if isinstance(value, datetime) and value.tzinfo:
        return value.astimezone(UTC)
    return value


def merge_raw(resources: Iterable[str]) -> str:
    """Join separate .ics files as text, so even an event we cannot parse is backed up intact."""
    zones: dict[str, None] = {}
    events: list[str] = []
    for text in resources:
        for kind, block in _blocks(text):
            if kind == "VTIMEZONE":
                zones[block] = None
            else:
                events.append(block)
    head = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//calsync backup//EN"]
    return "\r\n".join([*head, *zones, *events, "END:VCALENDAR", ""])


def split_raw(text: str) -> list[tuple[str, str]]:
    """Undo `merge_raw`: one (uid, .ics text) for each event, with its changed occurrences."""
    zones: dict[str, str] = {}
    events: dict[str, list[str]] = {}
    for kind, block in _blocks(text):
        if kind == "VTIMEZONE":
            zones.setdefault(_field(block, "TZID"), block)
        elif kind == "VEVENT":
            events.setdefault(_field(block, "UID"), []).append(block)
    out = []
    for uid, blocks in events.items():
        body = "\r\n".join(blocks)
        plain = body.replace("\r\n ", "").replace('"', "")
        used = [
            z for name, z in zones.items() if f"TZID={name}:" in plain or f"TZID={name};" in plain
        ]
        head = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//calsync backup//EN"]
        out.append((uid, "\r\n".join([*head, *used, body, "END:VCALENDAR", ""])))
    return out


def _blocks(text: str) -> Iterator[tuple[str, str]]:
    """The top-level components of a calendar, as text."""
    kind, block = "", []
    for line in text.replace("\r\n", "\n").split("\n"):
        if not kind and line.startswith("BEGIN:") and line != "BEGIN:VCALENDAR":
            kind, block = line[6:], []
        if kind:
            block.append(line)
        if kind and line == f"END:{kind}":
            yield kind, "\r\n".join(block)
            kind = ""


def _field(block: str, name: str) -> str:
    for line in block.replace("\r\n ", "").split("\r\n"):
        head, _, value = line.partition(":")
        if head.split(";")[0].upper() == name:
            return value
    return ""


def restored_resource(text: str, new_uid: str) -> str:
    """A saved event without its guests, so that putting it back cannot email anyone."""
    calendar = icalendar.Calendar.from_ical(text)
    parts = calendar.walk("VEVENT")
    had_people = any(name in part for part in parts for name in ("ATTENDEE", "ORGANIZER"))
    for part in parts:
        for name in ("ATTENDEE", "ORGANIZER", MARKER_PROPERTY):
            part.pop(name, None)
        if had_people:  # no longer the invitation it was, so it must not pass for it
            part["UID"] = icalendar.vText(new_uid)
    return calendar.to_ical().decode()

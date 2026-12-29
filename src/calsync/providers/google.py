"""Google Calendar over the REST API.

Google stores a series and each of its changed occurrences separately, so writing a series can
take several requests. The engine records its intent first and repeats an interrupted write.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, date, datetime
from urllib.parse import quote

from google.auth.exceptions import GoogleAuthError, RefreshError, TransportError

from ..ics import (
    align,
    build,
    decode_marker,
    encode_marker,
    exdate_line,
    in_zone,
    merge_overrides,
    split_recurrence,
    zone_name,
)
from ..model import (
    Content,
    EventTime,
    Marker,
    Override,
    RemoteEvent,
    content_hash,
    occurrence,
)
from .base import (
    AlreadyExists,
    AuthError,
    CalendarInfo,
    Changes,
    EtagMismatch,
    NotFound,
    ProviderError,
    Rejected,
    Saved,
    TokenInvalid,
    Unreadable,
)
from .http import Http

API = "https://www.googleapis.com/calendar/v3"
_AUTH = "https://www.googleapis.com/auth/calendar"
# The everyday sign-in asks only for read access, so Google itself would reject a write.
SCOPES = [f"{_AUTH}.readonly"]
# The service account that does the syncing: events only, in calendars shared with it.
SERVICE_SCOPES = [f"{_AUTH}.events", f"{_AUTH}.calendars.readonly"]
# One-time setup: create calendars and share them with the service account. Never saved.
SETUP_SCOPES = [f"{_AUTH}.calendars", f"{_AUTH}.acls", f"{_AUTH}.calendarlist.readonly"]
QUIET = {"sendUpdates": "none"}  # Google's default would email some guests
MARKER_KEY = "calsync"
SETTLE = (0.5, 1, 2, 4)  # seconds to wait for Google to show what was just written
CALENDAR_TAG = "calsync:"  # in the description of calendars calsync created
RESTORED = ("reminders", "colorId", "visibility")  # kept in addition to `Content`
IGNORED_TYPES = {"birthday", "workingLocation"}  # Google-only entries, not real events


class GoogleProvider:
    def __init__(self, session, write: bool = False, service: bool = False, **http_options):
        methods = {"GET", "POST", "PATCH", "DELETE"} if write else {"GET"}
        self.http = Http(session, "Google", "googleapis.com", frozenset(methods), **http_options)
        self.service = service
        self._zones: dict[str, str] = {}

    # --- Provider interface ------------------------------------------------------------------

    def list_calendars(self) -> list[CalendarInfo]:
        if self.service:
            return []  # it has no calendar list; google-setup records the ids instead
        out = []
        for page in self._pages("/users/me/calendarList", {"maxResults": 250}):
            for item in page.get("items", []):
                managed = None
                for line in item.get("description", "").splitlines():
                    if line.startswith(CALENDAR_TAG):
                        managed = line.removeprefix(CALENDAR_TAG).strip()
                out.append(
                    CalendarInfo(
                        id=item["id"],
                        title=item.get("summaryOverride") or item.get("summary", ""),
                        managed_as=managed,
                        writable=item.get("accessRole") in ("owner", "writer"),
                    )
                )
        return out

    def fetch(self, cal_id: str, token: str | None, known: dict[str, str]) -> Changes:
        items, zone, next_token = self._list(cal_id, {"syncToken": token} if token else {})
        if token is None:
            events, unreadable = _assemble(items, zone)
            return Changes(events, [], next_token, full=True, unreadable=unreadable)

        # An incremental result may hold just one changed occurrence, so re-read whole series.
        gone: list[str] = []
        singles: list[dict] = []
        loose: dict[str, list[dict]] = defaultdict(list)
        series: dict[str, None] = {}
        for item in items:
            if master := item.get("recurringEventId"):
                series[master] = None
                loose[master].append(item)
            elif item["status"] == "cancelled":
                gone.append(item["id"])
            elif item.get("recurrence"):
                series[item["id"]] = None
            else:
                singles.append(item)
        for master in series:
            if master in gone:
                continue
            reported = [*loose[master], *(i for i in items if i["id"] == master)]
            try:
                singles += _newest([*self._series(cal_id, master), *reported])
            except NotFound:
                if len(reported) > len(loose[master]):
                    # Google has just reported this series, so it cannot really be missing.
                    raise ProviderError("Google: still catching up on a change") from None
                # We were invited to individual occurrences only; each stands alone.
                singles += [i for i in loose[master] if i["status"] != "cancelled"]
                gone += [i["id"] for i in loose[master] if i["status"] == "cancelled"]
        events, unreadable = _assemble(singles, zone)
        return Changes(events, gone, next_token, unreadable=unreadable)

    def get(self, cal_id: str, event_id: str) -> RemoteEvent:
        items = self._series(cal_id, event_id)
        return _convert(items[0], items[1:], self._zone(cal_id))

    def title(self, cal_id: str) -> str:
        return self._get(f"/calendars/{_q(cal_id)}").get("summary", "")

    # --- writing -----------------------------------------------------------------------------

    def create_calendar(self, title: str, managed_as: str) -> str:
        if self.service:
            raise Rejected("Google: this calendar does not exist yet; run: calsync google-setup")
        body = {"summary": title, "description": f"{CALENDAR_TAG}{managed_as}"}
        return self._send("POST", "/calendars", body)["id"]

    def share(self, cal_id: str, email: str) -> None:
        """Let the service account edit events. Google would send an email unless told not to."""
        body = {"role": "writer", "scope": {"type": "user", "value": email}}
        self._send("POST", f"/calendars/{_q(cal_id)}/acl", body, {"sendNotifications": "false"})

    def create(
        self,
        cal_id: str,
        event_id: str,
        content: Content,
        marker: Marker | None,
        extra: dict | None = None,
    ) -> RemoteEvent:
        zone = self._zone(cal_id)
        body = {
            **(extra or {}),
            "id": event_id,
            **_body(content, zone, marker),
            **_repeats(content, [], zone),
        }
        if not content.recurrence:
            del body["recurrence"]
        item = self._send("POST", f"/calendars/{_q(cal_id)}/events", body, QUIET)
        return self._after_first_step(cal_id, item, [], content, zone)

    def update(
        self, cal_id: str, event_id: str, content: Content, marker: Marker | None, etag: str
    ) -> RemoteEvent:
        zone = self._zone(cal_id)
        items = self._unchanged(cal_id, event_id, etag, zone)
        body = {**_body(content, zone, marker), **_repeats(content, items[1:], zone)}
        if not content.recurrence and not items[0].get("recurrence"):
            del body["recurrence"]
        path = f"/calendars/{_q(cal_id)}/events/{_q(event_id)}"
        item = self._send("PATCH", path, body, QUIET, items[0]["etag"])
        return self._after_first_step(cal_id, item, items[1:], content, zone)

    def delete(self, cal_id: str, event_id: str, etag: str) -> None:
        items = self._unchanged(cal_id, event_id, etag, self._zone(cal_id))
        path = f"/calendars/{_q(cal_id)}/events/{_q(event_id)}"
        self._send("DELETE", path, None, QUIET, items[0]["etag"])

    def _unchanged(self, cal_id: str, event_id: str, etag: str, zone: str) -> list[dict]:
        """Re-read the event, including its occurrences, which have etags of their own."""
        items = self._series(cal_id, event_id)
        if _convert(items[0], items[1:], zone).etag != etag:
            raise EtagMismatch("Google: the event changed")
        return items

    def _after_first_step(
        self, cal_id: str, item: dict, held: list[dict], content: Content, zone: str
    ) -> RemoteEvent:
        """Write any changed occurrences. The result is built from Google's own replies.

        Reading the event back instead is unreliable: for a moment after a write, Google
        sometimes answers with the old version, or says the event does not exist.
        """
        occurrences: dict[str, dict] = {}
        try:
            if held:
                held = self._settled_series(cal_id, item)[1:]
            if content.recurrence:
                occurrences = {o["id"]: o for o in held}
                self._write_occurrences(cal_id, item["id"], occurrences, content, zone)
            return _convert(item, list(occurrences.values()), zone)
        except AuthError:
            raise
        except ProviderError as e:
            # The series itself is already written, so never report this as "nothing changed".
            raise ProviderError(f"Google: a write was only partly finished ({e})") from e

    def _settled_series(self, cal_id: str, written: dict) -> list[dict]:
        """Read a series, waiting until Google shows the version just written."""
        for wait in SETTLE:
            try:
                items = self._series(cal_id, written["id"])
                if _stamp(items[0]) >= _stamp(written):
                    return items
            except NotFound:
                pass
            self.http.sleep(wait)
        raise ProviderError("Google: still showing an old version")

    def _write_occurrences(
        self, cal_id: str, event_id: str, held: dict[str, dict], content: Content, zone: str
    ) -> None:
        """Bring each occurrence in line, keeping `held` up to date with Google's replies."""
        start = _with_zone(content.start, zone)
        existing = {align(_time(i["originalStartTime"], zone), start): i for i in held.values()}
        wanted = {align(_with_zone(o.recurrence_id, zone), start): o for o in content.overrides}
        for when in dict.fromkeys([*wanted, *existing]):
            item = existing.get(when)
            override = wanted.get(when)
            if override and override.content is None:
                if item and item["status"] != "cancelled":
                    self._send("DELETE", self._occurrence_path(cal_id, item["id"]), None, QUIET)
                    held[item["id"]] = {**item, "status": "cancelled"}
                continue  # with no existing exception, the EXDATE already removed it
            target = override.content if override else occurrence(content, when)
            if item is None:
                item = self._find_occurrence(cal_id, event_id, when)
                if item is None:
                    continue  # not part of the series; the engine reports the difference
            elif item["status"] != "cancelled" and content_hash(
                _content(item, zone)
            ) == content_hash(target):
                continue
            body = {**_body(target, zone, None), "status": "confirmed"}
            path = self._occurrence_path(cal_id, item["id"])
            held[item["id"]] = {**item, **self._send("PATCH", path, body, QUIET)}

    def _occurrence_path(self, cal_id: str, instance_id: str) -> str:
        return f"/calendars/{_q(cal_id)}/events/{_q(instance_id)}"

    def _find_occurrence(self, cal_id: str, event_id: str, when: EventTime) -> dict | None:
        original = when.value.isoformat() if when.all_day else when.instant().isoformat()
        path = f"/calendars/{_q(cal_id)}/events/{_q(event_id)}/instances"
        for wait in SETTLE:
            try:
                found = self._get(path, {"originalStart": original, "showDeleted": "true"})
                return next(iter(found.get("items", [])), None)
            except NotFound:  # the series was written a moment ago
                self.http.sleep(wait)
        raise ProviderError("Google: a new series is not available yet")

    def export(self, cal_id: str) -> dict[str, str]:
        """The raw API data (complete), and an .ics that can be imported anywhere."""
        items, zone, _ = self._list(cal_id, {})
        events, _ = _assemble(items, zone)
        return {
            "json": json.dumps({"timeZone": zone, "items": items}, indent=1, ensure_ascii=False),
            "ics": build((e.uid, e.content, e.updated) for e in events),
        }

    def saved(self, files: dict[str, str]) -> tuple[list[Saved], list[str]]:
        data = json.loads(files["json"])
        raw = {item["id"]: item for item in data["items"]}
        events, unreadable = _assemble(data["items"], data["timeZone"])
        return [Saved(e, raw[e.id]) for e in events], unreadable

    def restore(self, cal_id: str, event_id: str, saved: Saved) -> RemoteEvent:
        extra = {k: saved.raw[k] for k in RESTORED if k in saved.raw}
        return self.create(cal_id, event_id, saved.event.content, None, extra)

    # --- requests ----------------------------------------------------------------------------

    def _call(self, method: str, path: str, **kwargs):
        try:
            return self.http.request(method, API + path, **kwargs)
        except TransportError as e:
            raise ProviderError("Google: could not connect to renew the sign-in") from e
        except (RefreshError, GoogleAuthError) as e:
            raise AuthError("Google: sign-in expired or was revoked") from e

    def _send(
        self,
        method: str,
        path: str,
        body: dict | None,
        params: dict | None = None,
        etag: str | None = None,
    ) -> dict:
        headers = {"If-Match": etag} if etag else {}
        response = self._call(method, path, json=body, params=params, headers=headers)
        status = response.status_code
        if status == 409:
            raise AlreadyExists("Google: the id is already in use")
        if status == 412:
            raise EtagMismatch("Google: the event changed")
        if status in (404, 410):
            raise NotFound("Google: not found")
        if status == 204:
            return {}
        if status != 200:
            raise Rejected(f"Google: refused a write ({status})")
        return response.json()

    def _zone(self, cal_id: str) -> str:
        if cal_id not in self._zones:
            self._zones[cal_id] = self._get(f"/calendars/{_q(cal_id)}")["timeZone"]
        return self._zones[cal_id]

    def _get(self, path: str, params: dict | None = None) -> dict:
        response = self._call("GET", path, params=params)
        if response.status_code == 410 and params and "syncToken" in params:
            raise TokenInvalid("Google: sync token expired")
        if response.status_code in (404, 410):
            raise NotFound("Google: not found")
        if response.status_code != 200:
            raise ProviderError(f"Google: returned {response.status_code}")
        return response.json()

    def _pages(self, path: str, params: dict):
        page = self._get(path, params)
        yield page
        while token := page.get("nextPageToken"):
            page = self._get(path, {**params, "pageToken": token})
            yield page

    def _list(self, cal_id: str, params: dict) -> tuple[list[dict], str, str | None]:
        items: list[dict] = []
        page: dict = {}
        for page in self._pages(f"/calendars/{_q(cal_id)}/events", {"maxResults": 2500, **params}):
            items += page.get("items", [])
        return items, page.get("timeZone", "UTC"), page.get("nextSyncToken")

    def _series(self, cal_id: str, event_id: str) -> list[dict]:
        """An event followed by its changed and cancelled occurrences."""
        master = self._get(f"/calendars/{_q(cal_id)}/events/{_q(event_id)}")
        if master["status"] == "cancelled":
            raise NotFound("Google: deleted")
        if not master.get("recurrence"):
            return [master]
        items, _, _ = self._list(cal_id, {"iCalUID": master["iCalUID"]})
        return [master] + [i for i in items if i.get("recurringEventId") == event_id]


def _q(text: str) -> str:
    return quote(text, safe="")


def _newest(items: list[dict]) -> list[dict]:
    """One of each event, preferring the later version when two answers disagree."""
    best: dict[str, dict] = {}
    for item in items:
        old = best.get(item["id"])
        if old is None or _stamp(item) > _stamp(old):
            best[item["id"]] = item
    return list(best.values())


def _assemble(items: list[dict], zone: str) -> tuple[list[RemoteEvent], list[str]]:
    """Attach changed occurrences to their series and convert everything."""
    masters = {i["id"]: i for i in items if not i.get("recurringEventId")}
    changed: dict[str, list[dict]] = defaultdict(list)
    standalone = []
    for item in items:
        if master := item.get("recurringEventId"):
            if master in masters:
                changed[master].append(item)
            elif item["status"] != "cancelled":
                standalone.append(item)
    events, unreadable = [], []
    for item in [*masters.values(), *standalone]:
        if item["status"] == "cancelled" or item.get("eventType") in IGNORED_TYPES:
            continue
        try:
            events.append(_convert(item, changed[item["id"]], zone))
        except Unreadable:
            unreadable.append(item["id"])
    return events, unreadable


def _convert(item: dict, occurrences: list[dict], zone: str) -> RemoteEvent:
    try:
        start = _time(item["start"], zone)
        rules, cancelled = split_recurrence(item.get("recurrence", []), start)
        changed = [
            Override(
                align(_time(o["originalStartTime"], zone), start),
                None if o["status"] == "cancelled" else _content(o, zone),
            )
            for o in occurrences
        ]
        parts = [item, *occurrences]
        raw = item.get("extendedProperties", {}).get("private", {}).get(MARKER_KEY)
        return RemoteEvent(
            id=item["id"],
            uid=item["iCalUID"],
            # The series' own etag comes first; the rest reveal changes to single occurrences.
            etag="\n".join([item["etag"], *sorted(o.get("etag", "") for o in occurrences)]),
            updated=max(_stamp(p) for p in parts),
            content=_content(item, zone, rules, merge_overrides(changed, cancelled)),
            other_attendees=any(_protected(p) for p in parts if p["status"] != "cancelled"),
            marker=decode_marker(raw) if raw else None,
        )
    except (KeyError, ValueError, TypeError) as e:
        raise Unreadable(f"could not parse ({type(e).__name__})") from e


def _content(item: dict, zone: str, rules: tuple = (), overrides: tuple = ()) -> Content:
    return Content(
        title=item.get("summary", ""),
        start=_time(item["start"], zone),
        end=_time(item["end"], zone),
        description=item.get("description", ""),
        location=item.get("location", ""),
        shows_busy=item.get("transparency") != "transparent",
        recurrence=rules,
        overrides=overrides,
    )


def _time(value: dict, calendar_zone: str) -> EventTime:
    if "date" in value:
        return EventTime(date.fromisoformat(value["date"]))
    moment = datetime.fromisoformat(value["dateTime"])
    zone = zone_name(value.get("timeZone")) or zone_name(calendar_zone) or "UTC"
    if moment.tzinfo is None:
        return EventTime(moment, zone)
    return in_zone(moment, zone)


def _stamp(item: dict) -> datetime:
    if text := item.get("updated"):
        return datetime.fromisoformat(text).astimezone(UTC)
    return datetime(1970, 1, 1, tzinfo=UTC)


def _protected(item: dict) -> bool:
    organizer = item.get("organizer")
    return (
        any(not a.get("self") for a in item.get("attendees", []))
        or item.get("attendeesOmitted", False)
        or (organizer is not None and not organizer.get("self"))
    )


def _with_zone(time: EventTime, zone: str) -> EventTime:
    """Google has no floating times, so those take the calendar's own zone."""
    return time if time.all_day or time.tz else EventTime(time.value, zone_name(zone) or "UTC")


def _time_body(time: EventTime, zone: str) -> dict:
    # The unused fields are cleared, so an event can change between all-day and timed.
    if time.all_day:
        return {"date": time.value.isoformat(), "dateTime": None, "timeZone": None}
    time = _with_zone(time, zone)
    return {"dateTime": time.value.isoformat(), "timeZone": time.tz, "date": None}


def _body(content: Content, zone: str, marker: Marker | None) -> dict:
    body = {
        "summary": content.title,
        "description": content.description,
        "location": content.location,
        "transparency": "opaque" if content.shows_busy else "transparent",
        "start": _time_body(content.start, zone),
        "end": _time_body(content.end, zone),
    }
    if marker:
        body["extendedProperties"] = {"private": {MARKER_KEY: encode_marker(marker)}}
    return body


def _repeats(content: Content, occurrences: list[dict], zone: str) -> dict:
    """The rules, with EXDATEs for cancelled occurrences Google holds no exception for."""
    start = _with_zone(content.start, zone)
    held = {align(_time(o["originalStartTime"], zone), start) for o in occurrences}
    lines = list(content.recurrence)
    for o in content.overrides:
        when = align(_with_zone(o.recurrence_id, zone), start)
        if o.content is None and when not in held:
            lines.append(exdate_line(when))
    return {"recurrence": lines}

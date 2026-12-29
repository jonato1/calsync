"""iCloud over CalDAV.

Changes are found by comparing ETags, which needs no trust in iCloud's sync tokens.
An event's id is its file name on the server without `.ics`, which is not always its UID.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from urllib.parse import quote, unquote, urljoin, urlsplit
from xml.sax.saxutils import escape

import requests

from ..ics import edit_resource, merge_raw, new_resource, parse, restored_resource, split_raw
from ..model import Content, Marker, RemoteEvent
from .base import (
    AlreadyExists,
    CalendarInfo,
    Changes,
    EtagMismatch,
    NotFound,
    ProviderError,
    Rejected,
    Saved,
    Unreadable,
)
from .http import Http

ROOT = "https://caldav.icloud.com/"
BATCH = 50
NS = 'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'
D = "{DAV:}"
C = "{urn:ietf:params:xml:ns:caldav}"


class ICloudProvider:
    def __init__(
        self, username: str, password: str, session=None, write: bool = False, **http_options
    ):
        session = session or requests.Session()
        session.auth = (username, password)
        session.trust_env = False  # a ~/.netrc entry must not replace these credentials
        methods = {"GET", "PROPFIND", "REPORT"} | ({"PUT", "DELETE"} if write else set())
        self.http = Http(session, "iCloud", "icloud.com", frozenset(methods), **http_options)
        self._home: str | None = None
        self._titles: dict[str, str] | None = None
        self._addresses: set[str] = {f"mailto:{username}"}

    # --- Provider interface ------------------------------------------------------------------

    def list_calendars(self) -> list[CalendarInfo]:
        props = (
            "<d:displayname/><d:resourcetype/><d:current-user-privilege-set/>"
            "<c:supported-calendar-component-set/>"
        )
        out = []
        for href, prop, _ in self._propfind(self._home_url(), props, depth=1):
            if prop.find(f"{D}resourcetype/{C}calendar") is None:
                continue
            kinds = {c.get("name") for c in prop.iter(f"{C}comp")}
            if kinds and "VEVENT" not in kinds:
                continue  # a reminders list
            rights = {e.tag for p in prop.iter(f"{D}privilege") for e in p}
            wanted = {f"{D}write", f"{D}write-content", f"{D}bind", f"{D}all"}
            out.append(
                CalendarInfo(
                    id=_name(href),
                    title=(prop.findtext(f"{D}displayname") or "").strip(),
                    writable=not rights or bool(rights & wanted),
                )
            )
        return out

    def fetch(self, cal_id: str, token: str | None, known: dict[str, str]) -> Changes:
        etags = self._etags(cal_id)
        unchanged = {i for i, etag in etags.items() if known.get(i) == etag}
        events, unreadable, gone = [], [], []
        for event_id, etag, text in self._read(cal_id, [i for i in etags if i not in unchanged]):
            try:
                event = self._event(event_id, etag, text)
            except Unreadable:
                unreadable.append(event_id)
                continue
            if event:
                events.append(event)
            else:
                gone.append(event_id)
        return Changes(
            events, gone, None, full=True, unchanged=frozenset(unchanged), unreadable=unreadable
        )

    def title(self, cal_id: str) -> str:
        if self._titles is None:  # one request answers for every calendar
            self._titles = {info.id: info.title for info in self.list_calendars()}
        if cal_id not in self._titles:
            raise NotFound("iCloud: calendar not found")
        return self._titles[cal_id]

    def get(self, cal_id: str, event_id: str) -> RemoteEvent:
        etag, text = self._text(cal_id, event_id)
        event = self._event(event_id, etag, text)
        if event is None:
            raise NotFound("iCloud: cancelled")
        return event

    def _text(self, cal_id: str, event_id: str) -> tuple[str, str]:
        response = self.http.request("GET", self._url(cal_id, event_id))
        if response.status_code in (404, 410):
            raise NotFound("iCloud: not found")
        if response.status_code != 200:
            raise ProviderError(f"iCloud: returned {response.status_code}")
        return response.headers.get("ETag", ""), response.content.decode("utf-8")

    def export(self, cal_id: str) -> dict[str, str]:
        return {"ics": merge_raw(t for _, _, t in self._read(cal_id, list(self._etags(cal_id))))}

    def saved(self, files: dict[str, str]) -> tuple[list[Saved], list[str]]:
        self._home_url()  # also finds which addresses are this account's own
        events, unreadable = [], []
        for uid, text in split_raw(files["ics"]):
            try:
                event = self._event(uid, "", text)
            except Unreadable:
                unreadable.append(uid)
                continue
            if event:
                events.append(Saved(event, text))
        return events, unreadable

    # --- writing: each event is one file, so every write is all or nothing ---------------------

    def create_calendar(self, title: str, managed_as: str) -> str:
        raise Rejected("iCloud: create the calendar in the Calendar app instead")

    def create(
        self, cal_id: str, event_id: str, content: Content, marker: Marker | None
    ) -> RemoteEvent:
        text = new_resource(event_id, content, marker, datetime.now(UTC))
        self._put(cal_id, event_id, text, {"If-None-Match": "*"}, AlreadyExists)
        return self._read_back(cal_id, event_id)

    def update(
        self, cal_id: str, event_id: str, content: Content, marker: Marker | None, etag: str
    ) -> RemoteEvent:
        current, text = self._text(cal_id, event_id)
        if current != etag:
            raise EtagMismatch("iCloud: the event changed")
        event = self._event(event_id, current, text)
        if event is None or event.other_attendees:
            # iCloud itself emails guests when an invitation changes, so never touch one.
            raise Rejected("iCloud: refused to change an event with other people on it")
        text = edit_resource(text, content, marker, datetime.now(UTC))
        self._put(cal_id, event_id, text, {"If-Match": etag}, EtagMismatch)
        return self._read_back(cal_id, event_id)

    def restore(self, cal_id: str, event_id: str, saved: Saved) -> RemoteEvent:
        text = restored_resource(saved.raw, event_id)
        self._put(cal_id, event_id, text, {"If-None-Match": "*"}, AlreadyExists)
        return self._read_back(cal_id, event_id)

    def delete(self, cal_id: str, event_id: str, etag: str) -> None:
        if self.get(cal_id, event_id).other_attendees:
            raise Rejected("iCloud: refused to delete an event with other people on it")
        url = self._url(cal_id, event_id)
        response = self.http.request("DELETE", url, headers={"If-Match": etag})
        self._check_write(response.status_code, EtagMismatch)

    def _put(
        self,
        cal_id: str,
        event_id: str,
        text: str,
        condition: dict[str, str],
        on_conflict: type[ProviderError],
    ) -> None:
        headers = {"Content-Type": "text/calendar; charset=utf-8", **condition}
        url = self._url(cal_id, event_id)
        response = self.http.request("PUT", url, data=text.encode(), headers=headers)
        self._check_write(response.status_code, on_conflict)

    @staticmethod
    def _check_write(status: int, on_conflict: type[ProviderError]) -> None:
        if status == 412:
            raise on_conflict("iCloud: the event is not in the expected state")
        if status in (404, 410):
            raise NotFound("iCloud: not found")
        if status not in (200, 201, 204):
            raise Rejected(f"iCloud: refused a write ({status})")

    def _read_back(self, cal_id: str, event_id: str) -> RemoteEvent:
        try:
            return self.get(cal_id, event_id)
        except (NotFound, Unreadable) as e:
            raise ProviderError("iCloud: an event could not be read back after writing") from e

    # --- requests ----------------------------------------------------------------------------

    def _event(self, event_id: str, etag: str, text: str) -> RemoteEvent | None:
        parsed = parse(text, self._addresses)
        if parsed is None:
            return None
        return RemoteEvent(
            id=event_id,
            uid=parsed.uid,
            etag=etag,
            updated=parsed.updated,
            content=parsed.content,
            other_attendees=parsed.protected,
            marker=parsed.marker,
        )

    def _home_url(self) -> str:
        if self._home:
            return self._home
        _, prop, base = self._propfind(ROOT, "<d:current-user-principal/>")[0]
        principal = _href(prop.find(f"{D}current-user-principal"), base)
        props = "<c:calendar-home-set/><c:calendar-user-address-set/>"
        _, prop, base = self._propfind(principal, props)[0]
        for href in prop.iterfind(f"{C}calendar-user-address-set/{D}href"):
            self._addresses.add((href.text or "").strip())
        self._home = _href(prop.find(f"{C}calendar-home-set"), base).rstrip("/") + "/"
        return self._home

    def _url(self, cal_id: str, event_id: str | None = None) -> str:
        url = self._home_url() + quote(cal_id, safe="") + "/"
        return url if event_id is None else url + quote(event_id, safe="@") + ".ics"

    def _etags(self, cal_id: str) -> dict[str, str]:
        out = {}
        for href, prop, _ in self._propfind(self._url(cal_id), "<d:getetag/>", depth=1):
            etag = prop.findtext(f"{D}getetag")
            if href.endswith(".ics") and etag:
                out[_name(href).removesuffix(".ics")] = etag
        return out

    def _read(self, cal_id: str, ids: list[str]) -> list[tuple[str, str, str]]:
        """(id, etag, text) of each event. One deleted since it was listed is simply absent."""
        out = []
        url = self._url(cal_id)
        for i in range(0, len(ids), BATCH):
            hrefs = "".join(
                f"<d:href>{escape(urlsplit(self._url(cal_id, e)).path)}</d:href>"
                for e in ids[i : i + BATCH]
            )
            body = (
                f"<c:calendar-multiget {NS}><d:prop><d:getetag/><c:calendar-data/></d:prop>"
                f"{hrefs}</c:calendar-multiget>"
            )
            for href, prop, _ in self._xml("REPORT", url, body, depth=1):
                etag, text = prop.findtext(f"{D}getetag"), prop.findtext(f"{C}calendar-data")
                if etag and text:
                    out.append((_name(href).removesuffix(".ics"), etag, text))
        return out

    def _propfind(self, url: str, props: str, depth: int = 0) -> list[tuple[str, ET.Element, str]]:
        body = f"<d:propfind {NS}><d:prop>{props}</d:prop></d:propfind>"
        return self._xml("PROPFIND", url, body, depth)

    def _xml(
        self, method: str, url: str, body: str, depth: int
    ) -> list[tuple[str, ET.Element, str]]:
        """(href, successful properties, URL answered) for each resource in a 207 response."""
        response = self.http.request(
            method,
            url,
            data=('<?xml version="1.0" encoding="utf-8"?>' + body).encode(),
            headers={"Depth": str(depth), "Content-Type": "application/xml; charset=utf-8"},
        )
        if response.status_code == 404:
            raise NotFound("iCloud: not found")
        if response.status_code != 207:
            raise ProviderError(f"iCloud: returned {response.status_code}")
        try:
            root = ET.fromstring(response.content)
        except ET.ParseError as e:
            raise ProviderError("iCloud: sent a malformed response") from e
        out = []
        for item in root.iterfind(f"{D}response"):
            merged = ET.Element("prop")
            for stat in item.iterfind(f"{D}propstat"):
                if " 200" in (stat.findtext(f"{D}status") or ""):
                    merged.extend(stat.find(f"{D}prop"))
            out.append((item.findtext(f"{D}href") or "", merged, response.url or url))
        if not out:
            raise ProviderError("iCloud: sent an empty response")
        return out


def _name(href: str) -> str:
    """The last part of a path, decoded."""
    return unquote(urlsplit(href).path.rstrip("/").rsplit("/", 1)[-1])


def _href(element: ET.Element | None, base: str) -> str:
    text = element.findtext(f"{D}href") if element is not None else None
    if not text:
        raise ProviderError("iCloud: did not say where the calendars are")
    return urljoin(base, text.strip())

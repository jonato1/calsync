"""Simulated Google and iCloud servers, used in place of a requests.Session."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from urllib.parse import quote, unquote, urlsplit
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import requests

HOME = "https://p42-caldav.icloud.com/99/calendars/"


def respond(status=200, body="", headers=None, url="") -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    r.headers.update(headers or {})
    r.url = url
    return r


class Server:
    def __init__(self):
        self.requests: list[tuple[str, str]] = []
        self.failures: list = []  # responses or exceptions to give before working normally
        self.auth = None

    def request(self, method, url, **kwargs):
        assert kwargs["allow_redirects"] is False and kwargs["timeout"]
        self.requests.append((method, url))
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        response = self.handle(method, url, kwargs)
        response.url = url
        return response


class GoogleServer(Server):
    def __init__(self):
        super().__init__()
        self.calendars = [
            {"id": "me@gmail.com", "summary": "Me", "accessRole": "owner"},
            {"id": "hol", "summary": "Holidays", "accessRole": "reader"},
        ]
        self.items: list[dict] = []
        self.log: list[str] = []
        self.valid_tokens = True
        self.shared: list[tuple] = []
        self.id = "me@gmail.com"
        self.page_size = 2

    def put(self, id_, **fields):
        item = {
            "id": id_,
            "status": "confirmed",
            "iCalUID": f"{id_}@google.com",
            "etag": f'"{len(self.log)}"',
            "updated": f"2027-01-01T00:{len(self.log) // 60:02}:{len(self.log) % 60:02}.000Z",
            "organizer": {"email": "me@gmail.com", "self": True},
            **fields,
        }
        self.items = [i for i in self.items if i["id"] != id_] + [item]
        self.log.append(id_)
        return item

    def handle(self, method, url, kwargs):
        path = [unquote(p) for p in urlsplit(url).path.split("/")[3:]]
        params = kwargs.get("params") or {}
        if path == ["users", "me", "calendarList"]:
            return respond(body={"items": self.calendars})
        assert path[0] == "calendars"
        if method != "GET":
            return self.write(method, path, kwargs)
        info = next((c for c in self.calendars if c["id"] == path[1]), None)
        if info is None:
            return respond(404)
        if len(path) == 2:
            return respond(body={"timeZone": "America/New_York", "summary": info["summary"]})
        if path[1] != self.id:
            return respond(body={"items": [], "timeZone": "America/New_York", "nextSyncToken": "0"})
        if path[4:] == ["instances"]:
            return respond(body={"items": [self.instance(path[3], params["originalStart"])]})
        if len(path) == 4:
            found = [i for i in self.items if i["id"] == path[3]]
            return respond(body=found[0]) if found else respond(404)
        if token := params.get("syncToken"):
            if not self.valid_tokens:
                return respond(410)
            changed = set(self.log[int(token) :])
            items = [i for i in self.items if i["id"] in changed]
        else:
            items = [
                i for i in self.items if i["status"] != "cancelled" or i.get("recurringEventId")
            ]
        if uid := params.get("iCalUID"):
            items = [i for i in items if i["iCalUID"] == uid]
        start = int(params.get("pageToken", 0))
        page = {"items": items[start : start + self.page_size], "timeZone": "America/New_York"}
        if start + self.page_size < len(items):
            page["nextPageToken"] = str(start + self.page_size)
        else:
            page["nextSyncToken"] = str(len(self.log))
        return respond(body=page)

    # --- writes ----------------------------------------------------------------------------

    def find(self, id_):
        return next((i for i in self.items if i["id"] == id_), None)

    def instance(self, master_id, original):
        timed = "T" in original
        when = datetime.fromisoformat(original)
        stamp = f"{when.astimezone(UTC):%Y%m%dT%H%M%SZ}" if timed else f"{when:%Y%m%d}"
        id_ = f"{master_id}_{stamp}"
        zone = self.find(master_id)["start"].get("timeZone")
        original = {"dateTime": original, "timeZone": zone} if timed else {"date": original}
        return self.find(id_) or {
            "id": id_,
            "status": "confirmed",
            "etag": '"virtual"',
            "iCalUID": self.find(master_id)["iCalUID"],
            "recurringEventId": master_id,
            "originalStartTime": original,
        }

    def write(self, method, path, kwargs):
        body, params = kwargs.get("json"), kwargs.get("params") or {}
        if path == ["calendars"]:
            new = {"id": f"cal{len(self.calendars)}", "accessRole": "owner", **body}
            self.calendars.append(new)
            return respond(body=new)
        if path[2] == "acl":
            assert params == {"sendNotifications": "false"}
            self.shared.append((path[1], body["scope"]["value"], body["role"]))
            return respond(body={})
        assert path[1] == self.id and params == {"sendUpdates": "none"}
        assert "attendees" not in (body or {})
        if method == "POST":
            assert re.fullmatch("[a-v0-9]{5,1024}", body["id"])
            if self.find(body["id"]):
                return respond(409)
            return respond(body=self.put(body.pop("id"), **clean(body)))
        old = self.find(path[3])
        if old is None and "_" in path[3]:
            master, stamp = path[3].split("_")
            timed = "T" in stamp
            when = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ" if timed else "%Y%m%d")
            original = when.replace(tzinfo=UTC).isoformat() if timed else f"{when:%Y-%m-%d}"
            old = self.instance(master, original)
        if old is None or (old["status"] == "cancelled" and not old.get("recurringEventId")):
            return respond(404)
        if (match := kwargs["headers"].get("If-Match")) and match != old["etag"]:
            return respond(412)
        old = {k: v for k, v in old.items() if k not in ("id", "etag", "updated")}
        if method == "DELETE":
            self.put(path[3], **{**old, "status": "cancelled"})
            for item in [i for i in self.items if i.get("recurringEventId") == path[3]]:
                kept = {k: v for k, v in item.items() if k not in ("id", "etag", "updated")}
                self.put(item["id"], **{**kept, "status": "cancelled"})
            return respond(204)
        return respond(body=self.put(path[3], **clean({**old, **body})))


def clean(body):
    """Drop nulls, and write times back with an offset as Google does."""
    out = {k: v for k, v in body.items() if v is not None}
    for name in ("start", "end"):
        if value := out.get(name):
            value = {k: v for k, v in value.items() if v is not None}
            if "dateTime" in value:
                moment = datetime.fromisoformat(value["dateTime"])
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=ZoneInfo(value["timeZone"]))
                value["dateTime"] = moment.isoformat()
            out[name] = value
    return out


class ICloudServer(Server):
    def __init__(self):
        super().__init__()
        self.calendars = {"home": "Home", "ABC-1": "Family & Friends"}
        self.files: dict[str, dict[str, tuple[str, str]]] = {"home": {}, "ABC-1": {}}
        self.read_only: set[str] = set()
        self.version = 0

    def put(self, cal, name, *vevents: str, zone=""):
        self.version += 1
        body = "\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:x", *([zone] if zone else [])])
        for vevent in vevents:
            text = vevent if "UID:" in vevent else f"UID:{name}\n{vevent}"
            stamp = "" if "DTSTAMP" in text else "DTSTAMP:20270101T000000Z\n"
            body += f"\nBEGIN:VEVENT\n{stamp}{text.strip()}\nEND:VEVENT"
        body = (body + "\nEND:VCALENDAR\n").replace("\n", "\r\n")
        self.files[cal][name] = (f'"v{self.version}"', body)

    def handle(self, method, url, kwargs):
        host, path = urlsplit(url).hostname, urlsplit(url).path
        body = (kwargs.get("data") or b"").decode()
        if host == "caldav.icloud.com" and path == "/":
            prop = "<current-user-principal><href>/99/principal/</href></current-user-principal>"
            return self.multistatus([("/", prop)])
        if path == "/99/principal/":
            prop = (
                f"<C:calendar-home-set><href>{HOME[:-1].replace('.com/', '.com:443/')}</href>"
                "</C:calendar-home-set><C:calendar-user-address-set>"
                "<href>mailto:alias@me.com</href><href>/99/principal/</href>"
                "</C:calendar-user-address-set>"
            )
            return self.multistatus([(path, prop)])
        parts = [unquote(p) for p in path.split("/")[3:] if p]
        if not parts:
            return self.multistatus(self.home())
        if parts[0] not in self.files:
            return respond(404)
        files = self.files[parts[0]]
        if method == "GET":
            found = files.get(parts[1].removesuffix(".ics"))
            return respond(200, found[1], {"ETag": found[0]}) if found else respond(404)
        if method in ("PUT", "DELETE"):
            name = parts[1].removesuffix(".ics")
            old, headers = files.get(name), kwargs["headers"]
            if headers.get("If-None-Match") == "*" and old:
                return respond(412)
            if "If-Match" in headers and (not old or headers["If-Match"] != old[0]):
                return respond(412 if old else 404)
            if method == "DELETE":
                del files[name]
                return respond(204)
            assert "ATTENDEE" not in body and "ORGANIZER" not in body
            self.version += 1
            files[name] = (f'"v{self.version}"', body)
            return respond(204 if old else 201)
        if method == "PROPFIND":
            rows = [
                (f"{path}{quote(n, safe='@')}.ics", f"<getetag>{e}</getetag>")
                for n, (e, _) in files.items()
            ]
            return self.multistatus([(path, "<getetag>x</getetag>"), *rows])
        assert method == "REPORT"
        rows = []
        for href in re.findall(r"<d:href>(.*?)</d:href>", body):
            name = unquote(href.rsplit("/", 1)[-1]).removesuffix(".ics")
            if name in files:
                etag, text = files[name]
                data = f"<getetag>{etag}</getetag><C:calendar-data>{escape(text)}</C:calendar-data>"
                rows.append((href, data))
            else:
                rows.append((href, None))
        return self.multistatus(rows)

    def home(self):
        rows = [("/99/calendars/", "<displayname>root</displayname>")]
        for cal, title in {**self.calendars, "todo": "Reminders"}.items():
            kind = "VTODO" if cal == "todo" else "VEVENT"
            rights = (
                "<read/>" if cal in self.read_only else "<read/></privilege><privilege><write/>"
            )
            rows.append(
                (
                    f"/99/calendars/{cal}/",
                    (
                        f"<displayname>{escape(title)}</displayname>"
                        "<resourcetype><collection/><C:calendar/></resourcetype>"
                        f'<C:supported-calendar-component-set><C:comp name="{kind}"/>'
                        "</C:supported-calendar-component-set>"
                        f"<current-user-privilege-set><privilege>{rights}</privilege>"
                        "</current-user-privilege-set>"
                    ),
                )
            )
        rows.append(("/99/calendars/inbox/", "<resourcetype><collection/></resourcetype>"))
        return rows

    @staticmethod
    def multistatus(rows):
        out = '<?xml version="1.0"?><multistatus xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        for href, prop in rows:
            if prop is None:
                out += f"<response><href>{href}</href><status>HTTP/1.1 404 Not Found</status></response>"
            else:
                out += (
                    f"<response><href>{href}</href><propstat><prop>{prop}</prop>"
                    "<status>HTTP/1.1 200 OK</status></propstat></response>"
                )
        return respond(207, out + "</multistatus>")

"""Run the live checklist against real accounts, on throwaway calendars only.

    uv run python scripts/live_test.py            # two iCloud test calendars
    uv run python scripts/live_test.py --google   # iCloud test calendar A and the Google one

It plays the part of a person adding, changing and deleting events on both sides, syncs with a
temporary ledger, and compares the results. All events in the test calendars are removed at the
end. Every write passes through the same title lock as `calsync sync --apply`.
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

from calsync.accounts import TEST_PREFIX, Accounts
from calsync.config import load_config, parse_config
from calsync.engine import Engine
from calsync.ledger import Ledger
from calsync.model import Content, EventTime, Override, content_hash, derived_id
from calsync.providers.base import Guarded, NotFound

NY = "America/New_York"


def timed(title, day, hour=9, tz=NY, month=2, **fields) -> Content:
    start = datetime(2027, month, day, hour)
    return Content(
        title, EventTime(start, tz), EventTime(start.replace(hour=hour + 1), tz), **fields
    )


def weekly(title, month=2, day=22, until="", **fields) -> Content:
    """Mondays at 09:00 in New York, across the clock change on 14 March 2027."""
    rule = "RRULE:FREQ=WEEKLY" + (f";UNTIL={until}" if until else "")
    return timed(title, day, month=month, recurrence=(rule,), **fields)


def cases(tag: str) -> dict[str, tuple[Content, Content]]:
    """name -> (as created, as edited later)"""
    all_day = Content(f"{tag} all day", EventTime(date(2027, 2, 8)), EventTime(date(2027, 2, 9)))
    changed = (
        Override(timed("", 15, month=3).start, timed(f"{tag} moved", 16, 14, month=3)),
        Override(timed("", 29, month=3).start),
    )
    series = weekly(f"{tag} series")
    return {
        "simple": (
            timed(f"{tag} Émile, a;b\\c 🎉", 2, description="one\ntwo", location="Room 1, Floor 2"),
            timed(f"{tag} renamed", 3, 15, description="three"),
        ),
        "day": (all_day, replace(all_day, title=f"{tag} all day, renamed")),
        "days": (
            replace(all_day, title=f"{tag} trip", end=EventTime(date(2027, 2, 12))),
            replace(all_day, title=f"{tag} longer trip", end=EventTime(date(2027, 2, 14))),
        ),
        "tokyo": (timed(f"{tag} Tokyo", 4, tz="Asia/Tokyo"), timed(f"{tag} UTC", 4, tz="UTC")),
        "free": (timed(f"{tag} free", 5, shows_busy=False), timed(f"{tag} busy", 5)),
        "series": (series, replace(series, overrides=changed)),
        "exceptions": (
            replace(series, title=f"{tag} exceptions", overrides=changed),
            replace(
                series,
                title=f"{tag} exceptions",
                overrides=(Override(timed("", 5, month=4).start),),
            ),
        ),
        "split": (  # "this and following": the series ends and a new one begins
            weekly(f"{tag} split"),
            weekly(f"{tag} split", until="20270315T035959Z"),
        ),
    }


class Live:
    def __init__(self, engine: Engine, x: str, y: str):
        self.engine, self.x, self.y = engine, x, y
        self.run_id = uuid.uuid4().hex
        self.problems = 0

    def provider(self, cal):
        return self.engine._remote(cal)

    def everything(self, cal):
        provider, cal_id = self.provider(cal)
        return provider.fetch(cal_id, None, {}).events

    def get(self, cal, event_id):
        """Ask again if Google has not caught up with a write yet."""
        provider, cal_id = self.provider(cal)
        for wait in (1, 2, 4):
            try:
                return provider.get(cal_id, event_id)
            except NotFound:
                time.sleep(wait)
        return provider.get(cal_id, event_id)

    def clean(self):
        for cal in (self.x, self.y):
            provider, cal_id = self.provider(cal)
            for event in self.everything(cal):
                provider.delete(cal_id, event.id, event.etag)

    def check(self, what: str, good: bool, detail: str = ""):
        self.problems += not good
        print(f"  {'ok  ' if good else 'FAIL'} {what}{'' if good else '  ' + detail}")

    def sync(self, label: str):
        started = time.monotonic()
        report = self.engine.run(apply=True)
        print(f"{label}: {report.applied} steps, {time.monotonic() - started:.0f}s")
        self.check("no alerts or failures", report.ok, f"{report.failed} {report.alerts}")
        again = self.engine.run(apply=True)
        self.check("a second sync does nothing", again.ok and not again.applied,
                   f"{again.applied} {again.alerts}")  # fmt: skip

    def compare(self, wanted: list[Content]):
        for cal in (self.x, self.y):
            found = {content_hash(e.content): e.content for e in self.everything(cal)}
            expected = {content_hash(c): c for c in wanted}
            missing = [c for h, c in expected.items() if h not in found]
            extra = [c for h, c in found.items() if h not in expected]
            self.check(f"{cal} has exactly the {len(wanted)} expected events",
                       not missing and not extra, f"\n    missing {missing}\n    extra {extra}")  # fmt: skip

    def run(self):
        plan = {self.x: cases("From X"), self.y: cases("From Y")}
        ids = {}
        for cal, group in plan.items():
            provider, cal_id = self.provider(cal)
            for name, (content, _) in group.items():
                ids[cal, name] = derived_id(self.run_id, cal, name)
                provider.create(cal_id, ids[cal, name], content, None)
        self.sync("Create on both sides")
        self.compare([c for g in plan.values() for c, _ in g.values()])

        # Edit half at the original, half at the copy, to test both directions of writeback.
        links = {link.origin.id: link for link in self.engine.ledger.state().links}
        wanted = []
        for cal, group in plan.items():
            for n, (name, (_, edited)) in enumerate(group.items()):
                link = links[ids[cal, name]]
                key = link.mirror if n % 2 else link.origin
                provider, cal_id = self.provider(key.cal)
                etag = self.get(key.cal, key.id).etag
                provider.update(cal_id, key.id, edited, None, etag)
                wanted.append(edited)
            following = weekly(f"{group['split'][0].title} later", month=3, day=15)
            provider, cal_id = self.provider(cal)
            provider.create(cal_id, derived_id(self.run_id, cal, "later"), following, None)
            wanted.append(following)
        self.sync("Edit on both sides")
        self.compare(wanted)

        for n, link in enumerate(links.values()):
            key = link.mirror if n % 2 else link.origin
            provider, cal_id = self.provider(key.cal)
            provider.delete(cal_id, key.id, self.get(key.cal, key.id).etag)
        self.engine.run(apply=True, allow_deletes=[self.x, self.y])
        self.sync("Delete on both sides")
        self.compare([c for c in wanted if c.title.endswith("later")])

        markers = [e.marker for cal in (self.x, self.y) for e in self.everything(cal)]
        self.check("hidden markers survive", sum(m is not None for m in markers) == 2)
        self.engine.ledger = Ledger()
        notes = self.engine.rebuild()
        rebuilt = self.engine.run(apply=True)
        self.check("a lost ledger can be rebuilt", not notes and rebuilt.ok and not rebuilt.applied,
                   f"{notes} {rebuilt.alerts} {rebuilt.applied}")  # fmt: skip


def icloud_test_calendars(provider) -> dict[str, str]:
    """Find, or create once, the two iCloud test calendars."""
    wanted = [f"{TEST_PREFIX} A", f"{TEST_PREFIX} B"]
    found = {c.title: c.id for c in provider.list_calendars()}
    for title in wanted:
        if title not in found:
            name = str(uuid.uuid4()).upper()
            body = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<c:mkcalendar xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:set>'
                f"<d:prop><d:displayname>{title}</d:displayname><c:supported-calendar-component-set>"
                '<c:comp name="VEVENT"/></c:supported-calendar-component-set></d:prop></d:set>'
                "</c:mkcalendar>"
            )
            provider.http.methods |= {"MKCALENDAR"}
            headers = {"Content-Type": "application/xml; charset=utf-8"}
            response = provider.http.request(
                "MKCALENDAR", provider._url(name), data=body.encode(), headers=headers
            )
            if response.status_code != 201:
                sys.exit(f"could not create {title}: {response.status_code}")
            print(f"Created iCloud calendar {title}")
            found = {c.title: c.id for c in provider.list_calendars()}
    return {title: found[title] for title in wanted}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--google", action="store_true")
    parser.add_argument("--config", type=Path, default=Path("config.test.yaml"))
    args = parser.parse_args()
    accounts = Accounts(Path("data"), Path(".env"))

    raw = accounts._icloud(write=True)
    ids = list(icloud_test_calendars(raw).values())
    providers = {"icloud": Guarded(raw, TEST_PREFIX)}
    calendars = {"x": {"provider": "icloud", "id": ids[0]}}
    if args.google:
        providers |= accounts.connect_writable(["google"])
        name = next(
            c.name for c in load_config(args.config).calendars.values() if c.provider == "google"
        )
        cal_id = Ledger(Path("data") / f"ledger-{args.config.stem}.sqlite").remote_id(name)
        if cal_id is None:
            sys.exit("run google-setup with the test config first")
        calendars["y"] = {"provider": "google", "id": cal_id}
    else:
        calendars["y"] = {"provider": "icloud", "id": ids[1]}

    config = parse_config({"lookback_days": 36500, "calendars": calendars, "pairs": [["x", "y"]]})
    ledger = Ledger()
    for cal in config.calendars.values():
        ledger.bind(cal.name, cal.provider, cal.id)
    live = Live(Engine(config, providers, ledger), "x", "y")
    if any(live.everything(c) for c in ("x", "y")):
        print("Removing events left in the test calendars")
        live.clean()
    try:
        live.run()
    finally:
        live.clean()
    print("\nAll good." if not live.problems else f"\n{live.problems} problems.")
    return bool(live.problems)


if __name__ == "__main__":
    sys.exit(main())

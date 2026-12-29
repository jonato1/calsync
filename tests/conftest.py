from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from calsync.config import parse_config
from calsync.engine import Engine
from calsync.ledger import Ledger
from calsync.model import Content, EventTime, Override
from calsync.providers.fake import Clock, FakeProvider

G, A, B, C = "g_all", "i_home", "i_family", "i_work"

TOPOLOGIES = {
    "one_to_one": {"pairs": [[A, G]]},
    "matched_pairs": {"pairs": [[A, G], [B, "g_two"]]},
    "many_to_one": {
        "routes": [
            {"from": A, "to": G},
            {"from": B, "to": G},
            {"from": C, "to": G, "mode": "busy"},
            {
                "from": G,
                "choose": [{"if_title_contains": "#family", "to": B}, {"default": A}],
            },
        ]
    },
    "one_to_many": {"routes": [{"from": G, "to": A}, {"from": G, "to": B}, {"from": G, "to": C}]},
    "fan_to_google": {"routes": [{"from": A, "to": G}, {"from": A, "to": "g_two"}]},
    "same_provider": {"pairs": [[A, B]]},
    "mixed_one_way": {
        "routes": [
            {"from": A, "to": G},
            {"from": A, "to": B, "writeback": False},
            {"from": G, "to": C},
        ]
    },
    "ring": {"routes": [{"from": A, "to": B}, {"from": B, "to": G}, {"from": G, "to": A}]},
}


def event(title="Dentist", day=10, hour=9, tz="America/New_York", **fields) -> Content:
    return Content(
        title,
        EventTime(datetime(2027, 1, day, hour), tz),
        EventTime(datetime(2027, 1, day, hour + 1), tz),
        **fields,
    )


def series(title="Weekly", moved_to=15, cancelled=20, **fields) -> Content:
    """A weekly event from Jan 6 with its second occurrence moved and another cancelled."""
    return event(
        title,
        day=6,
        recurrence=("RRULE:FREQ=WEEKLY",),
        overrides=(
            Override(event(day=13).start, event(title, day=moved_to)),
            Override(event(day=cancelled).start),
        ),
        **fields,
    )


class World:
    """Fake accounts, a ledger, and shortcuts for acting as the user."""

    def __init__(self, routes: dict, path=":memory:", **config):
        used = set()
        for pair in routes.get("pairs", []):
            used |= set(pair)
        for r in routes.get("routes", []):
            used |= {r["from"], *([r["to"]] if "to" in r else [])}
            used |= {v for c in r.get("choose", []) for k, v in c.items() if k in ("to", "default")}
        calendars = {
            n: {"provider": "google" if n.startswith("g_") else "icloud", "id": f"id-{n}"}
            for n in sorted(used)
        }
        self.config = parse_config({"calendars": calendars, **routes, **config})
        self.clock = Clock()
        self.google = FakeProvider("google", self.clock)
        self.icloud = FakeProvider("icloud", self.clock)
        self.providers = {"google": self.google, "icloud": self.icloud}
        for name in calendars:
            self.on(name).add_calendar(f"id-{name}")
        self.path = path
        self.ledger = Ledger(path)

    def on(self, cal: str) -> FakeProvider:
        return self.google if cal.startswith("g_") else self.icloud

    def put(self, cal: str, event_id: str, content: Content, **fields):
        return self.on(cal).user_put(f"id-{cal}", event_id, content, **fields)

    def edit(self, cal: str, event_id: str, **changes):
        old = self.events(cal)[event_id]
        return self.put(cal, event_id, replace(old.content, **changes))

    def delete(self, cal: str, event_id: str):
        self.on(cal).user_delete(f"id-{cal}", event_id)

    def events(self, cal: str) -> dict:
        return self.on(cal).live(f"id-{cal}")

    def titles(self, cal: str) -> list[str]:
        return sorted(e.content.title for e in self.events(cal).values())

    def only(self, cal: str) -> str:
        (event_id,) = self.events(cal)
        return event_id

    @property
    def engine(self) -> Engine:
        return Engine(self.config, self.providers, self.ledger)

    def sync(self, **kwargs):
        return self.engine.run(apply=True, now=self.clock.now + timedelta(hours=1), **kwargs)

    def dry_run(self, **kwargs):
        return self.engine.run(now=self.clock.now, **kwargs)

    def writes(self) -> int:
        return len(self.google.writes) + len(self.icloud.writes)

    def lose_ledger(self):
        self.ledger = Ledger()

    def assert_settled(self):
        before = self.writes()
        report = self.sync()
        assert report.plan.actions == []
        assert self.writes() == before


@pytest.fixture
def world():
    return lambda topology, **kw: World(TOPOLOGIES[topology], **kw)

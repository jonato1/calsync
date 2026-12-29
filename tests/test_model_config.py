from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from conftest import event

from calsync.cli import main
from calsync.config import ConfigError, describe, load_config, parse_config
from calsync.ledger import Ledger
from calsync.model import (
    Content,
    EventTime,
    Key,
    Marker,
    Override,
    RemoteEvent,
    content_hash,
    ends_before,
    mirror_id,
)

NY = "America/New_York"


def rich_event() -> Content:
    """A weekly series across the March DST change, one occurrence moved, one cancelled."""
    start = EventTime(datetime(2027, 3, 1, 9), NY)
    moved = Content(
        "Moved", EventTime(datetime(2027, 3, 9, 14), NY), EventTime(datetime(2027, 3, 9, 15), NY)
    )
    return Content(
        "Weekly é",
        start,
        EventTime(datetime(2027, 3, 1, 10), NY),
        recurrence=("RRULE:FREQ=WEEKLY;BYDAY=MO",),
        overrides=(
            Override(EventTime(datetime(2027, 3, 8, 9), NY), moved),
            Override(EventTime(datetime(2027, 3, 15, 9), NY)),
        ),
    )


ALL_DAY = Content("Trip", EventTime(date(2027, 1, 4)), EventTime(date(2027, 1, 7)))


@pytest.mark.parametrize("content", [rich_event(), ALL_DAY, event(tz=None), event(tz="Asia/Tokyo")])
def test_events_survive_the_ledger_and_a_sync(content, world):
    assert Content.from_json(content.to_json()) == content
    ledger = Ledger()
    stored = RemoteEvent(
        "x",
        "u",
        "e",
        datetime(2027, 1, 1, tzinfo=UTC),
        content,
        True,
        Marker(Key("a", "b"), "c", "x", 2),
    )
    ledger.put_event("c", stored)
    assert ledger.event(Key("c", "x")) == stored

    w = world("one_to_one")
    w.put("i_home", "x", content)
    w.sync()
    (mirror,) = w.events("g_all").values()
    assert mirror.content == content


def test_hash_ignores_meaningless_differences_only():
    base = rich_event()
    same = replace(
        base,
        title="Weekly é ",
        recurrence=("RRULE:BYDAY=MO;FREQ=WEEKLY",),
        overrides=base.overrides[::-1],
    )
    assert content_hash(same) == content_hash(base)
    for change in (
        {"title": "x"},
        {"location": "x"},
        {"shows_busy": False},
        {"overrides": base.overrides[:1]},
        {"start": EventTime(base.start.value, "America/Chicago")},
    ):
        assert content_hash(replace(base, **change)) != content_hash(base)


def test_an_occurrence_identical_to_its_series_is_not_a_change():
    base = event(recurrence=("RRULE:FREQ=DAILY",))
    same = Override(event(day=12).start, event(day=12))
    moved = Override(event(day=13).start, event(day=13, hour=15))
    assert content_hash(replace(base, overrides=(same,))) == content_hash(base)
    assert content_hash(replace(base, overrides=(moved,))) != content_hash(base)


def test_window():
    cutoff = datetime(2027, 6, 1, tzinfo=UTC)
    assert ends_before(event(), cutoff)
    assert ends_before(ALL_DAY, cutoff)
    assert not ends_before(event(recurrence=("RRULE:FREQ=WEEKLY",)), cutoff)
    assert ends_before(event(recurrence=("RRULE:FREQ=WEEKLY;COUNT=3",)), cutoff)
    assert ends_before(event(recurrence=("RRULE:FREQ=WEEKLY;UNTIL=20270201T000000Z",)), cutoff)
    assert not ends_before(event(recurrence=("RRULE:NONSENSE",)), cutoff)
    assert not ends_before(event(tz="Not/AZone"), cutoff)


def test_mirror_ids_are_short_and_valid_for_google():
    ids = {mirror_id(Key("a", "x" * 500), t, g) for t in "bc" for g in range(3)}
    assert len(ids) == 6
    assert all(len(i) == 32 and set(i) <= set("0123456789abcdef") for i in ids)


CALS = {
    "a": {"provider": "icloud", "id": "1"},
    "b": {"provider": "icloud", "id": "2"},
    "g": {"provider": "google", "id": "3"},
}


@pytest.mark.parametrize(
    "routes, message",
    [
        ([{"from": "a", "to": "zzz"}], "unknown calendar 'zzz'"),
        ([{"from": "a", "to": "g"}, {"from": "a", "to": "g"}], "duplicate route"),
        ([{"from": "a", "to": "g", "mode": "busy", "writeback": True}], "busy mode"),
        ([{"from": "a", "to": "a"}], "routed to itself"),
        ([{"from": "a", "to": "g", "mdoe": "busy"}], "unknown setting 'mdoe'"),
        ([{"from": "a", "to": "g", "mode": "private"}], "mode must be"),
        ([{"from": "a"}], "exactly one of to or choose"),
        (
            [{"from": "g", "choose": [{"default": "a"}, {"if_title_contains": "x", "to": "b"}]}],
            "default must be the last",
        ),
        ([], "no routes"),
    ],
)
def test_bad_routes_are_rejected(routes, message):
    with pytest.raises(ConfigError, match=message):
        parse_config({"calendars": CALS, "routes": routes})


@pytest.mark.parametrize(
    "calendar, message",
    [
        ({"provider": "outlook", "id": "x"}, "provider must be"),
        ({"provider": "google"}, "exactly one of id or create_as"),
        ({"provider": "icloud", "create_as": "X"}, "only supported for Google"),
        ({"provider": "google", "id": "3"}, "same calendar as 'g'"),
    ],
)
def test_bad_calendars_are_rejected(calendar, message):
    with pytest.raises(ConfigError, match=message):
        parse_config({"calendars": {**CALS, "x": calendar}, "pairs": [["a", "g"]]})


def test_busy_defaults_to_no_writeback_and_routes_are_described():
    config = parse_config(
        {
            "calendars": CALS,
            "routes": [
                {"from": "a", "to": "g", "mode": "busy"},
                {"from": "g", "choose": [{"if_title_contains": "#f", "to": "b"}, {"default": "a"}]},
            ],
        }
    )
    assert config.routes[0].writeback is False
    text = describe(config)
    assert 'Events created in a appear as "Busy" blocks (times only) to g' not in text
    assert 'b, if the title contains "#f"' in text


def test_example_config_and_cli(capsys, tmp_path):
    assert len(load_config("config.example.yaml").routes) == 6
    assert main(["--config", "config.example.yaml", "routes"]) == 0
    assert "i_home" in capsys.readouterr().out
    assert main(["--config", str(tmp_path / "missing.yaml"), "routes"]) == 2

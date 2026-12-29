"""The read-only adapters, against simulated servers speaking the real formats."""

from datetime import UTC, date, datetime

import pytest
import requests
from google.auth.exceptions import RefreshError
from servers import GoogleServer, ICloudServer, respond

from calsync.config import parse_config
from calsync.engine import Engine, LedgerMissing
from calsync.ics import build, encode_marker, parse
from calsync.ledger import Ledger
from calsync.model import Content, EventTime, Key, Marker, Override, content_hash
from calsync.providers.base import AuthError, NotFound, ProviderError, Rejected, TokenInvalid
from calsync.providers.google import GoogleProvider
from calsync.providers.icloud import ICloudProvider

NY = "America/New_York"
CAL = "me@gmail.com"


@pytest.fixture
def g():
    server = GoogleServer()
    return server, GoogleProvider(server, sleep=lambda s: None)


@pytest.fixture
def i():
    server = ICloudServer()
    return server, ICloudProvider("me@me.com", "pw", server, sleep=lambda s: None)


def at(day, hour, tz="-05:00", zone=NY):
    return {"dateTime": f"2027-01-{day:02}T{hour:02}:00:00{tz}", "timeZone": zone}


def series(server):
    """Weekly from Jan 4; Jan 11 moved to the afternoon, Jan 18 deleted."""
    server.put(
        "s", summary="Weekly", start=at(4, 9), end=at(4, 10), recurrence=["RRULE:FREQ=WEEKLY"]
    )
    change(server)
    server.put(
        "s_2",
        iCalUID="s@google.com",
        recurringEventId="s",
        status="cancelled",
        originalStartTime=at(18, 9),
    )


def change(server, title="Weekly"):
    server.put(
        "s_1",
        iCalUID="s@google.com",
        recurringEventId="s",
        summary=title,
        start=at(11, 14),
        end=at(11, 15),
        originalStartTime=at(11, 9),
    )


ICS_SERIES = (
    (
        f"SUMMARY:Weekly\nDTSTART;TZID={NY}:20270104T090000\nDTEND;TZID={NY}:20270104T100000\n"
        f"RRULE:FREQ=WEEKLY\nEXDATE;TZID={NY}:20270118T090000"
    ),
    (
        f"SUMMARY:Weekly\nDTSTART;TZID={NY}:20270111T140000\nDTEND;TZID={NY}:20270111T150000\n"
        "RECURRENCE-ID:20270111T140000Z"
    ),  # the same moment as 09:00 in New York, written in UTC
)

WEEKLY = Content(
    "Weekly",
    EventTime(datetime(2027, 1, 4, 9), NY),
    EventTime(datetime(2027, 1, 4, 10), NY),
    recurrence=("RRULE:FREQ=WEEKLY",),
    overrides=(
        Override(
            EventTime(datetime(2027, 1, 11, 9), NY),
            Content(
                "Weekly",
                EventTime(datetime(2027, 1, 11, 14), NY),
                EventTime(datetime(2027, 1, 11, 15), NY),
            ),
        ),
        Override(EventTime(datetime(2027, 1, 18, 9), NY)),
    ),
)


# --- both providers see the same event the same way -------------------------------------------


def test_the_same_series_reads_identically_from_both(g, i):
    series(g[0])
    i[0].put("home", "s", *ICS_SERIES)
    (from_google,) = g[1].fetch(CAL, None, {}).events
    (from_icloud,) = i[1].fetch("home", None, {}).events
    expected = content_hash(WEEKLY)
    assert content_hash(from_google.content) == expected
    assert content_hash(from_icloud.content) == expected


def test_all_day_and_zones(g, i):
    g[0].put("a", start={"date": "2027-01-04"}, end={"date": "2027-01-06"})
    g[0].put("b", start=at(4, 9), end=at(4, 10, zone="Europe/London"), transparency="transparent")
    a, b = (e.content for e in g[1].fetch(CAL, None, {}).events)
    assert (a.start.value, a.end.value, a.title) == (date(2027, 1, 4), date(2027, 1, 6), "")
    assert b.end == EventTime(datetime(2027, 1, 4, 15), "Europe/London")
    assert not b.shows_busy

    i[0].put("home", "a", "DTSTART;VALUE=DATE:20270104")
    i[0].put("home", "b", "DTSTART:20270104T090000Z\nDURATION:PT90M")
    i[0].put("home", "c", "DTSTART:20270104T090000\nDTEND:20270104T100000")
    i[0].put("home", "d", "DTSTART;TZID=Eastern Standard Time:20270104T090000")
    a, b, c, d = (e.content for e in i[1].fetch("home", None, {}).events)
    assert a.end.value == date(2027, 1, 5)
    assert b.end == EventTime(datetime(2027, 1, 4, 10, 30), "UTC")
    assert c.start.tz is None
    assert d.start == EventTime(datetime(2027, 1, 4, 9), NY)


CUSTOM_ZONE = """BEGIN:VTIMEZONE
TZID:Custom
BEGIN:STANDARD
DTSTART:19700101T000000
TZOFFSETFROM:-0500
TZOFFSETTO:-0500
END:STANDARD
END:VTIMEZONE"""


def test_custom_zone_is_converted_once_but_refused_for_a_series(i):
    server, provider = i
    server.put("home", "one", "DTSTART;TZID=Custom:20270104T090000", zone=CUSTOM_ZONE)
    server.put(
        "home", "many", "DTSTART;TZID=Custom:20270104T090000\nRRULE:FREQ=DAILY", zone=CUSTOM_ZONE
    )
    changes = provider.fetch("home", None, {})
    assert [e.content.start for e in changes.events] == [EventTime(datetime(2027, 1, 4, 14), "UTC")]
    assert changes.unreadable == ["many"]


# --- attendees and markers --------------------------------------------------------------------


@pytest.mark.parametrize(
    "line, protected",
    [
        ("", False),
        ("ATTENDEE:mailto:ME@me.com", False),
        ("ORGANIZER:mailto:alias@me.com\nATTENDEE:/99/principal/", False),
        ("ORGANIZER:mailto:alias@me.com\nATTENDEE:mailto:bo@example.com", True),
        ("ORGANIZER:mailto:boss@example.com\nATTENDEE:mailto:me@me.com", True),
    ],
)
def test_icloud_events_with_other_people_are_protected(i, line, protected):
    i[0].put("home", "e", f"DTSTART:20270104T090000Z\n{line}")
    i[1].list_calendars()
    assert i[1].fetch("home", None, {}).events[0].other_attendees is protected


@pytest.mark.parametrize(
    "fields, protected",
    [
        ({}, False),
        ({"attendees": [{"email": "me", "self": True}]}, False),
        ({"attendees": [{"email": "bo"}]}, True),
        ({"attendeesOmitted": True}, True),
        ({"organizer": {"email": "boss"}}, True),
    ],
)
def test_google_events_with_other_people_are_protected(g, fields, protected):
    g[0].put("e", start=at(4, 9), end=at(4, 10), **fields)
    assert g[1].fetch(CAL, None, {}).events[0].other_attendees is protected


def test_an_attendee_on_one_occurrence_protects_the_series(g):
    series(g[0])
    g[0].items[1]["attendees"] = [{"email": "bo"}]
    assert g[1].fetch(CAL, None, {}).events[0].other_attendees


def test_markers_are_read_and_damaged_ones_are_refused(g, i):
    marker = Marker(Key("x", "é,;\\"), "y", "m", 3)
    text = encode_marker(marker)
    for n, value in (("good", text), ("bad", "???")):
        private = {"private": {"calsync": value}}
        g[0].put(n, start=at(4, 9), end=at(4, 10), extendedProperties=private)
    i[0].put("home", "good", f"DTSTART:20270104T090000Z\nX-CALSYNC:{text}")
    i[0].put("home", "bad", "DTSTART:20270104T090000Z\nX-CALSYNC:???")
    for changes in (g[1].fetch(CAL, None, {}), i[1].fetch("home", None, {})):
        assert [e.marker for e in changes.events] == [marker]
        assert changes.unreadable == ["bad"]


# --- Google specifics -------------------------------------------------------------------------


def test_google_incremental(g):
    server, provider = g
    series(server)
    for n in ("x", "y", "z"):
        server.put(n, summary=n, start=at(4, 9), end=at(4, 10))
    first = provider.fetch(CAL, None, {})
    assert first.full and len(first.events) == 4  # read over several pages

    change(server, "Renamed")  # only this occurrence is in the next result
    server.put("x", status="cancelled")
    server.put("y", summary="y2", start=at(4, 9), end=at(4, 10))
    second = provider.fetch(CAL, first.token, {})
    assert not second.full and second.gone == ["x"]
    by_id = {e.id: e for e in second.events}
    assert set(by_id) == {"s", "y"}
    assert len(by_id["s"].content.overrides) == 2
    assert by_id["s"].etag != next(e for e in first.events if e.id == "s").etag
    assert provider.fetch(CAL, second.token, {}).events == []

    server.put("s", status="cancelled")
    server.put("s_1", status="cancelled", recurringEventId="s", iCalUID="s@google.com")
    assert "s" in provider.fetch(CAL, second.token, {}).gone

    server.valid_tokens = False
    with pytest.raises(TokenInvalid):
        provider.fetch(CAL, second.token, {})


def test_google_invitation_to_one_occurrence_stands_alone(g):
    server, provider = g
    token = provider.fetch(CAL, None, {}).token
    invited = {"recurringEventId": "theirs", "originalStartTime": at(4, 9), "summary": "Guest"}
    server.put("theirs_1", start=at(4, 9), end=at(4, 10), **invited)
    for changes in (provider.fetch(CAL, None, {}), provider.fetch(CAL, token, {})):
        assert [(e.id, e.content.title) for e in changes.events] == [("theirs_1", "Guest")]
    server.put("theirs_1", status="cancelled", **invited)
    assert provider.fetch(CAL, token, {}).gone == ["theirs_1"]


def test_google_ignores_birthdays_and_reports_bad_events(g):
    g[0].put("b", start=at(4, 9), end=at(4, 10), eventType="birthday")
    g[0].put("broken", start={"dateTime": "nonsense"}, end=at(4, 10))
    g[0].put("fine", start=at(4, 9), end=at(4, 10))
    changes = g[1].fetch(CAL, None, {})
    assert [e.id for e in changes.events] == ["fine"]
    assert changes.unreadable == ["broken"]


def test_google_get(g):
    series(g[0])
    assert content_hash(g[1].get(CAL, "s").content) == content_hash(WEEKLY)
    g[0].put("s", status="cancelled")
    for missing in ("s", "never"):
        with pytest.raises(NotFound):
            g[1].get(CAL, missing)


def test_google_expired_sign_in(g):
    g[0].failures = [RefreshError("invalid_grant")]
    with pytest.raises(AuthError):
        g[1].list_calendars()


# --- iCloud specifics -------------------------------------------------------------------------


def test_icloud_lists_event_calendars_only(i):
    i[0].read_only = {"ABC-1"}
    assert [(c.id, c.title, c.writable) for c in i[1].list_calendars()] == [
        ("home", "Home", True),
        ("ABC-1", "Family & Friends", False),
    ]


def test_icloud_reads_only_what_changed(i):
    server, provider = i
    for n in range(120):  # more than one batch
        server.put("home", f"odd name/{n}&", "DTSTART:20270104T090000Z\nUID:u@x")
    first = provider.fetch("home", None, {})
    assert len(first.events) == 120
    known = {e.id: e.etag for e in first.events}
    server.put("home", "odd name/5&", "DTSTART:20270105T090000Z\nUID:u@x")
    del server.files["home"]["odd name/6&"]
    server.requests.clear()
    second = provider.fetch("home", None, known)
    assert [e.id for e in second.events] == ["odd name/5&"]
    assert len(second.unchanged) == 118
    assert len(server.requests) == 2
    assert provider.get("home", "odd name/5&").etag == second.events[0].etag
    with pytest.raises(NotFound):
        provider.get("home", "odd name/6&")


def test_icloud_cancelled_event_counts_as_deleted(i):
    i[0].put("home", "e", "DTSTART:20270104T090000Z\nSTATUS:CANCELLED")
    assert i[1].fetch("home", None, {}).gone == ["e"]


# --- limits on the network layer --------------------------------------------------------------


READING = {"GET", "PROPFIND", "REPORT"}


def test_a_read_only_connection_never_sends_a_write(g, i):
    g[0].put("e", start=at(4, 9), end=at(4, 10))
    i[0].put("home", "e", "DTSTART:20270104T090000Z")
    for (server, provider), cal in ((g, CAL), (i, "home")):
        etag = provider.get(cal, "e").etag
        for call in (
            lambda p=provider: p.create_calendar("t", "n"),
            lambda p=provider, c=cal: p.create(c, "new", WEEKLY, None),
            lambda p=provider, c=cal, t=etag: p.update(c, "e", WEEKLY, None, t),
            lambda p=provider, c=cal, t=etag: p.delete(c, "e", t),
        ):
            with pytest.raises(Rejected):
                call()
        for method in ("PUT", "POST", "PATCH", "DELETE", "MKCALENDAR", "PROPPATCH", "MOVE"):
            with pytest.raises(Rejected, match="read-only"):
                provider.http.request(method, f"https://{provider.http.host}/")
        assert {m for m, _ in server.requests} <= READING


@pytest.mark.parametrize(
    "target", ["https://evil.example/", "http://caldav.icloud.com/", "https://noticloud.com/"]
)
def test_credentials_are_never_sent_elsewhere(i, target):
    i[0].failures = [respond(301, headers={"Location": target})]
    with pytest.raises(ProviderError, match="unexpected server"):
        i[1].list_calendars()
    assert len(i[0].requests) == 1


def test_retries_then_gives_up_without_leaking_details(i):
    server, provider = i
    server.failures = [requests.ConnectionError("https://secret"), respond(503), respond(429)]
    assert provider.list_calendars()
    server.failures = [requests.ConnectionError("https://secret")] * 4
    with pytest.raises(ProviderError) as e:
        provider.fetch("home", None, {})
    assert "secret" not in str(e.value)
    server.failures = [respond(401)]
    with pytest.raises(AuthError):
        provider.fetch("home", None, {})


# --- iCalendar text ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        WEEKLY,
        Content("Trip", EventTime(date(2027, 1, 4)), EventTime(date(2027, 1, 7)), shows_busy=False),
        Content(
            "a,b;c\\d\né" * 20,
            EventTime(datetime(2027, 1, 4, 9)),
            EventTime(datetime(2027, 1, 4, 10)),
            description="line one\nline two\\n",
            location="Room 1, Floor 2",
        ),
        Content(
            "Days",
            EventTime(date(2027, 1, 4)),
            EventTime(date(2027, 1, 5)),
            recurrence=("RRULE:FREQ=DAILY;COUNT=5", "RDATE;VALUE=DATE:20270201"),
            overrides=(Override(EventTime(date(2027, 1, 6))),),
        ),
    ],
)
def test_written_ics_reads_back_the_same(content):
    stamp = datetime(2027, 1, 1, tzinfo=UTC)
    parsed = parse(build([("u", content, stamp)]))
    assert content_hash(parsed.content) == content_hash(content)
    assert (parsed.uid, parsed.updated) == ("u", stamp)


# --- both adapters under the engine -----------------------------------------------------------


def engine(g, i, ledger):
    config = parse_config(
        {
            "lookback_days": 36500,
            "calendars": {
                "i_home": {"provider": "icloud", "id": "home"},
                "g_home": {"provider": "google", "id": CAL},
                "i_family": {"provider": "icloud", "id": "ABC-1"},
                "g_family": {"provider": "google", "create_as": "Family"},
            },
            "pairs": [["i_home", "g_home"], ["i_family", "g_family"]],
        }
    )
    return Engine(config, {"google": g[1], "icloud": i[1]}, ledger)


def test_dry_run_end_to_end(g, i):
    series(g[0])
    i[0].put("home", "same", *ICS_SERIES)
    i[0].put("home", "new", "SUMMARY:New\nDTSTART:20270104T090000Z")
    i[0].put("ABC-1", "fam", "SUMMARY:Fam\nDTSTART:20270104T090000Z")
    report = engine(g, i, Ledger()).run()
    assert report.to_create == ["g_family"]
    assert {(x.origin, x.actions[0].target) for x in report.plan.groups} == {
        (Key("i_home", "new"), "g_home"),
        (Key("i_family", "fam"), "g_family"),
    }
    assert {m.origin.id for m in report.plan.matches} == {"s", "same"}


def test_dry_run_spots_a_lost_ledger(g, i):
    marker = encode_marker(Marker(Key("i_home", "x"), "g_home", "m"))
    g[0].put(
        "m", start=at(4, 9), end=at(4, 10), extendedProperties={"private": {"calsync": marker}}
    )
    with pytest.raises(LedgerMissing):
        engine(g, i, Ledger()).run()

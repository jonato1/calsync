"""Writing through the real adapters, against simulated servers."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
import requests
import yaml
from conftest import event, series
from servers import GoogleServer, ICloudServer, respond

from calsync import cli
from calsync.accounts import Accounts, SetupError
from calsync.backup import back_up, is_due
from calsync.config import parse_config
from calsync.engine import Engine
from calsync.ledger import Ledger
from calsync.model import Content, EventTime, Key, Marker, Override, content_hash
from calsync.providers.base import (
    AlreadyExists,
    EtagMismatch,
    Guarded,
    NotFound,
    ProviderError,
    Rejected,
    Saved,
)
from calsync.providers.google import GoogleProvider
from calsync.providers.icloud import ICloudProvider

CAL = "me@gmail.com"
MARKER = Marker(Key("x", "y"), "z", "abcde", 1)


def make(kind):
    if kind == "google":
        server = GoogleServer()
        return server, GoogleProvider(server, write=True, sleep=lambda s: None), CAL
    server = ICloudServer()
    provider = ICloudProvider("me@me.com", "pw", server, write=True, sleep=lambda s: None)
    return server, provider, "home"


@pytest.fixture(params=["google", "icloud"])
def side(request):
    return make(request.param)


ALL_DAY = Content("Trip", EventTime(date(2027, 1, 4)), EventTime(date(2027, 1, 7)))
DAILY = Content(
    "Chores",
    EventTime(date(2027, 1, 4)),
    EventTime(date(2027, 1, 5)),
    recurrence=("RRULE:FREQ=DAILY;COUNT=9",),
    overrides=(
        Override(EventTime(date(2027, 1, 5))),
        Override(EventTime(date(2027, 1, 6)), replace(ALL_DAY, title="Moved")),
    ),
)
CONTENTS = {
    "timed": event("Émile, a;b\\c", description="one\ntwo", location="Room 1, Floor 2"),
    "tokyo": event("Tokyo", tz="Asia/Tokyo", shows_busy=False),
    "utc": event("UTC", tz="UTC"),
    "all_day": ALL_DAY,
    "series": series(),
    "series_other": series("Other", moved_to=14, cancelled=27),
    "series_plain": event("Plain", day=6, recurrence=("RRULE:FREQ=WEEKLY",)),
    "series_all_day": DAILY,
}


@pytest.mark.parametrize("name", CONTENTS)
def test_create_stores_exactly_what_was_asked(side, name):
    _, provider, cal = side
    made = provider.create(cal, "abcde", CONTENTS[name], MARKER)
    assert content_hash(made.content) == content_hash(CONTENTS[name])
    assert made.marker == MARKER and made.id == "abcde" and not made.other_attendees
    assert provider.fetch(cal, None, {}).events == [made]


@pytest.mark.parametrize("before", CONTENTS)
@pytest.mark.parametrize("after", CONTENTS)
def test_any_event_can_be_changed_into_any_other(side, before, after):
    _, provider, cal = side
    made = provider.create(cal, "abcde", CONTENTS[before], MARKER)
    changed = provider.update(cal, "abcde", CONTENTS[after], None, made.etag)
    assert content_hash(changed.content) == content_hash(CONTENTS[after])
    assert changed.marker == MARKER  # left alone when not given
    if before != after:
        assert changed.etag != made.etag


def test_conditions(side):
    _, provider, cal = side
    made = provider.create(cal, "abcde", series(), None)
    with pytest.raises(AlreadyExists):
        provider.create(cal, "abcde", event(), None)
    newer = provider.update(cal, "abcde", series("New", moved_to=14), None, made.etag)
    with pytest.raises(EtagMismatch):
        provider.update(cal, "abcde", event(), None, made.etag)
    with pytest.raises(EtagMismatch):
        provider.delete(cal, "abcde", made.etag)
    provider.delete(cal, "abcde", newer.etag)
    for call in (
        lambda: provider.get(cal, "abcde"),
        lambda: provider.delete(cal, "abcde", newer.etag),
        lambda: provider.update(cal, "abcde", event(), None, newer.etag),
    ):
        with pytest.raises(NotFound):
            call()


def test_a_failed_write_is_not_repeated_unless_it_was_throttled(side):
    server, provider, cal = side
    provider.list_calendars()
    if cal == CAL:
        provider._zone(cal)

    def writes():
        return [m for m, _ in server.requests if m in ("PUT", "POST")]

    server.failures = [requests.ReadTimeout("x")]
    with pytest.raises(ProviderError) as e:
        provider.create(cal, "abcde", event(), None)
    assert not isinstance(e.value, Rejected) and len(writes()) == 1
    server.failures = [respond(400)]
    with pytest.raises(Rejected):
        provider.create(cal, "abcde", event(), None)
    server.failures = [respond(429)]
    provider.create(cal, "abcde", event(), None)
    assert len(writes()) == 4


def test_google_reports_a_half_written_series_as_uncertain():
    server, provider, cal = make("google")
    real = server.handle

    def handle(method, url, kwargs):
        return respond(400) if method == "PATCH" else real(method, url, kwargs)

    server.handle = handle
    with pytest.raises(ProviderError) as e:
        provider.create(cal, "abcde", series(), None)
    assert not isinstance(e.value, Rejected)


@pytest.mark.parametrize("lag", ["missing", "old version"])
def test_google_writes_survive_slow_reads(lag):
    """Seen on real Google: an event just written is reported missing, or in its old form."""
    server, provider, cal = make("google")
    real = server.handle
    previous: dict[str, dict] = {}
    fresh: set[str] = set()

    def handle(method, url, kwargs):
        name = url.rsplit("/events/", 1)[-1].split("/")[0] if "/events/" in url else None
        if method != "GET":
            target = name or (kwargs.get("json") or {}).get("id")
            if old := server.find(target):
                previous[target] = old
            fresh.add(target)
        elif name in fresh:  # the first read after a write gets the wrong answer
            fresh.discard(name)
            if lag == "missing" or name not in previous:
                return respond(404)
            if "/instances" not in url:
                return respond(body=previous[name])
        return real(method, url, kwargs)

    server.handle = handle
    made = provider.create(cal, "abcde", series(), MARKER)
    assert content_hash(made.content) == content_hash(series())
    server.handle = real
    made = provider.get(cal, "abcde")
    server.handle = handle
    changed = provider.update(cal, "abcde", series("New", moved_to=14), None, made.etag)
    assert content_hash(changed.content) == content_hash(series("New", moved_to=14))


def test_google_series_change_is_never_lost_to_a_slow_read():
    server, provider, cal = make("google")
    provider.create(cal, "abcde", series(), None)
    token = provider.fetch(cal, None, {}).token
    made = provider.get(cal, "abcde")
    old = server.find("abcde")
    provider.update(cal, "abcde", series("New"), None, made.etag)
    real = server.handle
    for answer in (respond(404), respond(body=old)):

        def handle(method, url, kwargs, answer=answer):
            return answer if url.endswith("/events/abcde") else real(method, url, kwargs)

        server.handle = handle
        if answer.status_code == 404:
            with pytest.raises(ProviderError, match="catching up"):
                provider.fetch(cal, token, {})
        else:
            assert provider.fetch(cal, token, {}).events[0].content.title == "New"


def test_icloud_edit_keeps_everything_calsync_does_not_manage():
    server, provider, cal = make("icloud")
    alarm = "BEGIN:VALARM\nACTION:DISPLAY\nTRIGGER:-PT15M\nEND:VALARM"
    server.put(
        cal, "e",
        "SUMMARY:Old\nDTSTART:20270104T090000Z\nDURATION:PT1H\nLOCATION:Here\nSEQUENCE:4\n"
        f"X-APPLE-STRUCTURED-LOCATION:geo:1,2\nURL:https://x.example\nCATEGORIES:Fun\n{alarm}",
    )  # fmt: skip
    old = provider.get(cal, "e")
    provider.update(cal, "e", replace(old.content, title="New"), None, old.etag)
    text = server.files[cal]["e"][1]
    for kept in ("VALARM", "-PT15M", "URL:https://x.example", "CATEGORIES:Fun", "geo:1,2"):
        assert kept in text
    assert "SUMMARY:New" in text and "SEQUENCE:5" in text
    old = provider.get(cal, "e")
    assert old.updated > datetime.now(UTC) - timedelta(minutes=5)
    provider.update(cal, "e", replace(old.content, location="There"), None, old.etag)
    assert "geo:1,2" not in server.files[cal]["e"][1]


def test_icloud_never_touches_an_invitation():
    server, provider, cal = make("icloud")
    server.put(cal, "e", "DTSTART:20270104T090000Z\nATTENDEE:mailto:bo@example.com")
    etag = provider.get(cal, "e").etag
    with pytest.raises(Rejected):
        provider.update(cal, "e", event(), None, etag)
    with pytest.raises(Rejected):
        provider.delete(cal, "e", etag)
    assert "e" in server.files[cal]


# --- the write lock -----------------------------------------------------------------------------


def test_lock_allows_test_calendars_only(side):
    server, provider, cal = side
    locked = Guarded(provider, "calsync test")
    made = provider.create(cal, "abcde", event(), None)
    before = len([m for m, _ in server.requests if m not in ("GET", "PROPFIND", "REPORT")])
    for call in (
        lambda: locked.create(cal, "other", event(), None),
        lambda: locked.update(cal, "abcde", event("X"), None, made.etag),
        lambda: locked.delete(cal, "abcde", made.etag),
        lambda: locked.restore(cal, "other", Saved(made, {})),
        lambda: locked.create_calendar("Family", "n"),
    ):
        with pytest.raises(Rejected, match="locked"):
            call()
    after = len([m for m, _ in server.requests if m not in ("GET", "PROPFIND", "REPORT")])
    assert before == after
    with pytest.raises(AttributeError):
        _ = locked.share

    if cal == CAL:
        server.calendars[0]["summary"] = "calsync test"
    else:
        server.calendars[cal] = "calsync test A"
        provider._titles = None  # looked up once per run
    open_ = Guarded(provider, "calsync test")
    open_.delete(cal, "abcde", made.etag)


def test_a_real_calendar_is_unlocked_only_under_its_own_title(side):
    _, provider, cal = side
    title = "Me" if cal == CAL else "Home"
    locked = Guarded(provider, "calsync test")
    assert locked.approve(cal, "Family") == title
    with pytest.raises(Rejected, match="locked"):
        locked.create(cal, "abcde", event(), None)
    assert locked.approve(cal, title) is None
    locked.create(cal, "abcde", event(), None)
    with pytest.raises(Rejected, match="locked"):
        locked.create("hol" if cal == CAL else "ABC-1", "abcde", event(), None)


# --- the whole thing, end to end ------------------------------------------------------------------


@pytest.fixture
def linked():
    g_server, google, _ = make("google")
    i_server, icloud, _ = make("icloud")
    config = parse_config(
        {
            "lookback_days": 36500,
            "calendars": {
                "g": {"provider": "google", "id": CAL},
                "a": {"provider": "icloud", "id": "home"},
                "b": {"provider": "icloud", "id": "ABC-1"},
            },
            "routes": [
                {"from": "a", "to": "g"},
                {"from": "b", "to": "g"},
                {"from": "g", "choose": [{"if_title_contains": "#b", "to": "b"}, {"default": "a"}]},
            ],
        }
    )
    engine = Engine(config, {"google": google, "icloud": icloud}, Ledger())

    def sync():
        report = engine.run(apply=True)
        assert report.ok, report.alerts
        assert engine.run(apply=True).applied == 0
        return report

    return sync, google, icloud, g_server, i_server


@pytest.mark.parametrize("name", CONTENTS)
def test_every_kind_of_event_goes_both_ways(linked, name):
    sync, google, icloud, _, _ = linked
    content = CONTENTS[name]
    icloud.create("home", "from-apple", content, None)
    google.create(CAL, "fromgoogle", replace(content, title="G #b"), None)
    sync()
    (copy,) = [e for e in google.fetch(CAL, None, {}).events if e.id != "fromgoogle"]
    (back,) = icloud.fetch("ABC-1", None, {}).events
    assert content_hash(copy.content) == content_hash(content)
    assert content_hash(back.content) == content_hash(replace(content, title="G #b"))

    google.update(CAL, copy.id, series("Edited in Google", moved_to=16), None, copy.etag)
    icloud.update("ABC-1", back.id, series("Edited on Apple #b"), None, back.etag)
    sync()
    origin = icloud.get("home", "from-apple")
    assert content_hash(origin.content) == content_hash(series("Edited in Google", moved_to=16))
    origin = google.get(CAL, "fromgoogle")
    assert content_hash(origin.content) == content_hash(series("Edited on Apple #b"))

    google.delete(CAL, copy.id, google.get(CAL, copy.id).etag)
    google.delete(CAL, "fromgoogle", origin.etag)
    sync()
    assert google.fetch(CAL, None, {}).events == []
    assert icloud.fetch("home", None, {}).events == icloud.fetch("ABC-1", None, {}).events == []


# --- commands ---------------------------------------------------------------------------------


@pytest.fixture
def app(tmp_path, monkeypatch):
    g_server, google, _ = make("google")
    i_server, icloud, _ = make("icloud")
    i_server.calendars["home"] = "calsync test A"
    providers = {"google": google, "icloud": icloud}
    monkeypatch.setattr(Accounts, "connect", lambda self, kinds: providers)
    monkeypatch.setattr(
        Accounts,
        "connect_writable",
        lambda self, kinds: {k: Guarded(p, "calsync test") for k, p in providers.items()},
    )
    monkeypatch.setattr(Accounts, "google_setup", lambda self: (google, "bot@example.com"))
    path = tmp_path / "config.test.yaml"

    def configure(**google_calendar):
        path.write_text(
            yaml.safe_dump(
                {
                    "calendars": {
                        "a": {"provider": "icloud", "id": "home"},
                        "g": {"provider": "google", **google_calendar},
                    },
                    "pairs": [["a", "g"]],
                }
            )
        )

    def run(*args):
        return cli.main(["--config", str(path), "--data", str(tmp_path / "data"), *args])

    return run, configure, tmp_path / "data", g_server, i_server, icloud


def test_apply_is_refused_for_real_calendars(app, capsys):
    run, configure, data, g_server, _, icloud = app
    icloud.create("home", "e", event(day=28), None)
    configure(id=CAL)
    assert run("sync", "--apply") == cli.SETUP
    assert "Locked: g" in capsys.readouterr().err
    assert g_server.items == [] and not data.exists()


def test_setup_then_apply(app, capsys):
    run, configure, data, g_server, _, icloud = app
    icloud.create("home", "e", event("SECRET", day=28, recurrence=("RRULE:FREQ=DAILY",)), None)
    configure(create_as="Family")
    assert run("google-setup") == cli.SETUP
    assert len(g_server.calendars) == 2 and g_server.shared == []

    configure(create_as="calsync test")
    assert run("google-setup") == cli.OK
    assert run("google-setup") == cli.OK  # safe to repeat
    (made,) = g_server.calendars[2:]
    assert made["summary"] == "calsync test" and made["description"] == "calsync:g"
    assert set(g_server.shared) == {(made["id"], "bot@example.com", "writer")}

    g_server.id = made["id"]
    capsys.readouterr()
    assert run("sync", "--apply") == cli.OK
    out = capsys.readouterr().out
    assert "Backed up" in out and "1 steps done" in out and "SECRET" not in out
    assert len(g_server.items) == 1
    assert run("sync", "--apply") == cli.OK
    out = capsys.readouterr().out
    assert "Backed up" not in out and "0 steps done" in out
    assert (data / "ledger-config.test.sqlite").stat().st_mode & 0o077 == 0
    assert (data / "backups-config.test").exists()

    (data / "ledger-config.test.sqlite").unlink()
    assert run("sync") == cli.ATTENTION
    assert "ledger is missing" in capsys.readouterr().err
    assert run("google-setup") == cli.OK
    assert run("rebuild") == cli.OK
    assert "1 copies linked" in capsys.readouterr().out
    assert run("sync", "--apply") == cli.OK
    assert "0 steps done" in capsys.readouterr().out


def test_review(app, capsys):
    run, configure, _, g_server, _, icloud = app
    g_server.calendars[0]["summary"] = "calsync test"
    configure(id=CAL)
    google = make("google")[1]
    google.http.session = g_server
    for n, day in (("same1", 27), ("other", 28)):
        content = event(n, day=day, recurrence=("RRULE:FREQ=DAILY",))
        icloud.create("home", n, content, None)
        google.create(CAL, "googl" + n[0], content, None)
    assert run("review") == cli.OK
    out = capsys.readouterr().out
    assert "2 waiting" in out
    codes = [line[:6] for line in out.splitlines() if line.endswith(":")]
    assert run("review", "--same", "zzz") == cli.SETUP
    assert run("review", "--same", codes[0], "--different", codes[0]) == cli.SETUP
    first_is_same = out.index("same1") < out.index("other")
    same, other = codes if first_is_same else reversed(codes)
    assert run("review", "--same", same, "--different", other) == cli.OK
    assert "0 waiting" in capsys.readouterr().out
    assert run("sync", "--apply") == cli.OK
    titles = sorted(e.content.title for e in google.fetch(CAL, None, {}).events)
    assert titles == ["other", "other", "same1"]
    assert run("sync", "--apply") == cli.OK
    assert "0 steps done" in capsys.readouterr().out


def test_only_one_run_at_a_time(app, capsys):
    import argparse

    run, configure, data, _, _, _ = app
    configure(id=CAL)
    args = argparse.Namespace(config=data.parent / "config.test.yaml", data=data)
    with cli._open_ledger(args):
        assert run("review") == cli.SETUP
    assert "already running" in capsys.readouterr().err


def test_backup_is_due_once_a_day(tmp_path):
    now = datetime(2027, 1, 1, tzinfo=UTC)
    config = parse_config(
        {
            "calendars": {
                "a": {"provider": "icloud", "id": "home"},
                "b": {"provider": "icloud", "id": "ABC-1"},
            },
            "pairs": [["a", "b"]],
        }
    )
    assert is_due(tmp_path / "none", now)
    back_up(config, {"icloud": make("icloud")[1]}, Ledger(), tmp_path, now)
    (tmp_path / "2027-01-02T120000Z.partial").mkdir()
    assert not is_due(tmp_path, now + timedelta(hours=23))
    assert is_due(tmp_path, now + timedelta(hours=25))


def test_service_account_is_required_for_writing(tmp_path):
    accounts = Accounts(tmp_path, tmp_path / ".env")
    with pytest.raises(SetupError, match="google_service.json is missing"):
        accounts.connect_writable(["google"])
    server = GoogleServer()
    service = GoogleProvider(server, write=True, service=True)
    assert service.list_calendars() == []
    with pytest.raises(Rejected, match="google-setup"):
        service.create_calendar("calsync test", "g")
    assert server.requests == []

"""Turning real calendars on one at a time, taking copies out, and restoring from backups."""

import json
from dataclasses import replace

import pytest
import yaml
from conftest import A, B, G, World, event, series
from test_writing import CAL, MARKER, make

from calsync import cli, undo
from calsync.accounts import Accounts
from calsync.backup import back_up
from calsync.config import ConfigError, describe, parse_config
from calsync.ledger import Ledger
from calsync.model import Key, content_hash
from calsync.planner import Match
from calsync.providers.base import Guarded
from calsync.restore import carry_out, plan_restore

ROUTES = {
    "pairs": [[A, G]],
    "routes": [{"from": B, "to": "g_two", "writeback": False}],
}


# --- the approved list ------------------------------------------------------------------------


def config_with(write_to):
    names = {A: "icloud", B: "icloud", G: "google", "g_two": "google"}
    calendars = {n: {"provider": p, "id": f"id-{n}"} for n, p in names.items()}
    return parse_config({"calendars": calendars, **ROUTES, "write_to": write_to})


@pytest.mark.parametrize(
    ("write_to", "on"),
    [
        ({}, set()),
        ({"g_two": "Two"}, {B}),
        ({G: "All"}, set()),  # a two-way pair also writes to the Apple side
        ({A: "Home"}, set()),
        ({A: "Home", G: "All"}, {A, G}),
    ],
)
def test_a_route_is_on_only_if_everything_it_writes_to_is_approved(write_to, on):
    config = config_with(write_to)
    active = config.active()
    assert {r.source for r in active.routes} == on
    assert set(active.calendars) == {c for r in active.routes for c in (r.source, *r.targets)}
    assert describe(config).count("    ON") == len(active.routes)
    assert config.active(["g_two"]).route_between(B, "g_two") is None


@pytest.mark.parametrize("bad", [{"nope": "X"}, {G: ""}, {G: None}, ["g_all"]])
def test_write_to_mistakes_are_reported(bad):
    with pytest.raises(ConfigError):
        config_with(bad)
    with pytest.raises(ConfigError, match="create_as"):
        parse_config(
            {
                "calendars": {
                    "i": {"provider": "icloud", "id": "x"},
                    "g": {"provider": "google", "create_as": "Family"},
                },
                "pairs": [["i", "g"]],
                "write_to": {"g": "Other"},
            }
        )


def test_turning_a_route_off_leaves_its_events_alone_and_on_again_catches_up():
    w = World(ROUTES)
    w.put(A, "a", event("Home"))
    w.put(B, "b", event("Family", day=11))
    w.sync()
    full = w.config
    w.config = replace(full, write_to={A: "x", G: "y"}).active()
    w.edit(B, "b", title="Family 2")
    w.delete("g_two", w.only("g_two"))
    w.edit(A, "a", title="Home 2")
    report = w.sync()
    assert report.ok and w.titles(G) == ["Home 2"]
    assert w.titles("g_two") == [] and w.titles(B) == ["Family 2"]
    w.config = full
    w.sync()
    assert w.titles("g_two") == w.titles(B) == ["Family 2"]
    w.assert_settled()


# --- undo -----------------------------------------------------------------------------------


def take_out(w, targets, ledger=None):
    ledger = ledger or w.ledger
    plan = undo.plan_undo(w.config, w.providers, ledger, targets)
    return plan, undo.carry_out(plan, w.config, w.providers, ledger, targets)


def pair(contents):
    w = World({"pairs": [[A, G]]})
    for n, content in enumerate(contents):
        w.put(A if n % 2 else G, f"e{n}", content)
    w.sync()
    return w


@pytest.mark.parametrize("lost_ledger", [False, True])
def test_undo_removes_exactly_the_copies_and_they_stay_gone(lost_ledger):
    w = pair([event(f"E{n}", day=n + 5) for n in range(8)] + [series()])
    if lost_ledger:
        w.lose_ledger()
        w.engine._bind_calendars(create=False, alerts=[])
    plan, done = take_out(w, [A, G])
    assert done == 9 and plan.keep == []
    assert set(w.events(G)) == {"e0", "e2", "e4", "e6", "e8"}
    assert set(w.events(A)) == {"e1", "e3", "e5", "e7"}
    before = w.writes()
    full = w.config
    w.config = full.active(w.ledger.undone())
    assert w.config.routes == ()
    w.sync()
    assert w.writes() == before
    # Allowed again: everything comes back once, although Google refuses the old ids.
    w.ledger.clear_undone([A, G])
    w.config = full
    w.sync()
    assert len(w.events(A)) == len(w.events(G)) == 9
    w.assert_settled()


def test_undo_in_one_calendar_leaves_other_routes_working():
    w = World(ROUTES)
    w.put(A, "a", event("Home"))
    w.put(B, "b", event("Family", day=11))
    w.sync()
    assert take_out(w, ["g_two"])[1] == 1
    w.config = w.config.active(w.ledger.undone())
    w.edit(A, "a", title="Home 2")
    assert w.sync().ok
    assert w.titles(G) == ["Home 2"] and w.titles("g_two") == [] and w.titles(B) == ["Family"]


def test_undo_keeps_anything_that_could_be_the_only_version():
    w = pair([event("Original gone", day=6), event("Edited", day=7), event("Guests", day=8)])
    by_title = {e.content.title: (cal, i) for cal in (A, G) for i, e in w.events(cal).items()
                if e.marker}  # fmt: skip
    w.delete(G, "e0")
    w.edit(*by_title["Edited"], title="Edited since")
    cal, i = by_title["Guests"]
    w.put(cal, i, event("Guests", day=8), other_attendees=True)
    plan, done = take_out(w, [A, G])
    assert done == 0 and plan.remove == []
    assert sorted(reason.split()[1] for _, reason in plan.keep) == ["has", "has", "original"]
    assert len(w.events(A)) == 3


def test_undo_keeps_an_event_a_person_made_and_linked():
    w = World({"pairs": [[A, G]]})
    w.put(A, "mine", event())
    w.put(G, "alsomine", event())
    w.engine.link_match(Match(Key(A, "mine"), Key(G, "alsomine")))
    w.sync()
    w.edit(A, "mine", title="Renamed")  # makes calsync write to it, and so mark it
    w.sync()
    assert w.events(G)["alsomine"].marker
    plan, done = take_out(w, [A, G])
    assert done == 0 and "yourself" in plan.keep[0][1]
    assert set(w.events(G)) == {"alsomine"}


def test_undo_interrupted_part_way_never_deletes_an_original():
    from calsync.providers.fake import Killed

    w = pair([event(f"E{n}", day=n + 5) for n in range(4)])
    calls = iter(range(99))

    def die():
        if next(calls) == 1:
            raise Killed

    w.google.after_write = w.icloud.after_write = die
    with pytest.raises(Killed):
        take_out(w, [A, G])
    w.google.after_write = w.icloud.after_write = lambda: None
    full = w.config
    w.config = full.active(w.ledger.undone())
    w.sync()
    w.config = full
    take_out(w, [A, G])
    assert set(w.events(G)) == {"e0", "e2"} and set(w.events(A)) == {"e1", "e3"}


def test_undo_reports_what_it_could_not_remove():
    w = pair([event()])
    w.icloud.broken = {w.only(A)}
    plan, done = take_out(w, [A])
    assert done == 0 and "could not be removed" in plan.keep[0][1]


# --- restore ----------------------------------------------------------------------------------


@pytest.fixture(params=["google", "icloud"])
def backed_up(request, tmp_path):
    server, provider, cal = make(request.param)
    for name, content in (("gone1", event("Gone")), ("gone2", series("Weekly")),
                          ("kept1", event("Kept")), ("edit1", event("Before"))):  # fmt: skip
        provider.create(cal, name, content, None)
    provider.create(cal, "abcde", event("A copy"), replace(MARKER, target="x"))
    config = parse_config(
        {
            "calendars": {
                "x": {"provider": request.param, "id": cal},
                "y": {"provider": "icloud", "id": "unused"},
            },
            "pairs": [["x", "y"]],
        }
    )
    config = replace(config, calendars={"x": config.calendars["x"]})
    folder = back_up(config, {request.param: provider}, Ledger(), tmp_path).folder
    files = {f.suffix[1:]: f.read_text() for f in folder.iterdir()}
    for name in ("gone1", "gone2", "abcde"):
        provider.delete(cal, name, provider.get(cal, name).etag)
    provider.update(cal, "edit1", event("After"), None, provider.get(cal, "edit1").etag)
    return server, provider, cal, files


def titles(provider, cal):
    return sorted(e.content.title for e in provider.fetch(cal, None, {}).events)


def test_restore_puts_back_what_is_missing_once(backed_up):
    _, provider, cal, files = backed_up
    plan = plan_restore(provider, "x", cal, files)
    assert (len(plan.add), plan.change, plan.differs, plan.copies) == (2, [], 1, 1)
    assert carry_out(plan, provider, "x", cal) == 2 and plan.skipped == []
    assert titles(provider, cal) == ["After", "Gone", "Kept", "Weekly"]
    events = {e.content.title: e for e in provider.fetch(cal, None, {}).events}
    assert content_hash(events["Weekly"].content) == content_hash(series("Weekly"))
    assert plan_restore(provider, "x", cal, files).add == []
    # Deleted once more, it can be put back once more.
    provider.delete(cal, events["Gone"].id, events["Gone"].etag)
    plan = plan_restore(provider, "x", cal, files, title="gone")
    assert carry_out(plan, provider, "x", cal) == 1
    assert titles(provider, cal) == ["After", "Gone", "Kept", "Weekly"]


def test_restore_puts_back_old_versions_only_when_asked(backed_up):
    _, provider, cal, files = backed_up
    plan = plan_restore(provider, "x", cal, files, changed=True, title="before")
    assert carry_out(plan, provider, "x", cal) == 1
    assert titles(provider, cal) == ["Before", "Kept"]


def test_restored_events_sync_as_new_originals():
    w = World({"pairs": [[A, G]]})
    w.put(A, "a", event("Lost"))
    w.sync()
    w.delete(A, "a")
    w.sync()
    assert w.titles(G) == []
    w.put(A, "restored", event("Lost"))
    w.sync()
    assert w.titles(A) == w.titles(G) == ["Lost"]
    w.assert_settled()


def test_icloud_restore_keeps_alarms_but_never_guests():
    server, provider, cal = make("icloud")
    zone = "BEGIN:VTIMEZONE\nTZID:America/New_York\nBEGIN:STANDARD\nDTSTART:19701101T020000\nTZOFFSETFROM:-0400\nTZOFFSETTO:-0500\nEND:STANDARD\nEND:VTIMEZONE"
    alarm = "BEGIN:VALARM\nACTION:DISPLAY\nDESCRIPTION:x\nTRIGGER:-PT15M\nEND:VALARM"
    server.put(
        cal,
        "f1",
        f"UID:one\nSUMMARY:Mine\nDTSTART;TZID=America/New_York:20270104T090000\nURL:https://example.com\n{alarm}",
        zone=zone,
    )
    server.put(
        cal,
        "f2",
        "UID:two\nSUMMARY:Party\nDTSTART:20270105T090000Z\nORGANIZER:mailto:bo@example.com\nATTENDEE:mailto:bo@example.com",
    )
    server.put(cal, "f3", "UID:three\nSUMMARY:Broken\nDTSTART:garbage")
    files = provider.export(cal)
    server.files[cal].clear()
    plan = plan_restore(provider, "x", cal, files)
    assert [s.split(":")[0] for s in plan.skipped] == ["three"]
    assert carry_out(plan, provider, "x", cal) == 2
    texts = {("Mine" if "Mine" in t else "Party"): t for _, t in server.files[cal].values()}
    assert "BEGIN:VALARM" in texts["Mine"] and "example.com" in texts["Mine"]
    assert "UID:one" in texts["Mine"] and "TZID:America/New_York" in texts["Mine"]
    assert "ATTENDEE" not in texts["Party"] and "UID:two" not in texts["Party"]
    assert len(server.files[cal]) == 2 and plan_restore(provider, "x", cal, files).add == []


def test_google_restore_keeps_privacy_and_reminders_but_never_guests():
    server, provider, cal = make("google")
    times = {
        "start": {"dateTime": "2027-01-04T09:00:00Z"},
        "end": {"dateTime": "2027-01-04T10:00:00Z"},
    }
    server.put("abc12", summary="Party", visibility="private", colorId="5",
               reminders={"useDefault": False}, attendees=[{"email": "bo@example.com"}], **times)  # fmt: skip
    files = provider.export(cal)
    assert json.loads(files["json"])["items"][0]["attendees"]
    server.items.clear()
    plan = plan_restore(provider, "x", cal, files)
    assert plan.add[0].event.other_attendees
    assert carry_out(plan, provider, "x", cal) == 1
    (item,) = server.items
    assert (item["visibility"], item["colorId"]) == ("private", "5")
    assert item["reminders"] == {"useDefault": False} and "attendees" not in item


# --- commands -----------------------------------------------------------------------------------


@pytest.fixture
def app(tmp_path, monkeypatch):
    """Real-looking calendars: Home and Family & Friends on Apple, Me on Google."""
    g_server, google, _ = make("google")
    i_server, icloud, _ = make("icloud")
    providers = {"google": google, "icloud": icloud}
    monkeypatch.setattr(Accounts, "connect", lambda self, kinds: providers)

    def writable(self, kinds):
        icloud._titles = None
        return {k: Guarded(providers[k], "calsync test") for k in kinds}

    monkeypatch.setattr(Accounts, "connect_writable", writable)
    path = tmp_path / "config.yaml"

    def configure(write_to, writeback=False):
        path.write_text(
            yaml.safe_dump(
                {
                    "lookback_days": 36500,
                    "calendars": {
                        "home": {"provider": "icloud", "id": "home"},
                        "family": {"provider": "icloud", "id": "ABC-1"},
                        "me": {"provider": "google", "id": CAL},
                        "later": {"provider": "google", "id": "not-shared"},
                    },
                    "routes": [
                        {"from": "home", "to": "me", "writeback": writeback},
                        {"from": "family", "to": "later"},
                    ],
                    "write_to": write_to,
                }
            )
        )

    def run(*args):
        return cli.main(["--config", str(path), "--data", str(tmp_path / "data"), *args])

    icloud.create("home", "e", event("SECRET"), None)
    return run, configure, tmp_path / "data", g_server, i_server, icloud


def writes(server):
    return [m for m, _ in server.requests if m in ("POST", "PATCH", "PUT", "DELETE")]


def test_one_real_calendar_is_turned_on_and_the_rest_stay_locked(app, capsys):
    run, configure, _, g_server, i_server, _ = app
    before = len(writes(i_server))
    configure({})
    assert run("sync", "--apply") == cli.SETUP
    configure({"me": "Wrong title"})
    assert run("sync", "--apply") == cli.SETUP
    assert 'called "Me"' in capsys.readouterr().err
    assert writes(g_server) == []
    configure({"me": "Me"})
    assert run("sync") == cli.OK
    assert "1 create" in capsys.readouterr().out and writes(g_server) == []
    assert run("sync", "--apply") == cli.OK
    assert len(g_server.items) == 1 and len(writes(i_server)) == before
    assert "not-shared" not in str(g_server.requests)


def test_a_calendar_is_backed_up_before_it_is_first_written_to(app, capsys):
    run, configure, data, _, _, _ = app
    configure({"me": "Me"})
    assert run("sync", "--apply") == cli.OK
    assert run("sync", "--apply") == cli.OK
    (folder,) = (data / "backups").iterdir()
    (folder / "me.ics").unlink()
    (folder / "me.json").unlink()
    assert run("sync", "--apply") == cli.OK
    assert len(list((data / "backups").iterdir())) == 2


def test_undo_command(app, capsys):
    run, configure, _, g_server, i_server, _ = app
    configure({"me": "Me"})
    run("sync", "--apply")
    assert run("undo", "--in", "later") == cli.SETUP
    assert run("undo") == cli.OK
    assert "Would remove 1" in capsys.readouterr().out
    assert run("undo", "--apply") == cli.OK
    out = capsys.readouterr().out
    assert "Backed up" in out and "Removed 1" in out and "SECRET" not in out
    assert g_server.items[0]["status"] == "cancelled" and set(i_server.files["home"]) == {"e"}
    assert run("sync", "--apply") == cli.SETUP
    assert "undo turned everything off" in capsys.readouterr().err
    assert run("undo", "--cancel") == cli.OK
    assert run("sync", "--apply") == cli.OK
    assert [i["status"] for i in g_server.items].count("confirmed") == 1


def test_restore_command(app, capsys):
    run, configure, data, _, i_server, icloud = app
    configure({"me": "Me"})
    assert run("backup") == cli.ATTENTION  # "later" is not shared
    configure({"me": "Me", "home": "Home"})
    assert run("sync", "--apply") == cli.OK
    (folder,) = (data / "backups").iterdir()
    icloud.delete("home", "e", icloud.get("home", "e").etag)
    capsys.readouterr()
    assert run("restore") == cli.OK
    assert f"{folder.name}: home, me" in capsys.readouterr().out
    base = ("restore", folder.name, "--calendar")
    assert run(*base, "nope") == cli.SETUP
    assert run("restore", "../backups", "--calendar", "home") == cli.SETUP
    assert run(*base, "home") == cli.OK
    out = capsys.readouterr().out
    assert "Would put back 1" in out and "SECRET" not in out
    assert i_server.files["home"] == {}
    configure({"me": "Me"})
    assert run(*base, "home", "--apply") == cli.SETUP
    configure({"me": "Me", "home": "Home"})
    assert run(*base, "home", "--apply", "--titles") == cli.OK
    assert 'missing: "SECRET"' in capsys.readouterr().out
    assert len(i_server.files["home"]) == 1


def test_setup_covers_only_approved_calendars(app, monkeypatch, capsys):
    run, configure, _, g_server, _, _ = app
    google = make("google")[1]
    google.http.session = g_server
    monkeypatch.setattr(Accounts, "google_setup", lambda self: (google, "bot@example.com"))
    configure({})
    assert run("google-setup") == cli.SETUP
    configure({"me": "Other"})
    assert run("google-setup") == cli.SETUP
    assert g_server.shared == []
    configure({"me": "Me"})
    assert run("google-setup") == cli.OK
    assert g_server.shared == [(CAL, "bot@example.com", "writer")]


def test_locations_can_come_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("CALSYNC_DATA", str(tmp_path / "d"))
    monkeypatch.setenv("CALSYNC_CONFIG", str(tmp_path / "c.yaml"))
    args = cli._parser().parse_args(["routes"])
    assert (args.data, args.config) == (tmp_path / "d", tmp_path / "c.yaml")
    assert cli._parser().parse_args(["--data", "x", "routes"]).data.name == "x"

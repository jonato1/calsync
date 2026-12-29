"""Handoff sections 6 and 9: failure handling."""

from dataclasses import replace

import pytest
from conftest import TOPOLOGIES, A, B, G, World, event, series

from calsync.engine import Engine, LedgerMissing
from calsync.ledger import Ledger, LedgerError
from calsync.providers.base import NotFound, ProviderError
from calsync.providers.fake import Killed


def fill(w, cal, count, start=0):
    for i in range(start, start + count):
        w.put(cal, f"e{i}", event(f"Event {i}", day=5 + i % 20, hour=1 + i % 22))


# --- dry run ----------------------------------------------------------------------------------


def test_dry_run_is_the_default_and_changes_nothing(world):
    w = world("one_to_one")
    w.put(A, "a", event())
    before = list(w.ledger.db.iterdump())
    report = w.engine.run(now=w.clock.now)
    assert len(report.plan.actions) == 1
    assert w.writes() == 0
    assert list(w.ledger.db.iterdump()) == before


# --- crash safety -----------------------------------------------------------------------------


def scenario(w, origin, mirror):
    """Every kind of write in one run: create, update, delete, write back, re-create."""
    for name in ("edit_o", "edit_m", "del_o", "del_m", "del_o_edit_m", "keep1", "keep2"):
        w.put(origin, name, event(name, day=10 + len(name)))
    for name in ("s_edit_o", "s_edit_m", "s_del_o_edit_m"):
        w.put(origin, name, series(name))
    w.sync()
    mirrors = {e.content.title: i for i, e in w.events(mirror).items()}

    def change(cal, event_id, name):
        w.put(cal, event_id, series(f"{name}!", moved_to=16, cancelled=27))

    w.edit(origin, "edit_o", title="edit_o!")
    w.edit(mirror, mirrors["edit_m"], title="edit_m!")
    w.delete(origin, "del_o")
    w.delete(mirror, mirrors["del_m"])
    w.delete(origin, "del_o_edit_m")
    w.edit(mirror, mirrors["del_o_edit_m"], title="del_o_edit_m!")
    change(origin, "s_edit_o", "s_edit_o")
    change(mirror, mirrors["s_edit_m"], "s_edit_m")
    w.delete(origin, "s_del_o_edit_m")
    change(mirror, mirrors["s_del_o_edit_m"], "s_del_o_edit_m")
    w.put(origin, "new", event("new", day=25))
    w.put(origin, "s_new", series("s_new"))
    w.put(mirror, "local", event("local", day=26))


CHANGED = ["s_del_o_edit_m!", "s_edit_m!", "s_edit_o!"]
EXPECTED = sorted(
    ["del_o_edit_m!", "edit_m!", "edit_o!", "keep1", "keep2", "new", "s_new", *CHANGED]
)


@pytest.mark.parametrize("moment", ["before_write", "after_write"])
@pytest.mark.parametrize(
    "topology, origin, mirror, other",
    [("one_to_many", G, A, B), ("fan_to_google", A, G, "g_two")],
)
def test_killed_at_every_write_then_rerun(topology, origin, mirror, other, moment, tmp_path):
    kills = 0
    for nth in range(1, 100):
        path = tmp_path / f"{nth}.sqlite"
        w = World(TOPOLOGIES[topology], path=path)
        scenario(w, origin, mirror)
        remaining = [nth]

        def die(remaining=remaining):
            remaining[0] -= 1
            if remaining[0] == 0:
                raise Killed

        for p in w.providers.values():
            setattr(p, moment, die)
        try:
            w.sync(allow_deletes=w.config.calendars)
        except Killed:
            kills += 1
            w.ledger.close()
            w.ledger = Ledger(path)
        else:
            break  # fewer writes than nth: every write has been covered
        finally:
            for p in w.providers.values():
                setattr(p, moment, lambda: None)
        w.sync(allow_deletes=w.config.calendars)
        assert w.titles(origin) == EXPECTED, nth
        assert w.titles(mirror) == sorted([*EXPECTED, "local"]), nth
        assert w.titles(other) == EXPECTED, nth
        for cal in (origin, mirror, other):
            found = {e.content.title: e.content for e in w.events(cal).values()}
            for title in CHANGED:
                assert found[title] == series(title, moved_to=16, cancelled=27), (nth, cal)
            assert found["s_new"] == series("s_new"), (nth, cal)
        w.assert_settled()
    assert kills > 20


def test_failed_write_to_an_original_is_retried_only_if_it_may_have_happened(world):
    w = world("fan_to_google")
    w.put(A, "a", series())
    w.sync()
    w.edit(G, w.only(G), title="Edited")
    real_update = w.icloud.update

    def lost_reply(*args):
        real_update(*args)
        w.icloud.update = real_update
        raise ProviderError("timeout")

    w.icloud.update = lost_reply
    assert w.sync().failed == 1
    assert [key.id for key, _, _ in w.ledger.intents()] == ["a"]
    assert not w.dry_run().ok
    assert w.sync().ok
    assert w.titles(A) == w.titles(G) == w.titles("g_two") == ["Edited"]

    w.icloud.broken = {"a"}
    w.edit(G, w.only(G), title="Again")
    assert w.sync().failed == 1
    assert w.ledger.intents() == []


def test_copy_saved_with_wrong_times_is_reported(world):
    w = world("one_to_one")
    w.google.normalize = lambda c: replace(c, end=event(hour=12).end)
    w.put(A, "a", event())
    assert "different times" in w.sync().alerts[0]


def kill_after_first_write(w, cal):
    def die():
        raise Killed

    w.on(cal).after_write = die
    with pytest.raises(Killed):
        w.sync()
    w.on(cal).after_write = lambda: None


def test_origin_deleted_after_a_crash_leaves_no_orphan(world):
    w = world("one_to_one")
    w.put(A, "a", event())
    kill_after_first_write(w, G)
    w.delete(A, "a")
    assert w.sync().ok
    assert w.titles(G) == []
    w.assert_settled()


def test_crash_is_safe_even_if_the_provider_drops_markers(world):
    w = world("one_to_one")
    real_store = w.icloud._store
    w.icloud._store = lambda cal, e: real_store(cal, replace(e, marker=None))
    w.put(G, "g", event())
    kill_after_first_write(w, A)
    assert w.sync().ok
    assert len(w.events(A)) == len(w.events(G)) == 1
    w.assert_settled()


def test_restored_mirror_gets_a_new_id(world):
    w = world("one_to_one")
    w.put(A, "a", event())
    w.sync()
    w.edit(A, "a", title="Edited")
    w.delete(G, w.only(G))
    # One attempt only: the executor could also recover from a reused id by retrying.
    created = []
    real_create = w.google.create
    w.google.create = lambda *args: created.append(args[1]) or real_create(*args)
    w.sync()
    assert created == [w.only(G)]


# --- mass-delete guard ------------------------------------------------------------------------


def test_guard_blocks_more_than_ten_deletions(world):
    w = world("one_to_one")
    fill(w, A, 100)
    w.sync()
    for i in range(11):
        w.delete(A, f"e{i}")
    w.put(A, "extra", event("Extra", day=28))
    for _ in range(2):  # it stays blocked; the deletions are not forgotten
        report = w.sync()
        assert report.plan.guarded == {G: 11}
        assert not report.ok
        assert len(w.events(G)) == 100
    assert w.sync(allow_deletes=[G]).ok
    assert len(w.events(G)) == 90
    w.assert_settled()


@pytest.mark.parametrize(
    "total, deleted, blocked",
    [
        (100, 10, False),
        (1, 1, False),
        (4, 2, False),
        (4, 3, True),
        (15, 3, False),
        (14, 3, True),
    ],
)
def test_guard_thresholds(world, total, deleted, blocked):
    w = world("one_to_one")
    fill(w, A, total)
    w.sync()
    for i in range(deleted):
        w.delete(A, f"e{i}")
    assert bool(w.sync().plan.guarded) == blocked
    assert len(w.events(G)) == (total if blocked else total - deleted)


def test_guard_also_protects_originals(world):
    w = world("one_to_one")
    fill(w, A, 20)
    w.sync()
    for mirror in list(w.events(G)):
        w.delete(G, mirror)
    assert w.sync().plan.guarded == {A: 20}
    assert len(w.events(A)) == 20


def test_guard_leaves_other_calendars_working(world):
    w = world("matched_pairs")
    fill(w, A, 20)
    w.sync()
    for i in range(20):
        w.delete(A, f"e{i}")
    w.put(B, "b", event("Unaffected"))
    w.sync()
    assert len(w.events(G)) == 20
    assert w.titles("g_two") == ["Unaffected"]


# --- lost or mismatched ledger ----------------------------------------------------------------


def test_missing_ledger_refuses_to_sync(world):
    w = world("one_to_one")
    w.put(A, "a", event())
    w.sync()
    w.lose_ledger()
    before = w.writes()
    for run in (w.sync, w.dry_run):
        with pytest.raises(LedgerMissing):
            run()
    assert w.writes() == before


@pytest.mark.parametrize("name", TOPOLOGIES)
def test_rebuild_restores_the_links(world, name):
    w = world(name)
    for day, cal in enumerate(w.config.calendars, 10):
        w.put(cal, f"x-{cal}", event(f"From {cal}", day=day))
    w.sync()
    links = w.ledger.state().links
    w.lose_ledger()
    assert w.engine.rebuild() == []
    assert w.ledger.state().links == links
    w.assert_settled()


def test_rebuild_after_changes_keeps_the_latest_and_deletes_nothing(world):
    w = world("one_to_one")
    w.put(A, "edited", event("Before"))
    w.put(A, "deleted", event("Deleted while lost", day=11))
    w.sync()
    ids = {e.content.title: i for i, e in w.events(G).items()}
    w.lose_ledger()
    w.edit(G, ids["Before"], title="After")
    w.delete(A, "deleted")
    assert len(w.engine.rebuild()) == 1
    report = w.sync()
    assert not report.ok  # the unmatched copy keeps being reported
    assert w.titles(A) == ["After"]
    assert w.titles(G) == ["After", "Deleted while lost"]


def test_rebuild_refuses_when_the_ledger_is_intact(world):
    w = world("one_to_one")
    w.sync()
    with pytest.raises(LedgerError):
        w.engine.rebuild()


def test_repointing_or_renaming_a_calendar_is_refused(world):
    ledger = Ledger()
    ledger.bind("a", "google", "1")
    with pytest.raises(LedgerError):
        ledger.bind("a", "google", "2")
    with pytest.raises(LedgerError):
        ledger.bind("b", "google", "1")


# --- provider trouble -------------------------------------------------------------------------


def test_expired_token_does_a_full_resync_without_losing_deletions(world):
    w = world("one_to_one")
    fill(w, G, 6)
    w.sync()
    w.delete(G, "e0")
    w.edit(G, "e1", title="Edited")
    w.google.expire_tokens()
    assert w.sync().ok
    assert w.titles(A) == w.titles(G)
    assert len(w.events(A)) == 5
    w.assert_settled()


@pytest.mark.parametrize("cal", [A, G])
def test_events_missing_from_a_full_listing_are_not_deleted(world, cal):
    w = world("one_to_one")
    fill(w, cal, 2)
    w.sync()
    w.on(cal).hidden = {"e0", "e1"}
    w.google.expire_tokens()
    w.assert_settled()
    assert len(w.events(A)) == len(w.events(G)) == 2


@pytest.mark.parametrize("side", ["google", "icloud"])
def test_expired_credentials_change_nothing_and_alert(world, side):
    w = world("one_to_one")
    fill(w, A, 3)
    w.sync()
    w.delete(A, "e0")
    w.edit(G, min(w.events(G)), title="Edited")
    before = w.writes()
    w.providers[side].auth_ok = False
    report = w.sync()
    assert not report.ok and "sign-in" in report.alerts[0]
    assert w.writes() == before
    w.providers[side].auth_ok = True
    assert w.sync().ok
    assert w.titles(A) == w.titles(G)


def test_nothing_is_written_to_a_calendar_that_could_not_be_read(world):
    w = world("matched_pairs")
    w.sync()
    w.put(A, "a", event())
    w.put(B, "b", event())
    real_fetch = w.google.fetch

    def fetch(cal_id, token, known):
        if cal_id == f"id-{G}":
            raise ProviderError("503")
        return real_fetch(cal_id, token, known)

    w.google.fetch = fetch
    assert not w.sync().ok
    assert w.titles(G) == []
    assert w.titles("g_two") == ["Dentist"]


def test_unchanged_events_are_not_requested_again(world):
    w = world("one_to_one")
    fill(w, A, 5)
    w.sync()
    asked = []
    real_get = w.icloud.get
    w.icloud.get = lambda *args: asked.append(args) or real_get(*args)
    w.assert_settled()
    assert asked == []


def test_a_vanished_calendar_is_not_treated_as_deletions(world):
    w = world("one_to_one")
    fill(w, A, 2)
    w.sync()
    del w.icloud.calendars[f"id-{A}"]
    assert not w.sync().ok
    assert len(w.events(G)) == 2


def test_one_bad_event_does_not_stop_the_rest(world):
    from calsync.model import Key, mirror_id

    w = world("one_to_one")
    fill(w, A, 5)
    w.google.broken = {mirror_id(Key(A, "e2"), G, 0)}
    reports = [w.sync() for _ in range(3)]
    assert len(w.events(G)) == 4
    assert [r.failed for r in reports] == [1, 1, 1]
    assert [len(r.alerts) for r in reports] == [0, 0, 1]
    w.google.broken = set()
    assert w.sync().ok
    assert len(w.events(G)) == 5


def test_event_changed_during_the_run_is_replanned_not_overwritten(world):
    w = world("one_to_one")
    w.put(A, "a", event())
    w.sync()
    mirror = w.only(G)
    w.edit(A, "a", title="Older edit")
    raced = []

    def race():
        if not raced:
            raced.append(True)
            w.edit(G, mirror, title="Newer edit")

    real_update = w.google.update

    def update(*args):
        race()
        return real_update(*args)

    w.google.update = update
    assert w.sync().ok
    assert w.titles(A) == w.titles(G) == ["Newer edit"]


def test_a_briefly_outdated_answer_from_google_is_ignored(world):
    w = world("one_to_one")
    w.put(A, "a", event("First"))
    w.sync()
    old = w.events(G)[w.only(G)]
    w.edit(A, "a", title="Second")
    w.sync()
    real_fetch = w.google.fetch
    w.google.fetch = lambda *a: replace(real_fetch(*a), events=[old])
    w.assert_settled()
    assert w.titles(A) == w.titles(G) == ["Second"]


def test_a_new_google_event_missing_for_a_moment_is_not_a_deletion(world):
    w = world("one_to_one")
    w.put(A, "a", event())
    w.sync()
    mirror = w.only(G)
    real_get, real_fetch = w.google.get, w.google.fetch
    w.google.hidden = {mirror}

    def get(cal_id, event_id):
        raise NotFound(event_id)

    w.google.get = get
    w.google.expire_tokens()
    report = w.engine.run(apply=True, now=w.clock.now)
    assert "settling" in report.alerts[0] and report.applied == 0
    assert w.titles(A) == ["Dentist"]
    # A real deletion is still believed once enough time has passed.
    w.google.get, w.google.fetch = real_get, real_fetch
    w.delete(G, mirror)
    w.sync()
    assert w.titles(A) == []


# --- attendees --------------------------------------------------------------------------------


def test_events_with_attendees_are_never_written_to(world):
    w = world("one_to_one")
    w.put(A, "meeting", event("Meeting"), other_attendees=True)
    w.sync()
    w.edit(G, w.only(G), title="Tampered")
    w.sync()
    assert w.titles(G) == ["Meeting"]
    w.delete(G, w.only(G))
    w.sync()
    assert w.titles(A) == w.titles(G) == ["Meeting"]
    assert not [write for write in w.icloud.writes if write[2] == "meeting"]
    w.assert_settled()


@pytest.mark.parametrize("guests", [True, False])
def test_undoing_a_change_to_a_copy_is_reported_but_is_not_a_problem(world, guests):
    w = world("one_to_one" if guests else "mixed_one_way")
    copy_in = G if guests else B
    w.put(A, "a", event("SECRET"), other_attendees=guests)
    assert w.sync().plan.notes == []
    w.edit(copy_in, w.only(copy_in), title="SECRET 2")
    report = w.sync()
    (note,) = report.plan.notes
    assert "a change to this copy was undone" in note and "SECRET" not in note
    assert ("other people" if guests else "one-way") in note
    assert report.ok
    w.edit(A, "a", title="SECRET 3")
    assert w.sync().plan.notes == []
    w.delete(copy_in, w.only(copy_in))
    assert "deleting this copy was undone" in w.sync().plan.notes[0]
    assert w.sync().plan.notes == []


def test_a_mirror_someone_added_attendees_to_is_left_alone(world):
    w = world("one_to_one")
    w.put(A, "a", event())
    w.sync()
    mirror = w.only(G)
    w.put(G, mirror, event("Invited"), other_attendees=True)
    w.delete(A, "a")
    before = w.writes()
    assert not w.sync().ok
    assert w.writes() == before


# --- first run --------------------------------------------------------------------------------


@pytest.mark.parametrize("same", ["uid", "title and start"])
def test_events_already_on_both_sides_wait_for_review(world, same):
    w = world("one_to_one")
    w.put(A, "a", event("Dentist"), uid="shared")
    if same == "uid":
        w.put(G, "g", event("Dentist (old name)", day=11), uid="shared")
    else:
        w.put(G, "g", event("dentist "))
    report = w.sync()
    assert w.writes() == 0
    assert report.plan.matches and not report.ok

    w.engine.link_match(next(m for m in report.plan.matches if m.origin.cal == A))
    assert w.sync().ok
    assert len(w.events(A)) == len(w.events(G)) == 1
    w.assert_settled()
    w.edit(A, "a", title="Renamed")
    w.sync()
    assert w.titles(G) == ["Renamed"]


def test_events_reviewed_as_different_are_both_copied(world):
    w = world("one_to_one")
    w.put(A, "a", event())
    w.put(G, "g", event())
    w.engine.separate_match(w.sync().plan.matches[0])
    assert w.sync().ok
    assert len(w.events(A)) == len(w.events(G)) == 2
    w.assert_settled()


# --- creating Google calendars ----------------------------------------------------------------


@pytest.fixture
def new_calendar():
    w = World({"pairs": [[A, G]]})
    from calsync.config import parse_config

    del w.google.calendars[f"id-{G}"]
    w.config = parse_config(
        {
            "calendars": {
                A: {"provider": "icloud", "id": f"id-{A}"},
                G: {"provider": "google", "create_as": "Home"},
            },
            "pairs": [[A, G]],
        }
    )
    w.put(A, "a", event())
    return w


def test_missing_google_calendar_is_created_once(new_calendar):
    w = new_calendar
    preview = w.dry_run()
    assert preview.to_create == [G] and len(preview.plan.actions) == 1
    assert w.google.calendars == {}
    assert w.sync().ok
    (cal_id,) = w.google.calendars
    assert len(w.google.live(cal_id)) == 1
    w.assert_settled()


def test_killed_after_creating_a_calendar_does_not_create_another(new_calendar):
    w = new_calendar

    def die():
        raise Killed

    w.google.after_write = die
    with pytest.raises(Killed):
        w.sync()
    w.google.after_write = lambda: None
    assert w.sync().ok
    assert len(w.google.calendars) == 1


def test_existing_calendar_with_the_same_title_is_not_duplicated(new_calendar):
    w = new_calendar
    w.google.add_calendar("mine", "Home")
    report = w.sync()
    assert not report.ok and "already exists" in report.alerts[0]
    assert len(w.google.calendars) == 1


def test_reports_never_contain_titles(world):
    from calsync.planner import describe_action

    w = world("one_to_one")
    w.put(A, "a", event("SECRET"))
    w.put(G, "g", event("SECRET"))
    w.put(A, "b", event("SECRET", day=20))
    report = w.dry_run()
    lines = [describe_action(g.origin, a) for g in report.plan.groups for a in g.actions]
    assert lines and "SECRET" not in " ".join(lines + report.alerts)
    assert isinstance(w.engine, Engine)

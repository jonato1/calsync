"""Handoff section 9: mapping behaviour."""

from dataclasses import replace

import pytest
from conftest import TOPOLOGIES, A, B, C, G, event

from calsync.model import EventTime


def test_two_sources_into_one_never_leak_into_each_other(world):
    w = world("many_to_one")
    w.put(A, "a", event("From A"))
    w.put(B, "b", event("From B", day=11))
    w.sync()
    assert w.titles(G) == ["From A", "From B"]
    assert w.titles(A) == ["From A"]
    assert w.titles(B) == ["From B"]
    w.assert_settled()


def test_new_event_in_target_goes_only_where_the_rules_say(world):
    w = world("many_to_one")
    w.put(G, "g1", event("Picnic #Family"))
    w.put(G, "g2", event("Haircut", day=12))
    w.sync()
    assert w.titles(B) == ["Picnic #Family"]
    assert w.titles(A) == ["Haircut"]
    assert w.titles(C) == []
    w.assert_settled()


def test_choice_is_made_once(world):
    w = world("many_to_one")
    w.put(G, "g", event("Haircut"))
    w.sync()
    w.edit(G, "g", title="Haircut #family")
    w.sync()
    assert w.titles(A) == ["Haircut #family"]
    assert w.titles(B) == []


def test_editing_one_mirror_updates_origin_and_all_mirrors(world):
    w = world("one_to_many")
    w.put(G, "g", event())
    w.sync()
    w.edit(B, w.only(B), title="Moved", start=EventTime(event(hour=11).start.value, "Asia/Tokyo"))
    w.sync()
    contents = {repr(e.content) for cal in (G, A, B, C) for e in w.events(cal).values()}
    assert len(contents) == 1
    assert w.titles(G) == ["Moved"]
    w.assert_settled()


def test_deleting_one_mirror_deletes_everywhere(world):
    w = world("one_to_many")
    w.put(G, "g", event())
    w.sync()
    w.delete(A, w.only(A))
    w.sync()
    assert [w.titles(c) for c in (G, A, B, C)] == [[], [], [], []]
    w.assert_settled()


def test_routes_in_a_ring_do_not_loop(world):
    w = world("ring")
    w.put(A, "a", event())
    w.sync()
    assert (len(w.events(A)), len(w.events(B)), len(w.events(G))) == (1, 1, 0)
    w.assert_settled()


@pytest.mark.parametrize("name", TOPOLOGIES)
def test_second_run_plans_nothing(world, name):
    w = world(name)
    for day, cal in enumerate(w.config.calendars, 10):
        w.put(cal, f"x-{cal}", event(f"From {cal}", day=day))
    assert w.sync().ok
    w.assert_settled()


@pytest.mark.parametrize("name", TOPOLOGIES)
def test_second_run_plans_nothing_when_provider_rewrites_content(world, name):
    w = world(name)
    for provider in w.providers.values():
        provider.normalize = lambda c: replace(c, description=c.description + "<br>")
    for day, cal in enumerate(w.config.calendars, 10):
        w.put(cal, f"x-{cal}", event(f"From {cal}", day=day))
    w.sync()
    w.assert_settled()


@pytest.mark.parametrize("later, expected", [(A, "from A"), (G, "from G")])
def test_edit_on_both_sides_latest_wins(world, later, expected):
    w = world("one_to_one")
    w.put(A, "a", event())
    w.sync()
    mirror = w.only(G)
    edits = {
        A: lambda: w.edit(A, "a", title="from A"),
        G: lambda: w.edit(G, mirror, title="from G"),
    }
    edits.pop(G if later == A else A)()
    edits[later]()
    w.sync()
    assert w.titles(A) == w.titles(G) == [expected]
    w.assert_settled()


def test_edit_on_both_sides_tie_goes_to_origin(world):
    w = world("one_to_one")
    w.put(A, "a", event())
    w.sync()
    mirror = w.only(G)
    w.edit(A, "a", title="from A")
    same = w.edit(G, mirror, title="from G").updated
    stored = w.icloud.calendars[f"id-{A}"].events
    stored["a"] = replace(stored["a"], updated=same)
    w.sync()
    assert w.titles(A) == w.titles(G) == ["from A"]


@pytest.mark.parametrize("topology", ["one_to_one", "one_to_many"])
@pytest.mark.parametrize("edited", ["origin", "mirror"])
@pytest.mark.parametrize("edit_first", [True, False])
def test_edit_survives_a_deletion_on_the_other_side(world, topology, edited, edit_first):
    w = world(topology)
    origin = G if topology == "one_to_many" else A
    other = A if origin == G else G
    w.put(origin, "x", event())
    w.sync()
    keep, drop = (origin, other) if edited == "origin" else (other, origin)
    keep_id, drop_id = w.only(keep), w.only(drop)
    steps = [lambda: w.edit(keep, keep_id, title="Kept"), lambda: w.delete(drop, drop_id)]
    for step in steps if edit_first else reversed(steps):
        step()
    w.sync()
    assert all(w.titles(c) == ["Kept"] for c in w.config.calendars)
    w.assert_settled()
    # The survivor is still fully linked.
    w.delete(other, w.only(other))
    w.sync()
    assert all(w.titles(c) == [] for c in w.config.calendars)


def test_without_writeback_a_changed_or_deleted_mirror_is_restored(world):
    w = world("mixed_one_way")
    w.put(A, "a", event())
    w.sync()
    w.edit(B, w.only(B), title="Tampered")
    w.sync()
    assert w.titles(A) == w.titles(B) == w.titles(G) == ["Dentist"]
    w.delete(B, w.only(B))
    w.sync()
    assert w.titles(A) == w.titles(B) == w.titles(G) == ["Dentist"]
    w.assert_settled()


def test_busy_mode_exposes_only_times(world):
    w = world("many_to_one")
    secret = event("SECRET", description="SECRET", location="SECRET")
    series = event("SECRET", day=12, recurrence=("RRULE:FREQ=WEEKLY",), overrides=())
    from calsync.model import Override

    series = replace(series, overrides=(Override(event(day=19).start, replace(secret)),))
    w.put(C, "one", secret, other_attendees=True)
    w.put(C, "two", series)
    w.sync()
    assert w.titles(G) == ["Busy", "Busy"]
    assert "SECRET" not in repr([e.content for e in w.events(G).values()])
    # An edit that does not change the times causes no write at all.
    before = w.writes()
    w.edit(C, "one", title="SECRET 2")
    w.sync()
    assert w.writes() == before
    w.assert_settled()


def test_copying_a_mirror_by_hand_makes_a_new_event(world):
    w = world("matched_pairs")
    w.put(A, "a", event())
    w.sync()
    mirror = w.events(G)[w.only(G)]
    w.put("g_two", "pasted", mirror.content, marker=mirror.marker)
    w.sync()
    assert w.titles(B) == ["Dentist"]
    w.assert_settled()


def test_events_ageing_out_of_the_window_are_kept(world):
    from datetime import timedelta

    w = world("one_to_one")
    w.put(A, "old", event("Old", day=1))
    w.sync()
    w.clock.now += timedelta(days=90)
    w.put(A, "older", event("Never copied", day=2))
    w.put(A, "series", event("Series", day=3, recurrence=("RRULE:FREQ=WEEKLY",)))
    w.sync()
    assert w.titles(G) == ["Old", "Series"]
    w.assert_settled()

"""Random edits on every topology. After syncing, the calendars must be exactly right."""

import random
from dataclasses import replace

import pytest
from conftest import TOPOLOGIES, World, event

from calsync.model import content_hash, render


def check(w):
    state = w.ledger.state()
    links = {(link.origin, link.target): link for link in state.links}
    mirrors = {link.mirror for link in state.links}
    assert len(mirrors) == len(links)
    for cal in w.config.calendars:
        assert {k.id for k, e in state.events.items() if k.cal == cal} == set(w.events(cal))
    for key, origin in state.events.items():
        targets = {link.target: link for link in state.links if link.origin == key}
        if key in mirrors:
            assert not targets  # a mirror never has mirrors of its own
            continue
        routes = w.config.routes_from(key.cal)
        assert len(targets) == len(routes)
        for target, link in targets.items():
            route = w.config.route_between(key.cal, target)
            wanted = render(route.mode, origin.content)
            assert content_hash(w.events(target)[link.mirror_id].content) == content_hash(wanted)


@pytest.mark.parametrize("name", TOPOLOGIES)
@pytest.mark.parametrize("seed", range(25))
def test_random_history(name, seed):
    rng = random.Random(f"{name}-{seed}")
    w = World(TOPOLOGIES[name])
    cals = list(w.config.calendars)
    serial = 0
    for _ in range(12):
        for _ in range(rng.randint(0, 5)):
            cal = rng.choice(cals)
            ids = sorted(w.events(cal))
            action = rng.choice(["new", "new", "edit", "edit", "delete"])
            serial += 1
            if action == "new" or not ids:
                tag = rng.choice(["", " #family"])
                w.put(cal, f"n{serial}", event(f"{serial}{tag}", day=rng.randint(5, 28)))
            elif action == "edit":
                target = rng.choice(ids)
                old = w.events(cal)[target].content
                w.put(cal, target, replace(old, title=f"{serial} edited"))
            else:
                w.delete(cal, rng.choice(ids))
        if rng.random() < 0.2:
            w.google.expire_tokens()
        report = w.sync(allow_deletes=cals)
        assert report.ok, report.alerts
        w.assert_settled()
        check(w)

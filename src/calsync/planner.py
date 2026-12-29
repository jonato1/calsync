"""The sync planner: state in, actions out, no I/O.

Actions are grouped by origin event. A group runs in order and stops at its first failure, so a
problem with one event never affects another.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .config import Config, Route
from .ledger import Link, State
from .model import (
    Content,
    Key,
    RemoteEvent,
    content_hash,
    derived_id,
    ends_before,
    mirror_id,
    render,
)

GUARD_MAX_DELETES = 10
GUARD_MAX_FRACTION = 0.20
GUARD_FRACTION_FROM = 3  # the percentage is meaningless for one or two deletions


@dataclass(frozen=True)
class CreateMirror:
    target: str
    mirror_id: str
    generation: int
    mode: str


@dataclass(frozen=True)
class UpdateMirror:
    target: str
    mirror_id: str
    mode: str


@dataclass(frozen=True)
class DeleteMirror:
    target: str
    mirror_id: str


@dataclass(frozen=True)
class UpdateOrigin:
    content: Content
    edited_in: str


@dataclass(frozen=True)
class RecreateOrigin:
    """The origin was deleted but a mirror was edited: the edit survives."""

    new_id: str
    content: Content
    edited_in: str


@dataclass(frozen=True)
class DeleteOrigin:
    deleted_in: str


@dataclass(frozen=True)
class RecordLink:
    """Ledger only: the mirror already matches its origin."""

    target: str
    mode: str


@dataclass(frozen=True)
class DropLink:
    """Ledger only: origin and mirror are both gone."""

    target: str


Action = (
    CreateMirror
    | UpdateMirror
    | DeleteMirror
    | UpdateOrigin
    | RecreateOrigin
    | DeleteOrigin
    | RecordLink
    | DropLink
)


@dataclass
class Group:
    origin: Key
    actions: list[Action] = field(default_factory=list)

    @property
    def calendars(self) -> set[str]:
        return {self.origin.cal} | {a.target for a in self.actions if hasattr(a, "target")}

    def deletes(self) -> list[str]:
        """The calendar of each event this group would delete."""
        out = [a.target for a in self.actions if isinstance(a, DeleteMirror)]
        return out + [self.origin.cal for a in self.actions if isinstance(a, DeleteOrigin)]


@dataclass(frozen=True)
class Match:
    """Two separately created events that look like the same one. A person must decide."""

    origin: Key
    other: Key


@dataclass
class Plan:
    groups: list[Group] = field(default_factory=list)
    matches: list[Match] = field(default_factory=list)
    guarded: dict[str, int] = field(default_factory=dict)  # calendar -> deletions refused
    alerts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # worth logging, but nothing is wrong

    @property
    def actions(self) -> list[Action]:
        return [a for g in self.groups for a in g.actions]


def make_plan(
    config: Config,
    state: State,
    now: datetime,
    unavailable: Collection[str] = (),
    allow_deletes: Collection[str] = (),
) -> Plan:
    return _Planner(config, state, now, set(unavailable), set(allow_deletes)).run()


class _Planner:
    def __init__(
        self,
        config: Config,
        state: State,
        now: datetime,
        unavailable: set[str],
        allow_deletes: set[str],
    ):
        self.config = config
        self.state = state
        self.unavailable = unavailable
        self.allow_deletes = allow_deletes
        self.cutoff = now - timedelta(days=config.lookback_days)
        self.plan = Plan()
        self.links: dict[Key, list[Link]] = {}
        for link in state.links:
            self.links.setdefault(link.origin, []).append(link)
        self.mirrors = {link.mirror for link in state.links}
        self.reserved: set[Key] = set()  # ids of origins being re-created
        self.natives = self._find_natives()
        self.lookalikes = self._index_lookalikes()

    def run(self) -> Plan:
        for origin, links in self.links.items():
            self._add(self._linked(origin, links))
        for origin in self.natives:
            if origin not in self.links and origin not in self.reserved:
                self._add(Group(origin, self._new_mirrors(origin, [])))
        self._apply_guard()
        return self.plan

    def _add(self, group: Group) -> None:
        if group.actions and not (group.calendars & self.unavailable):
            self.plan.groups.append(group)

    def _alert(self, key: Key, text: str) -> None:
        self.plan.alerts.append(f"{key.cal}/{key.id}: {text}")

    # --- which events are origins ----------------------------------------------------------

    def _find_natives(self) -> list[Key]:
        natives = []
        for key, event in self.state.events.items():
            if event.deleted or key in self.mirrors or key.cal not in self.config.calendars:
                continue
            if event.marker and event.marker.belongs_to(key):
                self._alert(key, "is a copy the ledger does not know; skipped (run rebuild)")
                continue
            # A marker that does not belong here was carried along when a person copied or moved
            # a mirror. The result is an event of their own making, so it is an origin.
            natives.append(key)
        return natives

    def _index_lookalikes(self) -> dict[tuple, list[Key]]:
        index: dict[tuple, list[Key]] = {}
        for key in self.natives:
            if key not in self.links:
                for trait in self._traits(self.state.events[key]):
                    index.setdefault((key.cal, *trait), []).append(key)
        return index

    @staticmethod
    def _traits(event: RemoteEvent) -> list[tuple]:
        c = event.content
        return [
            ("uid", event.uid),
            ("title", c.title.strip().casefold(), c.start.all_day, c.start.instant()),
        ]

    # --- new mirrors -----------------------------------------------------------------------

    def _new_mirrors(self, origin: Key, links: list[Link]) -> list[Action]:
        event = self.state.events[origin]
        linked = {link.target for link in links}
        wanted: list[tuple[str, Route]] = []
        for route in self.config.routes_from(origin.cal):
            # A choice is made once. Later title edits do not move the event elsewhere.
            if linked & set(route.targets):
                continue
            if target := route.pick(event.content.title):
                wanted.append((target, route))
        if not wanted or ends_before(event.content, self.cutoff):
            return []

        actions: list[Action] = []
        for target, route in wanted:
            if other := self._lookalike(origin, event, target):
                self.plan.matches.append(Match(origin, other))
                continue
            new_id = mirror_id(origin, target, 0)
            actions.append(CreateMirror(target, new_id, 0, route.mode))
        return actions

    def _lookalike(self, origin: Key, event: RemoteEvent, target: str) -> Key | None:
        for trait in self._traits(event):
            for other in self.lookalikes.get((target, *trait), []):
                if (origin, other) not in self.state.separate:
                    return other
        return None

    # --- events that already have mirrors ----------------------------------------------------

    def _linked(self, origin: Key, links: list[Link]) -> Group:
        group = Group(origin)
        event = self.state.events.get(origin)
        if any((origin.cal, link.target) in self.config.paused for link in links):
            return group  # turned off by a person: leave the event and its copies as they are
        # An unreadable calendar may hold a newer edit or deletion, so leave the event alone.
        if ({origin.cal} | {link.target for link in links}) & self.unavailable:
            return group
        if event is None:
            self._alert(origin, "original is missing from the ledger; skipped")
            return group

        active: list[tuple[Link, Route, RemoteEvent | None]] = []
        for link in links:
            route = self.config.route_between(origin.cal, link.target)
            mirror = self.state.events.get(link.mirror)
            if route is None:
                self._alert(link.mirror, "its route was removed; copy left as it is")
            elif mirror is None and not link.pending:
                self._alert(link.mirror, "copy is missing from the ledger; skipped")
            elif mirror and not mirror.deleted and mirror.other_attendees:
                # Changing or deleting it could make the provider email those people.
                self._alert(link.mirror, "copy has attendees; not touched")
            else:
                active.append((link, route, mirror))

        source = event.content
        winner = self._winning_edit(event, active)
        if winner:
            link, mirror = winner
            source = mirror.content
            if event.deleted:
                new_id = derived_id("origin", *origin)
                self.reserved.add(Key(origin.cal, new_id))
                group.actions.append(RecreateOrigin(new_id, source, link.target))
            else:
                group.actions.append(UpdateOrigin(source, link.target))
        elif event.deleted:
            group.actions += self._remove_all(active)
            return group
        elif deleted_in := self._winning_delete(event, active):
            group.actions.append(DeleteOrigin(deleted_in))
            group.actions += self._remove_all(active)
            return group

        for link, route, mirror in active:
            self._note_if_undone(event, link, route, mirror)
            group.actions += self._refresh(link, route, mirror, source, event.deleted)
        if not event.deleted:
            group.actions += self._new_mirrors(origin, links)
        return group

    def _note_if_undone(
        self, event: RemoteEvent, link: Link, route: Route, mirror: RemoteEvent | None
    ) -> None:
        """Say so when a person's change to a copy is about to be reverted by design."""
        if mirror is None or link.pending or not link.mirror_hash:
            return
        if self._writable(event, link, route):
            return
        if mirror.deleted or content_hash(mirror.content) != link.mirror_hash:
            what = "deleting" if mirror.deleted else "a change to"
            why = "the event has other people on it" if route.writeback else "the route is one-way"
            self.plan.notes.append(
                f"{link.target}/{link.mirror_id}: {what} this copy was undone, because {why}"
            )

    @staticmethod
    def _writable(event: RemoteEvent, link: Link, route: Route) -> bool:
        return route.writeback and not event.other_attendees and not link.pending

    def _winning_edit(self, event: RemoteEvent, active: list) -> tuple[Link, RemoteEvent] | None:
        origin_hash = content_hash(event.content)
        edits = []
        for link, route, mirror in active:
            if mirror is None or mirror.deleted or not self._writable(event, link, route):
                continue
            current = content_hash(mirror.content)
            if current in (link.mirror_hash, origin_hash):
                continue  # not edited, or already the same as the origin
            origin_edited = not event.deleted and link.source_hash != origin_hash
            if origin_edited and mirror.updated <= event.updated:
                continue  # both edited: the latest wins, ties go to the origin
            edits.append((link, mirror))
        return max(edits, key=lambda pair: pair[1].updated, default=None)

    def _winning_delete(self, event: RemoteEvent, active: list) -> str | None:
        origin_hash = content_hash(event.content)
        for link, route, mirror in active:
            if (
                mirror
                and mirror.deleted
                and self._writable(event, link, route)
                and link.source_hash == origin_hash  # otherwise the origin's edit survives
            ):
                return link.target
        return None

    @staticmethod
    def _remove_all(active: list) -> list[Action]:
        return [
            DropLink(link.target)
            if mirror and mirror.deleted
            else DeleteMirror(link.target, link.mirror_id)
            for link, _, mirror in active
        ]

    @staticmethod
    def _refresh(
        link: Link, route: Route, mirror: RemoteEvent | None, source: Content, new_origin: bool
    ) -> list[Action]:
        """Bring one mirror in line with what the origin should now contain."""
        if mirror is None or (link.pending and not mirror.deleted):
            # Interrupted earlier. Same id again: the executor adopts it if it does exist.
            return [CreateMirror(link.target, link.mirror_id, link.generation, route.mode)]
        if mirror.deleted:
            generation = link.generation + 1  # Google does not allow a deleted id to be reused
            new_id = mirror_id(link.origin, link.target, generation)
            return [CreateMirror(link.target, new_id, generation, route.mode)]

        wanted = content_hash(render(route.mode, source))
        current = content_hash(mirror.content)
        wrong_marker = new_origin or (mirror.marker and mirror.marker.origin != link.origin)
        if link.source_hash == wanted and link.mirror_hash == current and not wrong_marker:
            return []
        if current == wanted and link.source_hash and not wrong_marker:
            return [RecordLink(link.target, route.mode)]
        return [UpdateMirror(link.target, link.mirror_id, route.mode)]

    # --- mass-delete guard -------------------------------------------------------------------

    def _apply_guard(self) -> None:
        deletes = Counter(cal for g in self.plan.groups for cal in g.deletes())
        known = Counter(k.cal for k, e in self.state.events.items() if not e.deleted)
        for cal, count in deletes.items():
            too_many = count > GUARD_MAX_DELETES or (
                count >= GUARD_FRACTION_FROM and count > GUARD_MAX_FRACTION * known[cal]
            )
            if too_many and cal not in self.allow_deletes:
                self.plan.guarded[cal] = count
                self.plan.alerts.append(
                    f"{cal}: refused to delete {count} of {known[cal]} events; "
                    "nothing was changed in this calendar"
                )
        if self.plan.guarded:
            blocked = set(self.plan.guarded)
            self.plan.groups = [g for g in self.plan.groups if not g.calendars & blocked]


def describe_action(origin: Key, action: Action) -> str:
    """One line for the dry run. Never includes titles or other event content."""
    name = f"{origin.cal}/{origin.id}"
    match action:
        case CreateMirror(target=t, mode=m):
            return f"create copy of {name} in {t} ({m})"
        case UpdateMirror(target=t, mode=m):
            return f"update copy of {name} in {t} ({m})"
        case DeleteMirror(target=t):
            return f"delete copy of {name} in {t}"
        case UpdateOrigin(edited_in=t):
            return f"update original {name} from an edit in {t}"
        case RecreateOrigin(edited_in=t):
            return f"re-create original {name}: it was deleted, but edited in {t}"
        case DeleteOrigin(deleted_in=t):
            return f"delete original {name}: its copy was deleted in {t}"
        case RecordLink(target=t):
            return f"record that the copy of {name} in {t} is up to date"
        case DropLink(target=t):
            return f"forget the copy of {name} in {t}: both are deleted"
    raise AssertionError(action)

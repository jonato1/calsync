"""One sync run: read changes, plan, then (only if asked) carry the plan out."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from .config import Calendar, Config
from .ledger import Ledger, LedgerError, Link
from .model import (
    Content,
    Key,
    Marker,
    RemoteEvent,
    content_hash,
    mirror_id,
    render,
    same_schedule,
)
from .planner import (
    Action,
    CreateMirror,
    DeleteMirror,
    DeleteOrigin,
    DropLink,
    Group,
    Match,
    Plan,
    RecordLink,
    RecreateOrigin,
    UpdateMirror,
    UpdateOrigin,
    make_plan,
)
from .providers.base import (
    AlreadyExists,
    AuthError,
    Changes,
    EtagMismatch,
    NotFound,
    Provider,
    ProviderError,
    Rejected,
    TokenInvalid,
    Unreadable,
)

ALERT_AFTER_FAILURES = 3
MAX_PASSES = 3  # re-plan this many times if events change underneath a run
MAX_GENERATIONS = 5
SETTLING = timedelta(minutes=10)  # how long Google may contradict itself about an event
UNTOUCHED = (EtagMismatch, NotFound, Rejected)  # errors that promise nothing was written


class LedgerMissing(LedgerError):
    """Copies exist but the ledger does not know them. Syncing now could duplicate events."""


@dataclass
class Report:
    plan: Plan
    applied: int = 0
    failed: int = 0
    sign_in_rejected: bool = False
    alerts: list[str] = field(default_factory=list)
    to_create: list[str] = field(default_factory=list)  # calendars a real run would create
    events: dict[Key, RemoteEvent] = field(default_factory=dict)  # what the plan was based on

    @property
    def ok(self) -> bool:
        """Fully successful: nothing refused, failed or left for a person to look at."""
        return not self.alerts and not self.failed


class Engine:
    def __init__(self, config: Config, providers: Mapping[str, Provider], ledger: Ledger):
        self.config = config
        self.providers = providers
        self.ledger = ledger
        self.now = datetime.now(UTC)
        self.mismatches: list[str] = []
        self.sign_in_rejected = False

    # --- public operations -------------------------------------------------------------------

    def run(
        self,
        apply: bool = False,
        allow_deletes: Collection[str] = (),
        now: datetime | None = None,
    ) -> Report:
        """Sync once. Without `apply`, nothing is written anywhere, including the ledger."""
        self.now = now = now or datetime.now(UTC)
        if not apply:
            preview = Engine(self.config, self.providers, self.ledger.clone())
            preview.now = now
            try:
                return preview._pass(now, allow_deletes, apply=False)[0]
            finally:
                preview.ledger.close()

        applied = 0
        notes: list[str] = []
        for _ in range(MAX_PASSES):
            report, conflicts = self._pass(now, allow_deletes, apply=True)
            applied += report.applied
            notes += report.plan.notes
            if not conflicts:
                break
        else:
            report.alerts.append("events kept changing during the run; will retry next time")
        report.applied = applied
        report.sign_in_rejected = self.sign_in_rejected
        report.plan.notes = list(dict.fromkeys(notes))
        return report

    def rebuild(self) -> list[str]:
        """Recreate a lost ledger from the markers on the mirrors. Writes to no calendar."""
        if self.ledger.initialized:
            raise LedgerError("the ledger is intact; rebuild is only for a lost ledger")
        notes: list[str] = []
        self._bind_calendars(create=False, alerts=notes)
        fetched, unavailable = self._fetch_all(notes)
        if unavailable or notes:
            raise LedgerError("rebuild needs every calendar to be readable: " + "; ".join(notes))
        self._save(fetched)

        events = self.ledger.state().events
        best: dict[tuple[Key, str], tuple[Key, Marker]] = {}
        for key, event in events.items():
            marker = event.marker
            if not marker or not marker.belongs_to(key):
                continue
            slot = (marker.origin, marker.target)
            if marker.origin not in events:
                notes.append(f"{key.cal}/{key.id}: its original was not found; left unlinked")
            elif slot in best and best[slot][1].generation >= marker.generation:
                notes.append(f"{key.cal}/{key.id}: is an extra copy; left unlinked")
            else:
                if slot in best:
                    old = best[slot][0]
                    notes.append(f"{old.cal}/{old.id}: is an extra copy; left unlinked")
                best[slot] = (key, marker)

        for (origin, target), (key, marker) in best.items():
            route = self.config.route_between(origin.cal, target)
            current = content_hash(events[key].content)
            wanted = content_hash(render(route.mode if route else "full", events[origin].content))
            # If they differ we cannot know which side changed: blank hashes let the latest win.
            hashes = (wanted, current) if current == wanted else ("", "")
            self.ledger.put_link(Link(origin, target, key.id, marker.generation, False, *hashes))
        self.ledger.set_initialized()
        return notes

    def link_match(self, match: Match) -> None:
        """A person confirmed both are the same event: `other` becomes the copy of `origin`."""
        state = self.ledger.state()
        taken = {link.mirror for link in state.links} | {link.origin for link in state.links}
        if match.other in taken or match.origin in {link.mirror for link in state.links}:
            raise LedgerError("one of these events is already linked")
        if self.config.route_between(match.origin.cal, match.other.cal) is None:
            raise LedgerError(f"no route from {match.origin.cal} to {match.other.cal}")
        self.ledger.put_link(Link(match.origin, match.other.cal, match.other.id))

    def separate_match(self, match: Match) -> None:
        """A person confirmed these are different events."""
        self.ledger.set_separate(match.origin, match.other)

    # --- reading -----------------------------------------------------------------------------

    def _pass(
        self, now: datetime, allow_deletes: Collection[str], apply: bool
    ) -> tuple[Report, int]:
        alerts: list[str] = []
        to_create, unusable = self._bind_calendars(create=apply, alerts=alerts)
        unusable |= self._finish_interrupted(apply, alerts)
        fetched, unavailable = self._fetch_all(alerts)
        unavailable |= unusable

        if not self.ledger.initialized:
            marked = any(e.marker for c in fetched.values() for e in c.events)
            if marked:
                raise LedgerMissing("copies made by calsync exist but the ledger is missing")
            if unavailable:
                # An unreadable calendar might contain copies, so a first run needs all of them.
                alerts.append("first run stopped: every calendar must be readable")
                return Report(Plan(), alerts=alerts, to_create=to_create), 0
            self.ledger.set_initialized()
        self._save(fetched)

        state = self.ledger.state()
        plan = make_plan(self.config, state, now, unavailable, allow_deletes)
        report = Report(plan, alerts=alerts + plan.alerts, to_create=to_create, events=state.events)
        report.alerts += [
            f"{m.origin.cal}/{m.origin.id} and {m.other.cal}/{m.other.id} may be the same event; "
            "needs review"
            for m in plan.matches
        ]
        self.mismatches = []
        conflicts = self._execute(plan, report) if apply else 0
        report.alerts += self.mismatches
        self.ledger.forget_handled_deletions()
        return report, conflicts

    def _bind_calendars(self, create: bool, alerts: list[str]) -> tuple[list[str], set[str]]:
        to_create: list[str] = []
        unusable: set[str] = set()
        for cal in self.config.calendars.values():
            if cal.id:
                self.ledger.bind(cal.name, cal.provider, cal.id)
            elif self.ledger.remote_id(cal.name) is None:
                try:
                    remote_id = self._find_or_create(cal, create)
                except ProviderError as e:
                    unusable.add(cal.name)
                    alerts.append(f"{cal.name}: {_reason(e)}")
                    continue
                if remote_id:
                    self.ledger.bind(cal.name, cal.provider, remote_id)
                else:
                    to_create.append(cal.name)
        return to_create, unusable

    def _find_or_create(self, cal: Calendar, create: bool) -> str | None:
        provider = self.providers[cal.provider]
        existing = provider.list_calendars()
        for info in existing:
            if info.managed_as == cal.name:
                return info.id  # created earlier, but the run died before recording it
        if any(info.title == cal.create_as for info in existing):
            raise ProviderError(
                "a calendar with this title already exists; use its id instead of create_as"
            )
        return provider.create_calendar(cal.create_as, cal.name) if create else None

    def _finish_interrupted(self, apply: bool, alerts: list[str]) -> set[str]:
        """Complete a write to an original that a crash may have left half done.

        Otherwise the half-written event would look like a person's edit and be copied onward.
        """
        unusable: set[str] = set()
        for key, etag, content in self.ledger.intents():
            if key.cal not in self.config.calendars:
                continue
            if not apply:
                alerts.append(f"{key.cal}/{key.id}: an interrupted write will be finished first")
                unusable.add(key.cal)
                continue
            provider, cal_id = self._remote(key.cal)
            try:
                event = provider.get(cal_id, key.id)
                # Only a series is written in several steps. Anything else is all or nothing.
                partial = event.etag != etag and (content.overrides or event.content.overrides)
                different = content_hash(event.content) != content_hash(content)
                if partial and different and not event.other_attendees:
                    provider.update(cal_id, key.id, content, None, event.etag)
            except NotFound:
                pass  # deleted since
            except ProviderError as e:
                alerts.append(f"{key.cal}/{key.id}: could not finish a write ({_reason(e)})")
                unusable.add(key.cal)
                continue
            self.ledger.clear_intent(key)
        return unusable

    def _fetch_all(self, alerts: list[str]) -> tuple[dict[str, Changes], set[str]]:
        fetched: dict[str, Changes] = {}
        unavailable: set[str] = set()
        for name in self.config.calendars:
            if self.ledger.remote_id(name) is None:
                continue
            try:
                fetched[name] = self._fetch(name, alerts)
            except ProviderError as e:
                self.sign_in_rejected |= isinstance(e, AuthError)
                unavailable.add(name)
                alerts.append(f"{name}: {_reason(e)}")
        return fetched, unavailable

    def _fetch(self, name: str, alerts: list[str]) -> Changes:
        provider, cal_id = self._remote(name)
        known = self.ledger.present_etags(name)
        try:
            changes = provider.fetch(cal_id, self.ledger.token(name), known)
        except TokenInvalid:
            changes = provider.fetch(cal_id, None, known)
        events, gone, unreadable = list(changes.events), list(changes.gone), changes.unreadable
        google = self.config.calendars[name].provider == "google"
        if changes.full:
            # Missing from a full listing is only a hint. Ask about each event before believing it.
            listed = {e.id for e in events} | changes.unchanged | {*gone, *unreadable}
            for event_id in sorted(known.keys() - listed):
                try:
                    events.append(provider.get(cal_id, event_id))
                except NotFound:
                    recent = self.ledger.event(Key(name, event_id)).updated > self.now - SETTLING
                    if google and recent:
                        # Not believable yet. Failing keeps the old sync token, so we ask again.
                        raise ProviderError("recent changes are still settling") from None
                    gone.append(event_id)
                except Unreadable:
                    unreadable = [*unreadable, event_id]
        if google:
            events = [e for e in events if not self._outdated(name, e)]
        alerts += [f"{name}/{i}: could not be understood; skipped" for i in unreadable]
        return replace(changes, events=events, gone=gone)

    def _outdated(self, name: str, event: RemoteEvent) -> bool:
        """An older version than we hold: Google has not caught up with a recent write."""
        held = self.ledger.event(Key(name, event.id))
        return held is not None and not held.deleted and event.updated < held.updated

    def _save(self, fetched: dict[str, Changes]) -> None:
        for name, changes in fetched.items():
            self.ledger.save_fetch(name, changes.events, changes.gone, changes.token)

    def _remote(self, name: str) -> tuple[Provider, str]:
        return self.providers[self.config.calendars[name].provider], self.ledger.remote_id(name)

    # --- writing -----------------------------------------------------------------------------

    def _execute(self, plan: Plan, report: Report) -> int:
        """Run each group. Returns how many hit an event that had changed underneath us."""
        conflicts = 0
        for group in plan.groups:
            try:
                self._run_group(group, report)
            except (EtagMismatch, NotFound):
                conflicts += 1
            except AuthError as e:
                report.failed += 1
                report.alerts.append(f"stopped: {_reason(e)}")
                self.sign_in_rejected = True
                return 0
            except ProviderError as e:
                report.failed += 1
                if self.ledger.record_failure(group.origin) >= ALERT_AFTER_FAILURES:
                    report.alerts.append(
                        f"{group.origin.cal}/{group.origin.id}: keeps failing ({_reason(e)})"
                    )
            else:
                self.ledger.clear_failure(group.origin)
        return conflicts

    def _run_group(self, group: Group, report: Report) -> None:
        origin = group.origin
        for action in group.actions:
            origin = self._perform(origin, action)
            report.applied += 1

    def _perform(self, origin: Key, action: Action) -> Key:
        """Carry out one action and return the origin's key, which only RecreateOrigin changes."""
        match action:
            case CreateMirror():
                self._create_mirror(origin, action)
            case UpdateMirror(target=target, mirror_id=event_id, mode=mode):
                link = self.ledger.link(origin, target)
                marker = Marker(origin, target, event_id, link.generation)
                wanted = render(mode, self.ledger.event(origin).content)
                provider, cal_id = self._remote(target)
                etag = self.ledger.event(link.mirror).etag
                # Marked first: if we die part way, the next run redoes it from the origin
                # instead of mistaking the half-written copy for a person's edit.
                self.ledger.put_link(replace(link, pending=True))
                try:
                    event = provider.update(cal_id, event_id, wanted, marker, etag)
                except UNTOUCHED:
                    self.ledger.put_link(link)
                    raise
                self._confirm(link, mode, event, wanted)
            case RecordLink(target=target, mode=mode):
                link = self.ledger.link(origin, target)
                self._confirm(link, mode, self.ledger.event(link.mirror))
            case DeleteMirror(target=target):
                link = self.ledger.link(origin, target)
                self._delete(link.mirror)
                self.ledger.drop_link(link, mirror_deleted=True)
            case DropLink(target=target):
                self.ledger.drop_link(self.ledger.link(origin, target))
            case UpdateOrigin(content=content):
                provider, cal_id = self._remote(origin.cal)
                etag = self.ledger.event(origin).etag
                self.ledger.put_intent(origin, etag, content)
                try:
                    event = provider.update(cal_id, origin.id, content, None, etag)
                except UNTOUCHED:
                    self.ledger.clear_intent(origin)
                    raise
                self.ledger.clear_intent(origin, event)
                self._check_times(origin, content, event)
            case RecreateOrigin(new_id=new_id, content=content):
                provider, cal_id = self._remote(origin.cal)
                try:
                    event = provider.create(cal_id, new_id, content, None)
                except AlreadyExists:  # re-created just before an earlier run died
                    event = provider.get(cal_id, new_id)
                    if content_hash(event.content) != content_hash(content):
                        event = provider.update(cal_id, new_id, content, None, event.etag)
                self.ledger.replace_origin(origin, event)
                return Key(origin.cal, new_id)
            case DeleteOrigin():
                self._delete(origin)
                self.ledger.mark_deleted(origin)
        return origin

    def _create_mirror(self, origin: Key, action: CreateMirror) -> None:
        provider, cal_id = self._remote(action.target)
        wanted = render(action.mode, self.ledger.event(origin).content)
        event_id, generation = action.mirror_id, action.generation
        for _ in range(MAX_GENERATIONS):
            link = Link(origin, action.target, event_id, generation, pending=True)
            marker = Marker(origin, action.target, event_id, generation)
            # Written first: if we die after creating the event, the next run knows it is ours.
            self.ledger.put_link(link)
            try:
                event = provider.create(cal_id, event_id, wanted, marker)
            except AlreadyExists:
                try:
                    event = provider.get(cal_id, event_id)
                except NotFound:  # the id belongs to a deleted event: move to the next one
                    generation += 1
                    event_id = mirror_id(origin, action.target, generation)
                    continue
                if content_hash(event.content) != content_hash(wanted) or event.marker != marker:
                    event = provider.update(cal_id, event_id, wanted, marker, event.etag)
            self._confirm(link, action.mode, event, wanted)
            return
        raise ProviderError("could not find a free id for the copy")

    def _check_times(self, key: Key, wanted: Content, event: RemoteEvent) -> None:
        if not same_schedule(wanted, event.content):
            self.mismatches.append(f"{key.cal}/{key.id}: was saved with different times than sent")

    def _confirm(
        self, link: Link, mode: str, event: RemoteEvent, wanted: Content | None = None
    ) -> None:
        if wanted:
            self._check_times(link.mirror, wanted, event)
        source = render(mode, self.ledger.event(link.origin).content)
        self.ledger.put_link(
            replace(
                link,
                pending=False,
                source_hash=content_hash(source),
                mirror_hash=content_hash(event.content),
            ),
            event,
        )

    def _delete(self, key: Key) -> None:
        provider, cal_id = self._remote(key.cal)
        known = self.ledger.event(key)
        try:
            # An interrupted create may exist without the ledger having seen it.
            etag = known.etag if known else provider.get(cal_id, key.id).etag
            provider.delete(cal_id, key.id, etag)
        except NotFound:
            pass  # already gone


def _reason(e: ProviderError) -> str:
    if isinstance(e, AuthError):
        return "sign-in was rejected; credentials need renewing"
    if isinstance(e, NotFound):
        return "calendar not found; skipped (its events are not treated as deleted)"
    return str(e) or type(e).__name__

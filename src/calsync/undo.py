"""Remove the copies calsync made, leaving every original alone."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

from .config import Config
from .ledger import Ledger, Link
from .model import Key, RemoteEvent, content_hash, render
from .providers.base import AuthError, NotFound, Provider, ProviderError

# Only calsync's own ids look like this. An event a person made, and later linked to another one
# with `review`, carries a marker too, but it is theirs and must stay.
OUR_ID = re.compile(r"c5[0-9a-f]{30}")


@dataclass
class UndoPlan:
    remove: list[tuple[Key, RemoteEvent]] = field(default_factory=list)
    keep: list[tuple[Key, str]] = field(default_factory=list)  # and why


def plan_undo(
    config: Config, providers: Mapping[str, Provider], ledger: Ledger, targets: Collection[str]
) -> UndoPlan:
    """Decide from what is in the calendars now, so it works even without a ledger."""
    links = {link.mirror: link for link in ledger.state().links}
    read: dict[str, dict[str, RemoteEvent]] = {}
    plan = UndoPlan()

    def events(name: str) -> dict[str, RemoteEvent]:
        if name not in read:
            cal = config.calendars[name]
            cal_id = cal.id or ledger.remote_id(name)
            if cal_id is None:
                read[name] = {}
            else:
                changes = providers[cal.provider].fetch(cal_id, None, {})
                read[name] = {e.id: e for e in changes.events}
                if name in targets:
                    plan.keep += [(Key(name, i), "could not be read") for i in changes.unreadable]
        return read[name]

    for target in targets:
        for event in events(target).values():
            key = Key(target, event.id)
            link = links.get(key)
            marked = event.marker is not None and event.marker.belongs_to(key)
            if not marked and link is None:
                continue
            if not marked or not OUR_ID.fullmatch(event.id):
                reason = "you made this one yourself"
            elif event.other_attendees:
                reason = "it has other people on it"
            elif event.marker.origin.cal not in config.calendars:
                reason = "the calendar of its original is not in the config"
            else:
                origin = events(event.marker.origin.cal).get(event.marker.origin.id)
                reason = _reason_to_keep(event, origin, link)
            if reason:
                plan.keep.append((key, reason))
            else:
                plan.remove.append((key, event))
    return plan


def _reason_to_keep(copy: RemoteEvent, origin: RemoteEvent | None, link: Link | None) -> str:
    if origin is None:
        return "its original is gone, so this may be the only one left"
    current = content_hash(copy.content)
    if current in {content_hash(render(mode, origin.content)) for mode in ("full", "busy")}:
        return ""
    if link and not link.pending and link.mirror_hash == current:
        return ""
    return "it has a change that was never synced"


def carry_out(
    plan: UndoPlan,
    config: Config,
    providers: Mapping[str, Provider],
    ledger: Ledger,
    targets: Collection[str],
) -> int:
    """Delete the copies. Returns how many; anything that fails is moved to `plan.keep`."""
    # Recorded first. Otherwise the next sync would take these for a person's deletions and
    # delete the originals, or simply make the copies again.
    ledger.set_undone(targets)
    links = {link.mirror: link for link in ledger.state().links}
    done = 0
    for key, event in plan.remove:
        cal = config.calendars[key.cal]
        try:
            providers[cal.provider].delete(
                cal.id or ledger.remote_id(key.cal), event.id, event.etag
            )
        except NotFound:
            pass
        except AuthError:
            raise
        except ProviderError as e:
            plan.keep.append((key, f"could not be removed ({e})"))
            continue
        if key in links:
            ledger.drop_link(links[key], mirror_deleted=True)
        done += 1
    return done

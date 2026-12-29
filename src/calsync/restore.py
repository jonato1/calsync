"""Put events back from a backup. Never deletes anything and never invites anyone."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .model import Key, RemoteEvent, content_hash, derived_id
from .providers.base import AlreadyExists, AuthError, Provider, ProviderError, Saved

ATTEMPTS = 5  # an id that was restored and deleted again cannot always be reused


@dataclass
class RestorePlan:
    add: list[Saved] = field(default_factory=list)  # no longer in the calendar
    change: list[tuple[Saved, RemoteEvent]] = field(default_factory=list)  # differs now
    differs: int = 0  # changed since the backup, but not asked for
    copies: int = 0  # calsync's own copies: sync makes those again from their originals
    skipped: list[str] = field(default_factory=list)


def read_backup(folder: Path, file_name: str) -> dict[str, str]:
    return {f.suffix[1:]: f.read_text() for f in folder.glob("*") if f.stem == file_name}


def plan_restore(
    provider: Provider,
    cal: str,
    cal_id: str,
    files: dict[str, str],
    changed: bool = False,
    title: str = "",
) -> RestorePlan:
    saved, unreadable = provider.saved(files)
    now = provider.fetch(cal_id, None, {})
    by_id = {e.id: e for e in now.events}
    by_uid = {e.uid: e for e in now.events}
    plan = RestorePlan(skipped=[f"{i}: could not be read from the backup" for i in unreadable])
    for item in saved:
        event = item.event
        if title.casefold() not in event.content.title.casefold():
            continue
        if event.marker and event.marker.belongs_to(Key(cal, event.id)):
            plan.copies += 1
            continue
        current = by_id.get(event.id) or by_uid.get(event.uid)
        if current is None:
            ids = (_new_id(cal, event, n) for n in range(ATTEMPTS))
            current = next((by_id[i] for i in ids if i in by_id), None)
        if current is None and event.id in now.unreadable:
            plan.skipped.append(f"{event.id}: the one in the calendar could not be read")
        elif current is None:
            plan.add.append(item)
        elif content_hash(current.content) != content_hash(event.content):
            if not changed:
                plan.differs += 1
            elif current.other_attendees:
                plan.skipped.append(f"{event.id}: has other people on it; not touched")
            else:
                plan.change.append((item, current))
    return plan


def carry_out(plan: RestorePlan, provider: Provider, cal: str, cal_id: str) -> int:
    """Returns how many were restored; anything that fails is added to `plan.skipped`."""
    done = 0
    for item in plan.add:
        done += _attempt(plan, item, lambda item=item: _add(provider, cal, cal_id, item))
    for item, current in plan.change:
        done += _attempt(
            plan,
            item,
            lambda item=item, current=current: provider.update(
                cal_id, current.id, item.event.content, None, current.etag
            ),
        )
    return done


def _attempt(plan: RestorePlan, item: Saved, write) -> bool:
    try:
        write()
    except AuthError:
        raise
    except ProviderError as e:
        plan.skipped.append(f"{item.event.id}: could not be restored ({e})")
        return False
    return True


def _add(provider: Provider, cal: str, cal_id: str, item: Saved) -> None:
    for n in range(ATTEMPTS):
        try:
            provider.restore(cal_id, _new_id(cal, item.event, n), item)
            return
        except AlreadyExists:
            continue
    raise ProviderError("no free id")


def _new_id(cal: str, event: RemoteEvent, n: int) -> str:
    """The same every time, so running a restore twice does not make two of anything."""
    return derived_id("restored", cal, event.uid, n)

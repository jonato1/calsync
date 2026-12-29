"""Export every mapped calendar to files, keeping 30 days."""

from __future__ import annotations

import re
import shutil
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .accounts import write_private
from .config import Config
from .ledger import Ledger
from .providers.base import Provider

KEEP_DAYS = 30
STAMP = "%Y-%m-%dT%H%M%SZ"


@dataclass
class BackupResult:
    folder: Path
    counts: dict[str, int] = field(default_factory=dict)  # calendar -> events saved
    skipped: list[str] = field(default_factory=list)  # calendars that do not exist yet


def back_up(
    config: Config,
    providers: Mapping[str, Provider],
    ledger: Ledger,
    root: Path,
    now: datetime | None = None,
) -> BackupResult:
    """All or nothing: a failed backup leaves no folder that could be mistaken for a good one."""
    now = now or datetime.now(UTC)
    final = root / now.strftime(STAMP)
    if final.exists():
        raise FileExistsError(f"{final} already exists")
    partial = root / (final.name + ".partial")
    result = BackupResult(final)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    partial.mkdir(mode=0o700)
    try:
        for cal in config.calendars.values():
            cal_id = cal.id or ledger.remote_id(cal.name)
            if cal_id is None:
                result.skipped.append(cal.name)
                continue
            files = providers[cal.provider].export(cal_id)
            for extension, text in files.items():
                write_private(partial / f"{safe_name(cal.name)}.{extension}", text)
            events = re.findall(
                r"^BEGIN:VEVENT\r?$[\s\S]*?^END:VEVENT\r?$", files["ics"], re.MULTILINE
            )
            result.counts[cal.name] = sum("\nRECURRENCE-ID" not in e for e in events)
        partial.rename(final)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    _prune(root, now)
    return result


def is_due(root: Path, now: datetime | None = None, calendars: Collection[str] = ()) -> bool:
    """True unless a backup from the last day has all these calendars.

    A calendar that was only just turned on is therefore saved before anything is written to it.
    """
    now = now or datetime.now(UTC)
    for folder in root.iterdir() if root.exists() else ():
        try:
            made = datetime.strptime(folder.name, STAMP).replace(tzinfo=UTC)
        except ValueError:
            continue
        saved = {f.stem for f in folder.iterdir()}
        recent = timedelta(0) <= now - made < timedelta(days=1)
        if recent and {safe_name(c) for c in calendars} <= saved:
            return False
    return True


def _prune(root: Path, now: datetime) -> None:
    """Remove only folders this module named, and only after a new backup succeeded."""
    for folder in root.iterdir():
        try:
            made = datetime.strptime(folder.name, STAMP).replace(tzinfo=UTC)
        except ValueError:
            continue
        if folder.is_dir() and not folder.is_symlink() and now - made > timedelta(days=KEEP_DAYS):
            shutil.rmtree(folder)


def safe_name(name: str) -> str:
    return re.sub(r"[^\w.-]", "_", name).lstrip(".") or "_"

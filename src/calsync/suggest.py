"""Draft a config that gives every Apple calendar its own Google calendar."""

from __future__ import annotations

import json
import re

from .providers.base import CalendarInfo


def suggest_config(icloud: list[CalendarInfo], google: list[CalendarInfo]) -> str:
    unclaimed = {}
    for info in google:
        unclaimed.setdefault(info.title.strip().casefold(), info)
    used = set(unclaimed)  # titles that exist or will: calsync never creates a second one
    taken: set[str] = set()
    calendars, pairs, routes = [], [], []
    for info in icloud:
        name = _slug(info.title, taken)
        calendars.append(f"  i_{name}: {{ provider: icloud, id: {json.dumps(info.id)} }}")
        match = unclaimed.pop(info.title.strip().casefold(), None)
        if match:
            target = f"id: {json.dumps(match.id)}"
        else:
            title = _unused(info.title.strip() or name, used)
            target = f"create_as: {json.dumps(title, ensure_ascii=False)}"
        calendars.append(f"  g_{name}: {{ provider: google, {target} }}")
        if info.writable and (match is None or match.writable):
            pairs.append(f"  - [i_{name}, g_{name}]")
        elif match is None or match.writable:
            routes.append(f"  - {{ from: i_{name}, to: g_{name}, writeback: false }}")
        else:
            calendars.pop()
            calendars.append(f"  # g_{name} left out: the matching Google calendar is read-only")
    lines = ["lookback_days: 30", "", "calendars:", *calendars]
    if pairs:
        lines += ["", "pairs:", *pairs]
    if routes:
        lines += ["", "routes:  # you can only read these Apple calendars", *routes]
    if unclaimed:
        lines += ["", "# Google calendars with no Apple calendar of the same name:"]
        for info in unclaimed.values():
            lines.append(
                f"#   {_one_line(info.title)}: {{ provider: google, id: {json.dumps(info.id)} }}"
            )
    return "\n".join(lines) + "\n"


def _slug(title: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_") or "calendar"
    return _unused(base, taken, "_")


def _unused(base: str, used: set[str], separator: str = " ") -> str:
    name, n = base, 2
    while name.casefold() in used:
        name, n = f"{base}{separator}{n}", n + 1
    used.add(name.casefold())
    return name


def _one_line(text: str) -> str:
    return " ".join(text.split())

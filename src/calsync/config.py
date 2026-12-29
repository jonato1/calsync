"""Config parsing, validation, and a plain-English description of the routes."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

PROVIDERS = ("google", "icloud")
MODES = ("full", "busy")


class ConfigError(Exception):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("\n".join(problems))


@dataclass(frozen=True)
class Calendar:
    name: str
    provider: str
    id: str | None = None
    create_as: str | None = None  # title of a calendar calsync should create if needed


@dataclass(frozen=True)
class Rule:
    to: str
    if_title_contains: str | None = None  # None = default


@dataclass(frozen=True)
class Route:
    source: str
    rules: tuple[Rule, ...]
    choose: bool = False
    mode: str = "full"
    writeback: bool = True

    @property
    def targets(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(r.to for r in self.rules))

    def pick(self, title: str) -> str | None:
        for rule in self.rules:
            if (
                rule.if_title_contains is None
                or rule.if_title_contains.casefold() in title.casefold()
            ):
                return rule.to
        return None


@dataclass(frozen=True)
class Config:
    calendars: dict[str, Calendar]
    routes: tuple[Route, ...]
    lookback_days: int = 30
    # The calendars calsync may write to, with the title each must really have. None means the
    # setting was left out, and then only calendars named as test calendars can be written to.
    write_to: dict[str, str] | None = None
    paused: frozenset[tuple[str, str]] = frozenset()  # (source, target) of routes turned off

    def is_on(self, route: Route) -> bool:
        """A route is on only if calsync may write everywhere the route needs to."""
        needs = {*route.targets, *([route.source] if route.writeback else [])}
        return self.write_to is None or needs <= self.write_to.keys()

    def active(self, undone: Collection[str] = ()) -> Config:
        """Just the routes that are on, and the calendars they use. The rest are left alone."""
        on, off = [], []
        for route in self.routes:
            touches = {route.source, *route.targets}
            (on if self.is_on(route) and not touches & set(undone) else off).append(route)
        used = {c for r in on for c in (r.source, *r.targets)}
        return replace(
            self,
            calendars={n: c for n, c in self.calendars.items() if n in used}
            if off
            else self.calendars,
            routes=tuple(on),
            paused=frozenset((r.source, t) for r in off for t in r.targets),
        )

    def routes_from(self, cal: str) -> list[Route]:
        return [r for r in self.routes if r.source == cal]

    def route_between(self, source: str, target: str) -> Route | None:
        return next((r for r in self.routes_from(source) if target in r.targets), None)


def load_config(path: str | Path) -> Config:
    try:
        data = yaml.safe_load(Path(path).read_text())
    except OSError as e:
        raise ConfigError([f"cannot read {path}: {e.strerror}"]) from e
    except yaml.YAMLError as e:
        raise ConfigError([f"{path} is not valid YAML: {e}"]) from e
    return parse_config(data)


def parse_config(data: object) -> Config:
    if not isinstance(data, dict):
        raise ConfigError(["the config must be a mapping with 'calendars' and 'routes'"])
    problems: list[str] = []
    _unknown_keys(
        data, {"calendars", "routes", "pairs", "lookback_days", "write_to"}, "config", problems
    )

    lookback = data.get("lookback_days", 30)
    if type(lookback) is not int or lookback < 0:
        problems.append("lookback_days must be a whole number, 0 or more")

    calendars = _parse_calendars(data.get("calendars"), problems)
    routes: list[Route] = []
    for i, raw in enumerate(_as_list(data, "pairs", problems), 1):
        if not (isinstance(raw, list) and len(raw) == 2 and all(isinstance(c, str) for c in raw)):
            problems.append(f"pair {i}: expected two calendar names, like [i_home, g_home]")
            continue
        a, b = raw
        routes += [Route(a, (Rule(b),)), Route(b, (Rule(a),))]
    for i, raw in enumerate(_as_list(data, "routes", problems), 1):
        if route := _parse_route(raw, f"route {i}", problems):
            routes.append(route)
    if not routes and not problems:
        problems.append("no routes or pairs are defined")

    seen: set[tuple[str, str]] = set()
    for route in routes:
        for name in dict.fromkeys((route.source, *route.targets)):
            if name not in calendars:
                problems.append(f"unknown calendar '{name}' in a route from '{route.source}'")
        for target in route.targets:
            if target == route.source:
                problems.append(f"'{target}' is routed to itself")
            if (route.source, target) in seen:
                problems.append(f"duplicate route from '{route.source}' to '{target}'")
            seen.add((route.source, target))

    write_to = _parse_write_to(data, calendars, problems)
    if problems:
        raise ConfigError(list(dict.fromkeys(problems)))
    return Config(calendars, tuple(routes), lookback, write_to)


def _parse_write_to(
    data: dict, calendars: dict[str, Calendar], problems: list[str]
) -> dict[str, str] | None:
    if "write_to" not in data:
        return None
    raw = data["write_to"] or {}
    if not isinstance(raw, dict):
        problems.append("write_to must list calendars with their titles, like  g_home: Home")
        return {}
    for name, title in raw.items():
        if name not in calendars:
            problems.append(f"write_to: unknown calendar '{name}'")
        elif not isinstance(title, str) or not title.strip():
            problems.append(f"write_to: give the exact title of '{name}'")
        elif calendars[name].create_as not in (None, title):
            problems.append(f"write_to: the title of '{name}' does not match its create_as")
    return dict(raw)


def _parse_calendars(raw: object, problems: list[str]) -> dict[str, Calendar]:
    if not isinstance(raw, dict) or not raw:
        problems.append("'calendars' must list at least one calendar")
        return {}
    out: dict[str, Calendar] = {}
    used: dict[tuple[str, str, str], str] = {}
    for name, item in raw.items():
        where = f"calendar '{name}'"
        # Kept in the result even if invalid, so routes do not also report it as unknown.
        out[name] = Calendar(str(name), "")
        if not isinstance(item, dict):
            problems.append(f"{where}: expected provider and id")
            continue
        _unknown_keys(item, {"provider", "id", "create_as"}, where, problems)
        provider, cal_id, create_as = (item.get(k) for k in ("provider", "id", "create_as"))
        if provider not in PROVIDERS:
            problems.append(f"{where}: provider must be one of {', '.join(PROVIDERS)}")
        if bool(cal_id) == bool(create_as):
            problems.append(f"{where}: give exactly one of id or create_as")
            continue
        if create_as and provider == "icloud":
            problems.append(f"{where}: create_as is only supported for Google calendars")
        ref = (str(provider), "id" if cal_id else "create_as", str(cal_id or create_as))
        if ref in used:
            problems.append(f"{where}: is the same calendar as '{used[ref]}'")
        used[ref] = name
        out[name] = Calendar(
            str(name),
            str(provider),
            str(cal_id) if cal_id else None,
            str(create_as) if create_as else None,
        )
    return out


def _parse_route(raw: object, where: str, problems: list[str]) -> Route | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("from"), str):
        problems.append(f"{where}: expected a mapping with 'from'")
        return None
    source = raw["from"]
    where = f"{where} (from '{source}')"
    _unknown_keys(raw, {"from", "to", "choose", "mode", "writeback"}, where, problems)
    if ("to" in raw) == ("choose" in raw):
        problems.append(f"{where}: give exactly one of to or choose")
        return None

    mode = raw.get("mode", "full")
    if mode not in MODES:
        problems.append(f"{where}: mode must be one of {', '.join(MODES)}")
    writeback = raw.get("writeback", mode == "full")
    if not isinstance(writeback, bool):
        problems.append(f"{where}: writeback must be true or false")
    elif mode == "busy" and writeback:
        problems.append(f"{where}: busy mode cannot use writeback: true")

    if "to" in raw:
        if not isinstance(raw["to"], str):
            problems.append(f"{where}: 'to' must be one calendar name")
            return None
        return Route(source, (Rule(raw["to"]),), False, mode, writeback)

    rules: list[Rule] = []
    choices = raw["choose"] if isinstance(raw["choose"], list) else []
    if not choices:
        problems.append(f"{where}: choose must be a list of rules")
    for i, item in enumerate(choices):
        keys = set(item) if isinstance(item, dict) else set()
        if not keys or not all(isinstance(v, str) and v for v in item.values()):
            problems.append(f"{where}: choose rule {i + 1} is not valid")
        elif keys == {"default"}:
            if i != len(choices) - 1:
                problems.append(f"{where}: default must be the last choose rule")
            rules.append(Rule(item["default"]))
        elif keys == {"if_title_contains", "to"}:
            rules.append(Rule(item["to"], item["if_title_contains"]))
        else:
            problems.append(
                f"{where}: choose rule {i + 1} needs if_title_contains and to, or default"
            )
    return Route(source, tuple(rules), True, mode, writeback) if rules else None


def _as_list(data: dict, key: str, problems: list[str]) -> list:
    value = data.get(key) or []
    if not isinstance(value, list):
        problems.append(f"'{key}' must be a list")
        return []
    return value


def _unknown_keys(raw: dict, allowed: set[str], where: str, problems: list[str]) -> None:
    for key in raw:
        if key not in allowed:
            problems.append(f"{where}: unknown setting '{key}'")


def describe(config: Config) -> str:
    """The resolved routes in plain English."""
    lines = ["Calendars:"]
    for cal in config.calendars.values():
        provider = {"google": "Google", "icloud": "iCloud"}[cal.provider]
        origin = f'created by calsync as "{cal.create_as}"' if cal.create_as else "existing"
        lines.append(f"  {cal.name}: {provider}, {origin}")
    lines += ["", "Routes:"]
    for route in config.routes:
        what = "are copied" if route.mode == "full" else 'appear as "Busy" blocks (times only)'
        where = "to" if route.mode == "full" else "in"
        if route.choose:
            lines.append(f"  New events in {route.source} {what} {where} one calendar:")
            for rule in route.rules:
                if rule.if_title_contains is None:
                    lines.append(f"    - otherwise, {rule.to}")
                else:
                    lines.append(
                        f'    - {rule.to}, if the title contains "{rule.if_title_contains}"'
                    )
            if route.rules[-1].if_title_contains is not None:
                lines.append("    - otherwise, nowhere")
        else:
            lines.append(f"  Events created in {route.source} {what} {where} {route.targets[0]}.")
        lines.append(
            f"    Editing or deleting a copy changes the original in {route.source}."
            if route.writeback
            else f"    Changes to a copy are undone; only {route.source} can change it."
        )
        if config.write_to is not None:
            lines.append("    ON" if config.is_on(route) else "    OFF: nothing is written for it")
    unused = set(config.calendars) - {c for r in config.routes for c in (r.source, *r.targets)}
    if unused:
        lines += ["", f"Not used by any route: {', '.join(sorted(unused))}"]
    lines += [
        "",
        "Copies are never copied onward to a third calendar.",
        f"New copies are made for events from the last {config.lookback_days} days onward.",
    ]
    return "\n".join(lines)

"""Two-way calendar sync. `sync` is a dry run unless you add --apply."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import logging
import os
import signal
import sys
import time
from collections import Counter
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from . import restore as restoring
from . import undo as undoing
from .accounts import TEST_PREFIX, Accounts, SetupError, require_owner
from .backup import back_up, is_due, safe_name
from .config import Config, ConfigError, describe, load_config
from .engine import Engine, Report
from .ledger import Ledger, LedgerError
from .model import Key
from .planner import Match, describe_action
from .providers.base import NotFound, Provider, ProviderError
from .service import Monitor, Service
from .suggest import suggest_config

OK, ATTENTION, SETUP = 0, 1, 2


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.run(args)
    except ConfigError as e:
        print("Config problems:", *(f"  - {p}" for p in e.problems), sep="\n", file=sys.stderr)
    except SetupError as e:
        print(f"Setup needed: {e}", file=sys.stderr)
    except (ProviderError, LedgerError) as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return ATTENTION
    return SETUP


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="calsync", description=__doc__)

    def place(name, default, text):
        # In the container these come from the environment, so commands there stay short.
        value = Path(os.environ.get(f"CALSYNC_{name.upper()}", default))
        parser.add_argument(f"--{name}", type=Path, default=value, help=text)

    place("config", "config.yaml", "which calendars and routes to use")
    place("env", ".env", "file with the iCloud sign-in")
    place("data", "data", "folder for tokens, ledger and backups")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, run, text):
        command = commands.add_parser(name, help=text, description=text)
        command.set_defaults(run=run)
        return command

    add("routes", _routes, "check the config and print the routes in plain English")
    add("auth", _auth, "sign in to Google in your browser (read-only access)")
    listing = add("list-calendars", _list, "show the calendars in both accounts")
    listing.add_argument("--suggest", action="store_true", help="print a one-to-one config draft")
    add("backup", _backup, "save every calendar in the config to files")
    sync = add("sync", _sync, "show what a sync would do, or do it with --apply")
    sync.add_argument("--apply", action="store_true", help="really make the changes")
    sync.add_argument(
        "--allow-deletes",
        nargs="+",
        default=[],
        metavar="CALENDAR",
        help="permit a mass deletion in these calendars, this time only",
    )
    sync.add_argument("--titles", action="store_true", help="include event titles and dates")
    sync.add_argument("--all", action="store_true", help="dry run of every route, on or off")
    service = add("run", _run, "keep syncing until stopped, for unattended use")
    service.add_argument("--every", type=float, default=5, metavar="MINUTES")
    review = add("review", _review, "decide on events that may already exist on both sides")
    review.add_argument("--same", nargs="+", default=[], metavar="CODE", help="link them")
    review.add_argument("--different", nargs="+", default=[], metavar="CODE", help="copy both")
    add("rebuild", _rebuild, "recreate a lost ledger from the copies in your calendars")
    undo = add("undo", _undo, "remove the copies calsync made; originals are never touched")
    undo.add_argument("--in", nargs="+", default=[], metavar="CALENDAR", dest="targets")
    undo.add_argument("--apply", action="store_true", help="really remove them")
    undo.add_argument("--cancel", action="store_true", help="let these calendars sync again")
    restore = add("restore", _restore, "put events back from a backup; without one, list them")
    restore.add_argument("backup", nargs="?", help="a folder name such as 2027-01-31T060000Z")
    restore.add_argument("--calendar", metavar="NAME")
    restore.add_argument("--title", default="", help="only events whose title contains this")
    restore.add_argument("--changed", action="store_true", help="also put back old versions")
    restore.add_argument("--titles", action="store_true", help="show titles and dates")
    restore.add_argument("--apply", action="store_true", help="really restore them")
    add("google-setup", _google_setup, "create missing Google calendars and share them")
    return parser


def _routes(args) -> int:
    print(describe(load_config(args.config)))
    return OK


def _auth(args) -> int:
    Accounts(args.data, args.env).google_sign_in()
    print("Signed in to Google with read-only access.")
    return OK


def _list(args) -> int:
    providers = Accounts(args.data, args.env).connect()
    icloud, google = (providers[k].list_calendars() for k in ("icloud", "google"))
    if args.suggest:
        print(suggest_config(icloud, google), end="")
        return OK
    for title, calendars in (("iCloud", icloud), ("Google", google)):
        print(f"{title}:")
        for info in calendars:
            print(f"  {info.title}{'' if info.writable else '  [read-only]'}\n      id: {info.id}")
    return OK


def _private_name(args, name: str, suffix: str = "") -> Path:
    """config.yaml uses the plain name. Any other config gets files of its own."""
    stem = args.config.stem
    return args.data / (f"{name}{suffix}" if stem == "config" else f"{name}-{stem}{suffix}")


def _kinds(config: Config) -> set[str]:
    return {c.provider for c in config.calendars.values()}


def _connect(args) -> tuple[Config, dict, Ledger]:
    """For reading. Without a ledger on disk, an empty one in memory is used."""
    config = load_config(args.config)
    providers = Accounts(args.data, args.env).connect(_kinds(config))
    path = _private_name(args, "ledger", ".sqlite")
    return config, providers, Ledger(path) if path.exists() else Ledger()


@contextmanager
def _open_ledger(args) -> Iterator[Ledger]:
    """The real ledger, for one process at a time."""
    path = _private_name(args, "ledger", ".sqlite")
    args.data.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise SetupError("another calsync is already running with this config") from e
        os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
        ledger = Ledger(path)
        try:
            yield ledger
        finally:
            ledger.close()
    finally:
        os.close(lock)


def _approve(config: Config, providers: dict, ledger: Ledger, names: Collection[str]) -> None:
    """Unlock the calendars named in write_to, after checking each is the one it claims to be."""
    if config.write_to is None:
        return _require_test_calendars(config, providers)
    for name in names:
        if name not in config.write_to:
            continue
        cal = config.calendars[name]
        cal_id = cal.id or ledger.remote_id(name)
        if cal_id is None:
            raise SetupError(f"{name} does not exist yet; run: calsync google-setup")
        try:
            actual = providers[cal.provider].approve(cal_id, config.write_to[name])
        except NotFound as e:
            raise ProviderError(f"{name}: not found, or not shared with calsync") from e
        if actual is not None:
            raise SetupError(
                f'{name}: write_to expects the title "{config.write_to[name]}", but the '
                f'calendar is called "{actual}". Nothing was written'
            )


def _require_test_calendars(config: Config, providers: dict[str, Provider]) -> None:
    """Explain the lock up front. `Guarded` enforces it on every write regardless."""
    locked = []
    for cal in config.calendars.values():
        title = cal.create_as or providers[cal.provider].title(cal.id)
        if not title.startswith(TEST_PREFIX):
            locked.append(cal.name)
    if locked:
        raise SetupError(
            f'without write_to in the config, only calendars named "{TEST_PREFIX}..." can be '
            f"written to. Locked: {', '.join(locked)}"
        )


def _backup(args) -> int:
    config, providers, ledger = _connect(args)
    result = back_up(config, providers, ledger, _private_name(args, "backups"))
    for name, count in result.counts.items():
        print(f"  {name}: {count} events")
    for name in result.skipped:
        print(f"  {name}: skipped, it does not exist yet")
    print(f"Saved to {result.folder}")
    return OK


def _sync(args) -> int:
    if not args.apply:
        config, providers, ledger = _connect(args)
        active = config.active(ledger.undone())
        if args.all or not active.routes:
            active = config
            if config.write_to is not None:
                print("Showing every route, including those that are off.")
        report = Engine(active, providers, ledger).run(allow_deletes=args.allow_deletes)
        print(format_report(report, args.titles))
        return OK if report.ok else ATTENTION
    report, backup = _apply(args, args.allow_deletes)
    if backup:
        print(f"Backed up to {backup}")
    print(format_report(report, args.titles, applied=True))
    return OK if report.ok else ATTENTION


def _apply(args, allow_deletes: Collection[str] = ()) -> tuple[Report, Path | None]:
    """One real sync, after the daily backup if it is due."""
    config = load_config(args.config)
    if unknown := set(allow_deletes) - set(config.calendars):
        raise SetupError(f"unknown calendar in --allow-deletes: {', '.join(sorted(unknown))}")
    if not config.active().routes:
        raise SetupError("no route is on; add calendars to write_to in the config")
    providers = Accounts(args.data, args.env).connect_writable(_kinds(config))
    if config.write_to is None:
        _require_test_calendars(config, providers)
    backup = None
    with _open_ledger(args) as ledger:
        config = config.active(ledger.undone())
        if not config.routes:
            raise SetupError("undo turned everything off; see: calsync undo --help")
        if config.write_to is not None:
            _approve(config, providers, ledger, config.calendars)
        backups = _private_name(args, "backups")
        existing = [c.name for c in config.calendars.values() if c.id or ledger.remote_id(c.name)]
        if is_due(backups, calendars=existing):
            backup = _back_up(args, config, providers, ledger)
        report = Engine(config, providers, ledger).run(apply=True, allow_deletes=allow_deletes)
    return report, backup


def _run(args) -> int:
    if args.every < 1:
        raise SetupError("--every must be at least 1 minute")
    require_owner(args.data)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("urllib3").setLevel(logging.ERROR)  # its messages include addresses
    monitor = Monitor(Accounts(args.data, args.env).setting("HEALTHCHECK_URL"))
    if not monitor.url:
        logging.getLogger("calsync").warning("HEALTHCHECK_URL is not set: no alerts will be sent")

    def sync() -> Report:
        report, backup = _apply(args)
        if backup:
            logging.getLogger("calsync").info("daily backup saved")
        return report

    service = Service(sync, monitor, args.every * 60)
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: service.stop.set())
    service.run_forever()
    return OK


def _match_code(match: Match) -> str:
    """The same for both directions of a pair, and stable from run to run."""
    raw = repr(sorted([tuple(match.origin), tuple(match.other)]))
    return hashlib.sha256(raw.encode()).hexdigest()[:6]


def _review(args) -> int:
    config = load_config(args.config)
    providers = Accounts(args.data, args.env).connect(_kinds(config))
    with _open_ledger(args) as ledger:
        config = _on_or_all(config, ledger)
        engine = Engine(config, providers, ledger)
        report = engine.run()
        matches: dict[str, Match] = {}
        for match in report.plan.matches:
            matches.setdefault(_match_code(match), match)
        chosen = [*args.same, *args.different]
        if unknown := [c for c in chosen if c not in matches]:
            raise SetupError(f"no such match: {', '.join(unknown)}; run review to list them")
        if both := set(args.same) & set(args.different):
            raise SetupError(f"marked as both same and different: {', '.join(sorted(both))}")
        for code in dict.fromkeys(args.same):
            engine.link_match(matches.pop(code))
        for code in dict.fromkeys(args.different):
            engine.separate_match(matches.pop(code))
    if chosen:
        print(f"Recorded {len(set(chosen))}. No calendar was changed.")
    for code, match in matches.items():
        print(f"{code}:")
        for key in (match.origin, match.other):
            content = report.events[key].content
            title = " ".join(content.title.split())
            print(f'    {key.cal}: "{title}", {_when(content)}')
    print(f"{len(matches)} waiting for a decision.")
    return OK


def _when(content) -> str:
    value = content.start.value
    text = f"{value:%Y-%m-%d}" if content.start.all_day else f"{value:%Y-%m-%d %H:%M}"
    return text + (", repeats" if content.recurrence else "")


def _rebuild(args) -> int:
    config = load_config(args.config)
    providers = Accounts(args.data, args.env).connect(_kinds(config))
    with _open_ledger(args) as ledger:
        config = _on_or_all(config, ledger)
        notes = Engine(config, providers, ledger).rebuild()
        links = len(ledger.state().links)
    print(f"Rebuilt the ledger: {links} copies linked. No calendar was changed.")
    print(*(f"  - {n}" for n in notes), sep="\n", end="\n" if notes else "")
    return ATTENTION if notes else OK


def _on_or_all(config: Config, ledger: Ledger) -> Config:
    active = config.active(ledger.undone())
    return active if active.routes else config


def _undo(args) -> int:
    config = load_config(args.config)
    copied_to = dict.fromkeys(t for r in config.active().routes for t in r.targets)
    if unknown := set(args.targets) - copied_to.keys():
        raise SetupError(f"no route that is on copies into: {', '.join(sorted(unknown))}")
    targets = args.targets or list(copied_to)
    if not targets:
        raise SetupError("no route is on, so there is nothing to undo")
    if args.cancel:
        with _open_ledger(args) as ledger:
            ledger.clear_undone(targets)
        print(f"These will sync again from the next run: {', '.join(targets)}")
        return OK
    if not args.apply:
        config, providers, ledger = _connect(args)
        plan = undoing.plan_undo(config, providers, ledger, targets)
        print("Dry run. Nothing was changed.")
        _print_undo(plan, targets, "Would remove", len(plan.remove))
        return OK
    providers = Accounts(args.data, args.env).connect_writable(_kinds(config))
    with _open_ledger(args) as ledger:
        _approve(config, providers, ledger, targets)
        plan = undoing.plan_undo(config, providers, ledger, targets)
        print(f"Backed up to {_back_up_first(args, config, providers, ledger, targets)}")
        done = undoing.carry_out(plan, config, providers, ledger, targets)
    _print_undo(plan, targets, "Removed", done)
    print("They will not sync again unless you run the same command with --cancel.")
    return OK if done == len(plan.remove) else ATTENTION


def _print_undo(plan: undoing.UndoPlan, targets: list[str], verb: str, count: int) -> None:
    print(f"{verb} {count} copies from {', '.join(targets)}. Originals are not touched.")
    for key, reason in plan.keep:
        print(f"  - kept {key.cal}/{key.id}: {reason}")


def _back_up_first(args, config, providers, ledger, names: Collection[str]) -> Path:
    """These calendars and every one in use, so that it also counts as the daily backup."""
    names = {*names, *config.active().calendars}
    only = {n: c for n, c in config.calendars.items() if n in names}
    return _back_up(args, replace(config, calendars=only), providers, ledger)


def _back_up(args, config, providers, ledger) -> Path:
    while True:
        try:
            return back_up(config, providers, ledger, _private_name(args, "backups")).folder
        except FileExistsError:  # folders are named to the second
            time.sleep(0.2)


def _restore(args) -> int:
    config = load_config(args.config)
    root = _private_name(args, "backups")
    if not args.backup:
        for folder in sorted(root.glob("*Z")) if root.exists() else []:
            names = sorted({f.stem for f in folder.iterdir()})
            print(f"{folder.name}: {', '.join(names)}")
        print("To see what one would put back: calsync restore FOLDER --calendar NAME")
        return OK
    folder = root / args.backup
    if folder.parent != root or not folder.is_dir():
        raise SetupError(f"no backup called {args.backup}; run restore to list them")
    if args.calendar not in config.calendars:
        raise SetupError("give --calendar with a name from the config")
    cal = config.calendars[args.calendar]
    files = restoring.read_backup(folder, safe_name(cal.name))
    if not files:
        raise SetupError(f"{cal.name} is not in that backup")

    def plan_with(provider, ledger):
        cal_id = cal.id or ledger.remote_id(cal.name)
        if cal_id is None:
            raise SetupError(f"{cal.name} does not exist; run: calsync google-setup")
        return cal_id, restoring.plan_restore(
            provider, cal.name, cal_id, files, args.changed, args.title
        )

    accounts = Accounts(args.data, args.env)
    if not args.apply:
        _, providers, ledger = _connect(args)
        _, plan = plan_with(providers[cal.provider], ledger)
        print("Dry run. Nothing was changed.")
        _print_restore(plan, "Would put back", len(plan.add) + len(plan.change), args.titles)
        return OK
    if config.write_to is not None and cal.name not in config.write_to:
        raise SetupError(f"{cal.name} is not in write_to, so calsync may not change it")
    kinds = {cal.provider, *_kinds(config.active())}
    providers = accounts.connect_writable(kinds)
    with _open_ledger(args) as ledger:
        only = replace(config, calendars={cal.name: cal})
        _approve(only, providers, ledger, [cal.name])
        cal_id, plan = plan_with(providers[cal.provider], ledger)
        print(f"Backed up to {_back_up_first(args, config, providers, ledger, [cal.name])}")
        done = restoring.carry_out(plan, providers[cal.provider], cal.name, cal_id)
    _print_restore(plan, "Put back", done, args.titles)
    return OK if done == len(plan.add) + len(plan.change) else ATTENTION


def _print_restore(plan: restoring.RestorePlan, verb: str, count: int, titles: bool) -> None:
    print(f"{verb} {count} events.")
    for kind, items in (("missing", plan.add), ("changed", [s for s, _ in plan.change])):
        for item in items if titles else []:
            content = item.event.content
            print(f'  {kind}: "{" ".join(content.title.split())}", {_when(content)}')
    if guests := sum(s.event.other_attendees for s in plan.add):
        print(f"  {guests} had other people on them. They come back without those people.")
    if plan.differs:
        print(f"  {plan.differs} are different now and were left alone; --changed includes them.")
    if plan.copies:
        print(f"  {plan.copies} are calsync's copies; the next sync makes any that are missing.")
    print(*(f"  - {s}" for s in plan.skipped), sep="\n", end="\n" if plan.skipped else "")


def _google_setup(args) -> int:
    config = load_config(args.config)
    calendars = [
        c
        for c in config.calendars.values()
        if c.provider == "google" and (config.write_to is None or c.name in config.write_to)
    ]
    if not calendars:
        raise SetupError("add a Google calendar to write_to in the config first")
    provider, email = Accounts(args.data, args.env).google_setup()
    existing = provider.list_calendars()
    titles = {info.id: info.title for info in existing}
    managed = {info.managed_as: info.id for info in existing if info.managed_as}
    # Check everything before changing anything.
    for cal in calendars:
        title = cal.create_as or titles.get(cal.id)
        if title is None:
            raise SetupError(f"{cal.name}: no Google calendar has that id")
        if config.write_to is None and not title.startswith(TEST_PREFIX):
            raise SetupError(
                f"{cal.name}: without write_to in the config, setup is limited to calendars named "
                f'"{TEST_PREFIX}..."'
            )
        if config.write_to is not None and title.strip() != config.write_to[cal.name].strip():
            raise SetupError(f'{cal.name}: is called "{title}", which is not what write_to says')
        if cal.create_as and cal.name not in managed and title in titles.values():
            raise SetupError(f'{cal.name}: "{title}" already exists; use its id instead')
    with _open_ledger(args) as ledger:
        for cal in calendars:
            cal_id = cal.id or managed.get(cal.name)
            created = cal_id is None
            if created:
                cal_id = provider.create_calendar(cal.create_as, cal.name)
            provider.share(cal_id, email)
            ledger.bind(cal.name, "google", cal_id)
            print(f"  {cal.name}: {'created and shared' if created else 'shared'}")
            if cal.create_as:
                print(f'    for a config used elsewhere: {{ provider: google, id: "{cal_id}" }}')
    print("Done. calsync can now sync these Google calendars.")
    return OK


def format_report(report: Report, titles: bool = False, applied: bool = False) -> str:
    def label(key: Key) -> str:
        event = report.events.get(key)
        if not titles or event is None:
            return ""
        return f'  "{" ".join(event.content.title.split())}", {event.content.start.value:%Y-%m-%d}'

    if applied:
        alerts = [f"  - {a}" for a in report.alerts]
        failed = f", {report.failed} events failed and will be retried" if report.failed else ""
        notes = [f"  - {n}" for n in report.plan.notes]
        return "\n".join([f"Synced: {report.applied} steps done{failed}.", *notes, *alerts])

    lines = ["Dry run. Nothing was changed.", ""]
    lines += [f"Would create calendar {name}" for name in report.to_create]
    totals: Counter[str] = Counter()
    for group in report.plan.groups:
        for action in group.actions:
            text = describe_action(group.origin, action)
            totals[text.split()[0]] += 1
            lines.append(f"Would {text}{label(group.origin)}")
    if report.plan.notes:
        lines += ["", "For your information:", *(f"  - {n}" for n in report.plan.notes)]
    if report.alerts:
        lines += ["", "Needs attention:"]
        matches = {(m.origin, m.other) for m in report.plan.matches}
        lines += [f"  - {a}" for a in report.alerts]
        if titles:
            lines += [f"  - possible match:{label(a)}  /{label(b)}" for a, b in sorted(matches)]
    summary = ", ".join(f"{n} {verb}" for verb, n in totals.most_common()) or "nothing to do"
    return "\n".join([*lines, "", f"Summary: {summary}; {len(report.alerts)} need attention."])


if __name__ == "__main__":
    sys.exit(main())

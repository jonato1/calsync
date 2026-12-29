"""Two-way calendar sync. `sync` is a dry run unless you add --apply."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import logging
import os
import signal
import sys
from collections import Counter
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path

from .accounts import TEST_PREFIX, Accounts, SetupError, require_owner
from .backup import back_up, is_due
from .config import Config, ConfigError, describe, load_config
from .engine import Engine, Report
from .ledger import Ledger, LedgerError
from .model import Key
from .planner import Match, describe_action
from .providers.base import Provider, ProviderError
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
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--env", type=Path, default=Path(".env"))
    parser.add_argument("--data", type=Path, default=Path("data"), help="tokens, ledger, backups")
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
    service = add("run", _run, "keep syncing until stopped, for unattended use")
    service.add_argument("--every", type=float, default=5, metavar="MINUTES")
    review = add("review", _review, "decide on events that may already exist on both sides")
    review.add_argument("--same", nargs="+", default=[], metavar="CODE", help="link them")
    review.add_argument("--different", nargs="+", default=[], metavar="CODE", help="copy both")
    add("rebuild", _rebuild, "recreate a lost ledger from the copies in your calendars")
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


def _require_test_calendars(config: Config, providers: dict[str, Provider]) -> None:
    """Explain the lock up front. `Guarded` enforces it on every write regardless."""
    locked = []
    for cal in config.calendars.values():
        title = cal.create_as or providers[cal.provider].title(cal.id)
        if not title.startswith(TEST_PREFIX):
            locked.append(cal.name)
    if locked:
        raise SetupError(
            f'writing is limited to calendars named "{TEST_PREFIX}..." for now. '
            f"Locked: {', '.join(locked)}"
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
        report = Engine(config, providers, ledger).run(allow_deletes=args.allow_deletes)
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
    providers = Accounts(args.data, args.env).connect_writable(_kinds(config))
    _require_test_calendars(config, providers)
    backup = None
    with _open_ledger(args) as ledger:
        backups = _private_name(args, "backups")
        if is_due(backups):
            backup = back_up(config, providers, ledger, backups).folder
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
        notes = Engine(config, providers, ledger).rebuild()
        links = len(ledger.state().links)
    print(f"Rebuilt the ledger: {links} copies linked. No calendar was changed.")
    print(*(f"  - {n}" for n in notes), sep="\n", end="\n" if notes else "")
    return ATTENTION if notes else OK


def _google_setup(args) -> int:
    config = load_config(args.config)
    calendars = [c for c in config.calendars.values() if c.provider == "google"]
    provider, email = Accounts(args.data, args.env).google_setup()
    existing = provider.list_calendars()
    titles = {info.id: info.title for info in existing}
    managed = {info.managed_as: info.id for info in existing if info.managed_as}
    # Check everything before changing anything.
    for cal in calendars:
        title = cal.create_as or titles.get(cal.id)
        if title is None:
            raise SetupError(f"{cal.name}: no Google calendar has that id")
        if not title.startswith(TEST_PREFIX):
            raise SetupError(
                f'{cal.name}: setup is limited to calendars named "{TEST_PREFIX}..." for now'
            )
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

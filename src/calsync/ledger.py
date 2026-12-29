"""SQLite ledger: event relationships, the last-seen copy of each event, and sync tokens."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .model import Content, Key, Marker, RemoteEvent

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calendars (
    name TEXT PRIMARY KEY, provider TEXT NOT NULL, remote_id TEXT NOT NULL, sync_token TEXT,
    UNIQUE (provider, remote_id)
);
CREATE TABLE IF NOT EXISTS events (
    cal TEXT NOT NULL, id TEXT NOT NULL, uid TEXT NOT NULL, etag TEXT NOT NULL,
    updated TEXT NOT NULL, content TEXT NOT NULL, other_attendees INTEGER NOT NULL,
    marker TEXT, deleted INTEGER NOT NULL, PRIMARY KEY (cal, id)
);
CREATE TABLE IF NOT EXISTS links (
    origin_cal TEXT NOT NULL, origin_id TEXT NOT NULL, target TEXT NOT NULL,
    mirror_id TEXT NOT NULL, generation INTEGER NOT NULL, pending INTEGER NOT NULL,
    source_hash TEXT NOT NULL, mirror_hash TEXT NOT NULL,
    PRIMARY KEY (origin_cal, origin_id, target), UNIQUE (target, mirror_id)
);
CREATE TABLE IF NOT EXISTS separate (
    cal_a TEXT, id_a TEXT, cal_b TEXT, id_b TEXT, PRIMARY KEY (cal_a, id_a, cal_b, id_b)
);
CREATE TABLE IF NOT EXISTS intents (
    cal TEXT NOT NULL, id TEXT NOT NULL, etag TEXT NOT NULL, content TEXT NOT NULL,
    PRIMARY KEY (cal, id)
);
CREATE TABLE IF NOT EXISTS failures (
    cal TEXT NOT NULL, id TEXT NOT NULL, count INTEGER NOT NULL, PRIMARY KEY (cal, id)
);
"""


class LedgerError(Exception):
    pass


@dataclass(frozen=True)
class Link:
    """One origin-to-mirror relationship.

    source_hash: hash of what the origin called for when the mirror was last written.
    mirror_hash: hash of the mirror as the provider returned it. Empty hashes mean "unknown",
    which the planner treats as changed. `pending` is an intended write not yet confirmed.
    """

    origin: Key
    target: str
    mirror_id: str
    generation: int = 0
    pending: bool = False
    source_hash: str = ""
    mirror_hash: str = ""

    @property
    def mirror(self) -> Key:
        return Key(self.target, self.mirror_id)


@dataclass
class State:
    """Everything the planner needs to know about the world."""

    events: dict[Key, RemoteEvent] = field(default_factory=dict)
    links: list[Link] = field(default_factory=list)
    separate: set[tuple[Key, Key]] = field(default_factory=set)


class Ledger:
    def __init__(self, path: str | Path = ":memory:"):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def clone(self) -> Ledger:
        """An in-memory copy, so a dry run leaves the real ledger untouched."""
        copy = Ledger()
        self.db.backup(copy.db)
        return copy

    def close(self) -> None:
        self.db.close()

    # --- setup -------------------------------------------------------------------------------

    @property
    def initialized(self) -> bool:
        return self.db.execute("SELECT 1 FROM meta WHERE key='initialized'").fetchone() is not None

    def set_initialized(self) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('initialized', '1')")

    def undone(self) -> set[str]:
        """Calendars whose copies were removed by `undo`. They stay out of syncing until told."""
        rows = self.db.execute("SELECT value FROM meta WHERE key LIKE 'undone:%'")
        return {row[0] for row in rows}

    def set_undone(self, names: Iterable[str]) -> None:
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO meta VALUES (?,?)", [(f"undone:{n}", n) for n in names]
            )

    def clear_undone(self, names: Iterable[str]) -> None:
        with self.db:
            self.db.executemany("DELETE FROM meta WHERE key=?", [(f"undone:{n}",) for n in names])

    def remote_id(self, name: str) -> str | None:
        row = self.db.execute("SELECT remote_id FROM calendars WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    def bind(self, name: str, provider: str, remote_id: str) -> None:
        """Tie a config name to a real calendar. Repointing or renaming is refused."""
        known = self.remote_id(name)
        if known == remote_id:
            return
        if known is not None:
            raise LedgerError(
                f"calendar '{name}' now has a different id than the ledger recorded; "
                "give the new calendar a new name"
            )
        row = self.db.execute(
            "SELECT name FROM calendars WHERE provider=? AND remote_id=?", (provider, remote_id)
        ).fetchone()
        if row:
            raise LedgerError(f"calendar '{name}' is already in the ledger as '{row[0]}'")
        with self.db:
            self.db.execute(
                "INSERT INTO calendars (name, provider, remote_id) VALUES (?,?,?)",
                (name, provider, remote_id),
            )

    # --- last-seen events ----------------------------------------------------------------------

    def token(self, name: str) -> str | None:
        row = self.db.execute("SELECT sync_token FROM calendars WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    def present_etags(self, cal: str) -> dict[str, str]:
        rows = self.db.execute("SELECT id, etag FROM events WHERE cal=? AND NOT deleted", (cal,))
        return dict(rows)

    def save_fetch(
        self, cal: str, changed: Iterable[RemoteEvent], gone: Iterable[str], token: str | None
    ) -> None:
        """Store a fetch and its new sync token together, so no change can be lost."""
        with self.db:
            for event in changed:
                self._put_event(cal, event)
            self.db.executemany(
                "UPDATE events SET deleted=1 WHERE cal=? AND id=?", [(cal, i) for i in gone]
            )
            self.db.execute("UPDATE calendars SET sync_token=? WHERE name=?", (token, cal))

    def _put_event(self, cal: str, e: RemoteEvent) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,?,?,?)",
            (
                cal,
                e.id,
                e.uid,
                e.etag,
                e.updated.isoformat(),
                json.dumps(e.content.to_json()),
                e.other_attendees,
                json.dumps(e.marker.to_json()) if e.marker else None,
                e.deleted,
            ),
        )

    def put_event(self, cal: str, event: RemoteEvent) -> None:
        with self.db:
            self._put_event(cal, event)

    def mark_deleted(self, key: Key) -> None:
        with self.db:
            self.db.execute("UPDATE events SET deleted=1 WHERE cal=? AND id=?", key)

    def event(self, key: Key) -> RemoteEvent | None:
        row = self.db.execute("SELECT * FROM events WHERE cal=? AND id=?", key).fetchone()
        return _event(row) if row else None

    def forget_handled_deletions(self) -> None:
        """Drop deleted events that no link still needs."""
        with self.db:
            self.db.execute(
                """DELETE FROM events WHERE deleted
                   AND NOT EXISTS (SELECT 1 FROM links WHERE
                       (origin_cal=cal AND origin_id=id) OR (target=cal AND mirror_id=id))"""
            )

    # --- links -------------------------------------------------------------------------------

    def put_link(self, link: Link, event: RemoteEvent | None = None) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO links VALUES (?,?,?,?,?,?,?,?)",
                (
                    *link.origin,
                    link.target,
                    link.mirror_id,
                    link.generation,
                    link.pending,
                    link.source_hash,
                    link.mirror_hash,
                ),
            )
            if event:
                self._put_event(link.target, event)

    def link(self, origin: Key, target: str) -> Link | None:
        row = self.db.execute(
            "SELECT * FROM links WHERE origin_cal=? AND origin_id=? AND target=?",
            (*origin, target),
        ).fetchone()
        return _link(row) if row else None

    def drop_link(self, link: Link, mirror_deleted: bool = False) -> None:
        with self.db:
            if mirror_deleted:
                self.db.execute("UPDATE events SET deleted=1 WHERE cal=? AND id=?", link.mirror)
            self.db.execute(
                "DELETE FROM links WHERE origin_cal=? AND origin_id=? AND target=?",
                (*link.origin, link.target),
            )

    def replace_origin(self, old: Key, event: RemoteEvent) -> None:
        """Point every link at a re-created origin. Blank hashes force the mirrors to refresh."""
        with self.db:
            self._put_event(old.cal, event)
            self.db.execute(
                "UPDATE links SET origin_id=?, source_hash='' WHERE origin_cal=? AND origin_id=?",
                (event.id, *old),
            )

    def set_separate(self, a: Key, b: Key) -> None:
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO separate VALUES (?,?,?,?)", [(*a, *b), (*b, *a)]
            )

    def state(self) -> State:
        return State(
            events={
                Key(r[0], r[1]): _event(r)
                for r in self.db.execute("SELECT * FROM events ORDER BY cal, id")
            },
            links=[
                _link(r)
                for r in self.db.execute(
                    "SELECT * FROM links ORDER BY origin_cal, origin_id, target"
                )
            ],
            separate={
                (Key(a, b), Key(c, d)) for a, b, c, d in self.db.execute("SELECT * FROM separate")
            },
        )

    # --- writes to originals in progress -----------------------------------------------------

    def put_intent(self, key: Key, etag: str, content: Content) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO intents VALUES (?,?,?,?)",
                (*key, etag, json.dumps(content.to_json())),
            )

    def intents(self) -> list[tuple[Key, str, Content]]:
        rows = self.db.execute("SELECT * FROM intents ORDER BY cal, id")
        return [(Key(c, i), etag, Content.from_json(json.loads(j))) for c, i, etag, j in rows]

    def clear_intent(self, key: Key, event: RemoteEvent | None = None) -> None:
        with self.db:
            if event:
                self._put_event(key.cal, event)
            self.db.execute("DELETE FROM intents WHERE cal=? AND id=?", key)

    # --- failures ----------------------------------------------------------------------------

    def record_failure(self, key: Key) -> int:
        with self.db:
            self.db.execute(
                """INSERT INTO failures VALUES (?,?,1)
                   ON CONFLICT (cal, id) DO UPDATE SET count = count + 1""",
                key,
            )
        return self.db.execute("SELECT count FROM failures WHERE cal=? AND id=?", key).fetchone()[0]

    def clear_failure(self, key: Key) -> None:
        with self.db:
            self.db.execute("DELETE FROM failures WHERE cal=? AND id=?", key)


def _event(row: tuple) -> RemoteEvent:
    _, id_, uid, etag, updated, content, attendees, marker, deleted = row
    return RemoteEvent(
        id=id_,
        uid=uid,
        etag=etag,
        updated=datetime.fromisoformat(updated),
        content=Content.from_json(json.loads(content)),
        other_attendees=bool(attendees),
        marker=Marker.from_json(json.loads(marker)) if marker else None,
        deleted=bool(deleted),
    )


def _link(row: tuple) -> Link:
    cal, id_, target, mirror, generation, pending, source_hash, mirror_hash = row
    return Link(Key(cal, id_), target, mirror, generation, bool(pending), source_hash, mirror_hash)

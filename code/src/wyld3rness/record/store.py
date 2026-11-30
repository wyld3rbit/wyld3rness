"""Where the events live: the store port, and its SQLite implementation.

    append(event) ──► BEGIN IMMEDIATE ── last seq for the incident == event.seq - 1 ? ── INSERT ── COMMIT
                                                     │ no
                                                     ▼
                                               SeqConflict   (another writer got there first, or a gap)

Why SQLite, from the standard library
    One file, atomic transactions, and a primary key on (incident, seq), with
    no server and no new package. WAL mode lets readers run while a writer
    appends; `synchronous=FULL` with `fullfsync` (which macOS needs for a
    real flush to the disk) makes a committed event survive a crash of the
    process and of the machine.

One writer per incident, two locks
    `claim(incident)` takes an exclusive operating-system lock on a file of
    that incident's own (`<log>.locks/`), held for as long as the writer
    lives, and the kernel releases it when the writer's process ends, even
    by SIGKILL. A second writer is refused at once (`WriterBusy`), before it
    reads the log or runs a step, so a restart can never act beside a writer
    that is only slow. A crashed writer's lock is gone, so the restart takes
    over without waiting for a timeout. Behind it, `append` checks the
    number: `BEGIN IMMEDIATE` takes SQLite's write lock before reading the
    last `seq`, and an event that does not carry the next one is refused
    (`SeqConflict`), for a writer that skipped the claim.

What changes at scale
    One machine, one file, and a lock only that machine's kernel enforces.
    Writers on several machines need a shared store and a lease instead:
    Postgres with the same key and check, and a claim row with an expiry and
    a fencing number that every append carries. That is a swap behind
    `EventStore`; nothing that appends or folds changes.

Trust model
    The file is the incident's record, not a security boundary: anyone who can
    write the file can rewrite history. Integrity against a hostile writer
    (signing, an external log) is a later step.
"""

from __future__ import annotations

from collections.abc import Sequence
import fcntl
import hashlib
import os
from pathlib import Path
import sqlite3
from typing import Protocol

from wyld3rness.record.events import EVENT, Closed, Failed, Finished, Opened, Started

AnyEvent = Opened | Started | Finished | Failed | Closed

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    incident TEXT NOT NULL,
    seq INTEGER NOT NULL CHECK (seq >= 1),
    kind TEXT NOT NULL,
    at TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (incident, seq)
)
"""


class SeqConflict(RuntimeError):
    """An append was refused: its `seq` is not the incident's next one (another writer, or a gap)."""


class WriterBusy(RuntimeError):
    """Another live writer holds the incident."""


class EventStore(Protocol):
    """The port. Appends are all-or-nothing and in order; reads return an incident's events by `seq`."""

    def claim(self, incident: str) -> Claim:
        """Become the incident's only writer until the claim is released, or raise `WriterBusy`."""
        ...

    def append(self, event: AnyEvent) -> None:
        """Store `event`, or raise `SeqConflict` if its `seq` is not the incident's next."""
        ...

    def read(self, incident: str) -> list[AnyEvent]:
        """Every event of `incident`, in `seq` order. Empty for an incident never seen."""
        ...


class Claim(Protocol):
    """A held claim on one incident; `release()` gives it up."""

    def release(self) -> None:
        """Give the incident up. Idempotent."""
        ...


class _FileClaim:
    """An exclusive `flock` on the incident's lock file, released on `release()` or when the process ends."""

    def __init__(self, path: Path, incident: str) -> None:
        self._fd: int | None = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._fd)
            self._fd = None
            raise WriterBusy(f"{incident}: another live writer holds it") from None

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)  # closing the descriptor drops the lock
            self._fd = None


class SQLiteStore:
    """The event log in one SQLite file. Use `with SQLiteStore(path) as store:` or call `close()`."""

    def __init__(self, path: Path | str) -> None:
        # Autocommit mode: every transaction is opened explicitly below, so
        # none is left open by the driver between appends.
        self._path = Path(path)
        self._db = sqlite3.connect(str(path), isolation_level=None, timeout=10.0)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA fullfsync=ON")  # macOS: flush to the disk, not only to its cache; a no-op elsewhere
        self._db.execute(SCHEMA)

    def claim(self, incident: str) -> Claim:
        """Lock `incident` for this writer, or raise `WriterBusy`. The lock file's name is a hash: any id is safe."""
        locks = self._path.with_name(self._path.name + ".locks")
        locks.mkdir(exist_ok=True)
        return _FileClaim(locks / (hashlib.sha256(incident.encode()).hexdigest()[:32] + ".lock"), incident)

    def append(self, event: AnyEvent) -> None:
        """Insert `event` if its `seq` follows the incident's last one. Raises `SeqConflict` otherwise."""
        db = self._db
        db.execute("BEGIN IMMEDIATE")  # the write lock, before the last seq is read
        try:
            (last,) = db.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM events WHERE incident = ?", (event.incident,)
            ).fetchone()
            if event.seq != last + 1:
                raise SeqConflict(
                    f"{event.incident}: event {event.seq} refused, the log's next is {last + 1}; "
                    "another writer appended, or this writer is behind"
                )
            db.execute(
                "INSERT INTO events (incident, seq, kind, at, body) VALUES (?, ?, ?, ?, ?)",
                (event.incident, event.seq, event.kind, event.at, event.model_dump_json()),
            )
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")

    def read(self, incident: str) -> list[AnyEvent]:
        """Every event of `incident` by `seq`, each parsed as exactly one kind."""
        rows = self._db.execute("SELECT body FROM events WHERE incident = ? ORDER BY seq", (incident,)).fetchall()
        return [EVENT.validate_json(body) for (body,) in rows]

    def incidents(self) -> Sequence[str]:
        """Every incident in the file, in name order: what a restarted harness has to look at."""
        return [i for (i,) in self._db.execute("SELECT DISTINCT incident FROM events ORDER BY incident")]

    def close(self) -> None:
        """Close the connection. Every committed event is already on disk."""
        self._db.close()

    def __enter__(self) -> SQLiteStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

"""Store expiring credentials issued by the local P4 coordinator operator."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext, suppress
from hashlib import sha256
import math
import os
from pathlib import Path
from secrets import compare_digest, token_urlsafe
import sqlite3
import stat
from tempfile import mkstemp
import time

from suwan.adapters.artifacts import _publish_no_replace, remove_registered_artifact
from suwan.tasks.node_store import _id


DEFAULT_PAIRING_TTL_SECONDS = 900
MAX_PAIRING_TTL_SECONDS = 3600
_APPLICATION_ID = 0x53575034
_SCHEMA_VERSION = 3
_CLOCK_REFRESH_SECONDS = 0.25
_TOKEN_BYTES = 32
_TOKEN_LENGTH = 43
_SCHEMA = """
CREATE TABLE node_pairing (
    node_id TEXT PRIMARY KEY NOT NULL,
    digest BLOB NOT NULL CHECK (typeof(digest) = 'blob' AND length(digest) = 32),
    issued_at REAL NOT NULL,
    expires_at REAL NOT NULL CHECK (expires_at > issued_at),
    expired INTEGER NOT NULL DEFAULT 0 CHECK (expired IN (0, 1))
)
"""
_CLOCK_SCHEMA = """
CREATE TABLE pairing_clock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    observed_at REAL NOT NULL,
    tick REAL NOT NULL
)
"""


def validate_pairing_request(node_id: str, ttl_seconds: int) -> None:
    _id(node_id)
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= MAX_PAIRING_TTL_SECONDS:
        raise ValueError(f"pairing TTL must be in 1..{MAX_PAIRING_TTL_SECONDS} seconds")


class NodePairingStore:
    """Authorize requests against the current local pairing record."""

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic,
                 write_guard: Callable[[], AbstractContextManager[None]] | None = None) -> None:
        self.path = Path(os.path.abspath(path))
        self._clock = clock
        self._monotonic = monotonic
        self._write_guard = write_guard or nullcontext
        self._check_paths()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._database(write=True, create=True) as db:
            identity = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            objects = set(db.execute("SELECT type, name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"))
            old_schema = {("table", "node_pairing")}
            if (identity, version, objects) == (0, 0, set()):
                db.execute(_SCHEMA)
                db.execute(_CLOCK_SCHEMA)
                db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
                db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            elif identity == _APPLICATION_ID and version in (1, 2) and objects == old_schema:
                if version == 1:
                    db.execute("ALTER TABLE node_pairing ADD COLUMN expired INTEGER NOT NULL DEFAULT 0 CHECK (expired IN (0, 1))")
                db.execute(_CLOCK_SCHEMA)
                db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            elif (identity, version, objects) != (_APPLICATION_ID, _SCHEMA_VERSION,
                                                   old_schema | {("table", "pairing_clock")}):
                raise ValueError("file is not a supported P4 pairing database")

    def _check_paths(self) -> None:
        # SQLite may otherwise follow a redirected database or write its side files elsewhere.
        for suffix in ("", "-journal", "-wal", "-shm"):
            path = self.path.with_name(self.path.name + suffix)
            if path.is_symlink() or path.resolve() != path:
                raise ValueError("P4 pairing database path is redirected")
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("P4 pairing database requires regular local files")

    @contextmanager
    def _database(self, *, write: bool = False, exclusive: bool = False,
                  create: bool = False) -> Iterator[sqlite3.Connection]:
        self._check_paths()
        mode = "rwc" if create else "rw"
        guard = self._write_guard() if write or exclusive else nullcontext()
        with guard, closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=5.0)) as db, db:
            db.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE" if write else "BEGIN")
            if db.execute("PRAGMA main.journal_mode").fetchone()[0] != "delete":
                raise ValueError("P4 pairing database requires a rollback journal")
            if not create and db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID:
                raise ValueError("file is not a supported P4 pairing database")
            yield db

    def _now(self, db: sqlite3.Connection) -> tuple[float, float, bool]:
        wall, tick = self._clock(), self._monotonic()
        if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
               for value in (wall, tick)):
            raise ValueError("invalid pairing clock")
        anchor = db.execute("SELECT observed_at, tick FROM pairing_clock WHERE id = 1").fetchone()
        if anchor is None:
            return float(wall), float(tick), True
        observed, previous_tick = anchor
        # The monotonic counter is shared by local processes. If it resets, carry
        # forward the observed time without treating prior ticks as elapsed time.
        projected = observed + max(0, tick - previous_tick)
        now = max(wall, projected)
        if not math.isfinite(now):
            raise ValueError("invalid pairing clock")
        # Ordinary overlap stays read-only. Only a reset or a material forward
        # wall-clock correction needs to update the shared anchor.
        refresh = tick < previous_tick or wall - projected >= _CLOCK_REFRESH_SECONDS
        return float(now), float(tick), refresh

    @staticmethod
    def _save_clock(db: sqlite3.Connection, observed: float, tick: float) -> None:
        db.execute("""
            INSERT INTO pairing_clock VALUES (1, ?, ?)
            ON CONFLICT (id) DO UPDATE SET observed_at = excluded.observed_at, tick = excluded.tick
            """, (observed, tick))

    def _activate(self, db: sqlite3.Connection, node_id: str, token: str, ttl_seconds: int) -> None:
        issued, tick, _ = self._now(db)
        expires = issued + ttl_seconds
        if not issued < expires < math.inf:
            raise ValueError("invalid pairing expiration")
        self._save_clock(db, issued, tick)
        db.execute(
            """
            INSERT INTO node_pairing (node_id, digest, issued_at, expires_at) VALUES (?, ?, ?, ?)
            ON CONFLICT (node_id) DO UPDATE SET digest = excluded.digest,
                issued_at = excluded.issued_at, expires_at = excluded.expires_at, expired = 0
            """,
            (node_id, sha256(token.encode("ascii")).digest(), issued, expires),
        )

    def issue(self, node_id: str, ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS) -> str:
        """Issue a fresh token and invalidate the previous token for this device."""
        validate_pairing_request(node_id, ttl_seconds)
        token = token_urlsafe(_TOKEN_BYTES)
        with self._database(exclusive=True) as db:
            self._activate(db, node_id, token, ttl_seconds)
        return token

    def issue_file(self, node_id: str, path: Path, ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS) -> None:
        """Publish the private credential before committing its activation."""
        validate_pairing_request(node_id, ttl_seconds)
        token = token_urlsafe(_TOKEN_BYTES)
        contents = (token + "\n").encode("ascii")
        fd, name = mkstemp(prefix=".pairing-", dir=path.parent)
        stage = Path(name)
        delivered = False
        try:
            try:
                stream = os.fdopen(fd, "wb")
            except BaseException:
                with suppress(OSError):
                    os.close(fd)
                raise
            with stream:
                stream.write(contents)
                stream.flush()
                os.fsync(stream.fileno())
            with self._database(exclusive=True) as db:
                _publish_no_replace(stage, path)
                delivered = True
                self._activate(db, node_id, token, ttl_seconds)
        except BaseException:
            if delivered:
                with suppress(OSError, ValueError):
                    remove_registered_artifact(path, sha256(contents).hexdigest())
            raise
        finally:
            with suppress(OSError):
                stage.unlink(missing_ok=True)

    def revoke(self, node_id: str) -> bool:
        """Withdraw the current pairing, including an expired record."""
        _id(node_id)
        with self._database(write=True) as db:
            return db.execute("DELETE FROM node_pairing WHERE node_id = ?", (node_id,)).rowcount == 1

    @staticmethod
    def _credential(db: sqlite3.Connection, node_id: str, digest: bytes) -> tuple[float, float] | None:
        row = db.execute(
            "SELECT digest, issued_at, expires_at, expired FROM node_pairing WHERE node_id = ?", (node_id,),
        ).fetchone()
        if row is None or row[3] or not compare_digest(digest, row[0]):
            return None
        return row[1], row[2]

    @contextmanager
    def authorize(self, node_id: str, token: str) -> Iterator[bool]:
        """Keep the pairing decision locked until the authorized operation finishes."""
        try:
            _id(node_id)
        except ValueError:
            yield False
            return
        if not isinstance(token, str) or len(token) != _TOKEN_LENGTH or not token.isascii():
            yield False
            return
        digest = sha256(token.encode("ascii")).digest()
        # In rollback-journal mode, a revoke or rotation cannot commit until this
        # read transaction releases its snapshot, even from a separate process.
        while True:
            with self._database() as db:
                credential = self._credential(db, node_id, digest)
                if credential is None:
                    yield False
                    return
                issued, expires = credential
                observed, _, refresh = self._now(db)
                if observed < issued or (observed < expires and not refresh):
                    yield issued <= observed
                    return

            # Persist a clock correction or observed expiration, then re-read
            # under a fresh guard before giving the request access.
            with self._database(write=True) as db:
                credential = self._credential(db, node_id, digest)
                if credential is not None:
                    now, tick, refresh = self._now(db)
                    if refresh or observed > now:
                        now = max(observed, now)
                        self._save_clock(db, now, tick)
                    if now >= credential[1]:
                        db.execute("UPDATE node_pairing SET expired = 1 WHERE node_id = ?", (node_id,))

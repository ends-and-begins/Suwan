"""Explicit authority transfer for the P5 single-host pilot."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from threading import local

from suwan.adapters.artifacts import _publish_no_replace
from suwan.instance_lock import InstanceAlreadyRunningError, InstanceLock


MEMBERS = ("a", "b")
_DATABASE = "authority.sqlite3"
_APPLICATION_ID = 0x53575035
_SCHEMA_VERSION = 2
_MAX_EPOCH = 2**63 - 1
_TICKET_ID = re.compile(r"[0-9a-f]{64}")
_SCHEMA = """
CREATE TABLE authority_epoch (
    epoch INTEGER PRIMARY KEY CHECK (epoch >= 1),
    owner TEXT NOT NULL CHECK (owner IN ('a', 'b'))
)
"""
_EXPORT_SCHEMA = """
CREATE TABLE authority_export (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    epoch INTEGER NOT NULL REFERENCES authority_epoch(epoch),
    ticket_id TEXT NOT NULL
)
"""


class AuthorityError(RuntimeError):
    """The caller lacks a current write fence or both members are unavailable."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _member(member: str) -> None:
    if member not in MEMBERS:
        raise ValueError("unknown P5 control member")


class AuthorityStore:
    """Serialize admitted writes and explicit transfers on one local disk."""

    def __init__(self, control_dir: str | Path) -> None:
        self.root = Path(os.path.abspath(control_dir))
        self.path = self.root / _DATABASE
        self._admitted = local()
        with self._database(legacy=True) as db:
            needs_upgrade = db.execute("PRAGMA user_version").fetchone()[0] == 1
            self._current(db)
        if needs_upgrade:
            with self._database(write=True, legacy=True) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] == 1:
                    db.execute(_EXPORT_SCHEMA)
                    db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    @classmethod
    def initialize(cls, control_dir: str | Path, initial_owner: str, *, epoch: int = 1) -> "AuthorityStore":
        """Create a new authority ledger without replacing an existing one."""
        _member(initial_owner)
        if type(epoch) is not int or not 1 <= epoch <= _MAX_EPOCH:
            raise ValueError("invalid P5 authority epoch")
        root = Path(os.path.abspath(control_dir))
        if root.resolve() != root or root.is_junction():
            raise ValueError("P5 control directory must not be redirected")
        root.mkdir(parents=True, exist_ok=True)
        path = root / _DATABASE
        if path.exists() or path.is_symlink():
            raise FileExistsError(path)
        with TemporaryDirectory(prefix=".p5-authority-", dir=root) as temporary:
            pending = Path(temporary) / _DATABASE
            with closing(sqlite3.connect(pending)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SCHEMA)
                db.execute(_EXPORT_SCHEMA)
                db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
                db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                db.execute("INSERT INTO authority_epoch VALUES (?, ?)", (epoch, initial_owner))
            _publish_no_replace(pending, path)
        return cls(root)

    def _verify_paths(self) -> None:
        for suffix in ("", "-journal", "-wal", "-shm"):
            path = self.path.with_name(self.path.name + suffix)
            if path.resolve() != path or path.is_symlink():
                raise AuthorityError("authority_unavailable")
            if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
                raise AuthorityError("authority_unavailable")

    @contextmanager
    def _database(self, *, write: bool = False, legacy: bool = False) -> Iterator[sqlite3.Connection]:
        self._verify_paths()
        try:
            db = sqlite3.connect(f"{self.path.as_uri()}?mode=rw", uri=True, timeout=1.0)
        except sqlite3.Error as exc:
            raise AuthorityError("authority_unavailable") from exc
        with closing(db):
            try:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                app_id = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                supported = (1, _SCHEMA_VERSION) if legacy else (_SCHEMA_VERSION,)
                if app_id != _APPLICATION_ID or version not in supported:
                    raise AuthorityError("authority_unavailable")
            except sqlite3.Error as exc:
                raise AuthorityError("authority_unavailable") from exc
            # Errors from a guarded report or queue write retain their original
            # meaning. Only failures of the authority transaction are mapped here.
            yield db
            try:
                db.commit()
            except sqlite3.Error as exc:
                raise AuthorityError("authority_unavailable") from exc

    @staticmethod
    def _current(db: sqlite3.Connection) -> tuple[str, int]:
        try:
            row = db.execute("SELECT owner, epoch FROM authority_epoch ORDER BY epoch DESC LIMIT 1").fetchone()
        except sqlite3.Error as exc:
            raise AuthorityError("authority_unavailable") from exc
        if row is None:
            raise AuthorityError("authority_unavailable")
        return row

    def _witness_lock(self, member: str) -> InstanceLock:
        directory = self.root / f"control-{member}"
        path = directory / ".suwan.lock"
        if path.resolve() != path or path.is_symlink():
            raise AuthorityError("authority_unavailable")
        if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
            raise AuthorityError("authority_unavailable")
        return InstanceLock(directory)

    def _online(self) -> dict[str, bool]:
        online = {}
        for member in MEMBERS:
            try:
                with self._witness_lock(member):
                    online[member] = False
            except InstanceAlreadyRunningError:
                online[member] = True
            except OSError as exc:
                raise AuthorityError("authority_unavailable") from exc
        return online

    def _status(self, db: sqlite3.Connection) -> dict:
        owner, epoch = self._current(db)
        online = self._online()
        result = {"owner": owner, "epoch": epoch, "online": online, "writes_available": all(online.values())}
        if self._export(db) is not None:
            result.update(writes_available=False, retired=True)
        return result

    def status(self) -> dict:
        existing = getattr(self._admitted, "database", None)
        if existing is not None:
            return self._status(existing)
        # A presence probe briefly holds a vacant member's OS lock. Serialize
        # probes so no other reader can mistake that probe for a live member.
        with self._database(write=True) as db:
            return self._status(db)

    def initial_authority(self) -> tuple[str, int]:
        with self._database() as db:
            return db.execute("SELECT owner, epoch FROM authority_epoch ORDER BY epoch LIMIT 1").fetchone()

    def exported_to(self, owner: str, epoch: int, ticket_id: str) -> bool:
        with self._database() as db:
            return self._current(db) == (owner, epoch) and self._export(db) == (epoch, ticket_id)

    @contextmanager
    def witness(self, member: str) -> Iterator[None]:
        """Hold a control slot for this process and release it on orderly exit."""
        _member(member)
        lock = self._witness_lock(member)
        try:
            with self._database(write=True):
                lock.acquire()
            try:
                yield
            finally:
                # Orderly departure waits behind already admitted work.
                try:
                    with self._database(write=True):
                        lock.release()
                except AuthorityError:
                    # The OS lock itself is authoritative for presence.
                    lock.release()
        finally:
            lock.release()

    def _require(self, db: sqlite3.Connection, owner: str, epoch: int) -> None:
        if self._current(db) != (owner, epoch) or self._export(db) is not None:
            raise AuthorityError("authority_stale")
        if not all(self._online().values()):
            raise AuthorityError("authority_unavailable")

    @staticmethod
    def _export(db: sqlite3.Connection) -> tuple[int, str] | None:
        return db.execute("SELECT epoch, ticket_id FROM authority_export WHERE id = 1").fetchone()

    @contextmanager
    def export_guard(self, owner: str, epoch: int, ticket_id: str) -> Iterator[None]:
        """Capture a stable snapshot, then retire this authority before publication."""
        _member(owner)
        if type(epoch) is not int or not 1 <= epoch < _MAX_EPOCH or _TICKET_ID.fullmatch(ticket_id) is None:
            raise ValueError("invalid P5 handoff ticket or epoch")
        with self._database(write=True) as db:
            previous = self._export(db)
            if previous is None:
                self._require(db, owner, epoch)
            elif self._current(db) != (owner, epoch) or previous != (epoch, ticket_id):
                raise AuthorityError("authority_stale")
            yield
            if previous is None:
                if not all(self._online().values()):
                    raise AuthorityError("authority_unavailable")
                db.execute("INSERT INTO authority_export VALUES (1, ?, ?)", (epoch, ticket_id))

    @contextmanager
    def guard(self, owner: str, epoch: int) -> Iterator[None]:
        """Keep the authority transaction open until the protected write commits."""
        _member(owner)
        if type(epoch) is not int or not 1 <= epoch <= _MAX_EPOCH:
            raise ValueError("invalid P5 authority epoch")
        admission = (owner, epoch)
        existing = getattr(self._admitted, "session", None)
        if existing is not None:
            if existing != admission:
                raise AuthorityError("authority_stale")
            yield
            return
        with self._database(write=True) as db:
            self._require(db, owner, epoch)
            self._admitted.session = admission
            self._admitted.database = db
            try:
                yield
            finally:
                self._admitted.session = None
                self._admitted.database = None

    def transfer(self, owner: str, epoch: int, target: str) -> dict:
        _member(owner)
        _member(target)
        if owner == target or type(epoch) is not int or not 1 <= epoch < _MAX_EPOCH:
            raise ValueError("invalid P5 authority transfer")
        with self._database(write=True) as db:
            self._require(db, owner, epoch)
            db.execute("INSERT INTO authority_epoch VALUES (?, ?)", (epoch + 1, target))
            status = self._status(db)
            if not status["writes_available"]:
                raise AuthorityError("authority_unavailable")
            return status

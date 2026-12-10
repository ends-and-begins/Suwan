"""Run the local two-member P5 authority-transfer pilot."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from functools import partial
from hashlib import file_digest
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from scripts import lan_p4
from suwan.adapters.artifacts import _publish_no_replace, publish_artifact
from suwan.instance_lock import InstanceLock
from suwan.tasks.authority import AuthorityError, AuthorityStore
from suwan.tasks.handoff_bundle import (
    TARGET_STATE_NAME, TICKET_NAME, destination_ticket, prepare_target, read_bundle, read_ticket, write_bundle,
)
from suwan.tasks.handoff_workspace import bind_workspace, freeze_workspace
from suwan.tasks.node_pairing import DEFAULT_PAIRING_TTL_SECONDS
from suwan.tasks.node_protocol import NodeProtocolError

_AGENT = "suwan-p5-report"
_MEMBERS = ("a", "b")
_MARKER = b"Suwan P5 authority workspace\n"
_RECEIPT = ".suwan-p5-handoff"


def _checked_dir(path: Path) -> Path:
    if path.is_symlink() or path.is_junction() or path.resolve() != path:
        raise ValueError("P5 requires a local directory without redirects")
    return path


def _local_dir(raw: Path) -> Path:
    path = Path(os.path.abspath(raw))
    if path.drive.startswith("\\\\"):
        raise ValueError("P5 does not support network shares")
    return _checked_dir(path)


def _workspace(authority_dir: Path, *, initializing: bool = False) -> Path:
    workspace = _checked_dir(authority_dir / "workspace")
    if not initializing:
        marker = workspace / lan_p4._P5_WORKSPACE_MARKER
        if marker.is_symlink() or not marker.is_file():
            raise AuthorityError("authority_unavailable")
        with marker.open("rb") as stream:
            if stream.read(len(_MARKER) + 1) != _MARKER:
                raise AuthorityError("authority_unavailable")
    return workspace


def _write_marker(workspace: Path) -> None:
    publish_artifact(workspace / lan_p4._P5_WORKSPACE_MARKER, _MARKER)


@contextmanager
def _staging(parent: Path, prefix: str):
    directory = TemporaryDirectory(prefix=prefix, dir=parent)
    result = {}
    try:
        yield Path(directory.name), result
    finally:
        try:
            directory.cleanup()
        except OSError:
            result["cleanup_pending"] = True


def _prepare(args) -> int:
    with InstanceLock(_checked_dir(args.control_dir / "handoff-import")):
        workspace = _workspace(args.control_dir, initializing=True)
        setup_files = [args.control_dir / name for name in (TARGET_STATE_NAME, TICKET_NAME)]
        if any(path.exists() or path.is_symlink() for path in setup_files):
            raise ValueError("P5 control directory was prepared for a handoff")
        if workspace.exists() and set(workspace.iterdir()) - {workspace / lan_p4._P5_WORKSPACE_MARKER}:
            raise ValueError("P5 requires a new workspace")
        ledger = args.control_dir / "authority.sqlite3"
        if ledger.exists() or ledger.is_symlink():
            existing = AuthorityStore(args.control_dir)
            status = existing.status()
            if (status["owner"], status["epoch"]) != (args.owner, 1) or status.get("retired"):
                raise FileExistsError("this P5 control directory already has different authority")
        workspace.mkdir(exist_ok=True)
        _write_marker(workspace)
        if not ledger.exists():
            AuthorityStore.initialize(args.control_dir, args.owner)
    lan_p4._reply(_workspace_status(args.control_dir, AuthorityStore(args.control_dir)))
    return 0


def _workspace_status(control_dir: Path, store: AuthorityStore) -> dict:
    status = store.status()
    try:
        _workspace(control_dir)
    except (AuthorityError, OSError, ValueError):
        status.update(workspace_ready=False, writes_available=False)
    return status


def _status(args, store: AuthorityStore) -> int:
    lan_p4._reply(_workspace_status(args.control_dir, store))
    return 0


def _witness(args, store: AuthorityStore) -> int:
    with store.witness(args.member):
        lan_p4._reply({"state": "witnessing", "member": args.member})
        quit_requested = lan_p4._console({"status": lambda: _workspace_status(args.control_dir, store)},
                                         acknowledge_quit=False)
    if quit_requested:
        lan_p4._reply({"state": "stopped"})
    return 0


def _transfer(args, store: AuthorityStore) -> int:
    _workspace(args.control_dir)
    lan_p4._reply(store.transfer(args.member, args.epoch, args.target))
    return 0


def _prepare_handoff(args) -> int:
    with InstanceLock(_checked_dir(args.control_dir / "handoff-import")):
        if (args.control_dir / "authority.sqlite3").exists() or _workspace(args.control_dir, initializing=True).exists():
            raise ValueError("P5 handoff requires an unused target control directory")
        path = args.control_dir / TICKET_NAME
        ticket = prepare_target(args.control_dir / TARGET_STATE_NAME, path, args.owner)
    lan_p4._reply({"state": "handoff_prepared", "owner": ticket.owner, "ticket_file": str(path)})
    return 0


def _export_handoff(args, store: AuthorityStore) -> int:
    workspace = _workspace(args.control_dir)
    output = Path(os.path.abspath(args.output))
    _local_dir(output.parent)
    if output.is_symlink() or output.is_relative_to(args.control_dir):
        raise ValueError("P5 handoff output must be outside the control directory")
    ticket = read_ticket(args.ticket_file)
    if output.exists() and (not output.is_file() or not store.exported_to(args.member, args.epoch, ticket.identifier)):
        raise FileExistsError("handoff output already exists")
    with _staging(output.parent, ".p5-export-") as (stage, cleanup):
        files = stage / "workspace"
        archive = stage / "transfer.zip"
        with store.export_guard(args.member, args.epoch, ticket.identifier):
            freeze_workspace(workspace, files)
        # Do not create an importable archive until retirement is committed.
        # An abruptly stopped exporter may leave its staging directory behind.
        try:
            write_bundle(files, archive, ticket, args.member, args.epoch)
            try:
                _publish_no_replace(archive, output)
            except FileExistsError:
                if output.is_symlink() or not output.is_file() or output.stat().st_size != archive.stat().st_size:
                    raise FileExistsError("handoff output belongs to a different archive") from None
                with archive.open("rb") as staged, output.open("rb") as existing:
                    if file_digest(staged, "sha256").digest() != file_digest(existing, "sha256").digest():
                        raise FileExistsError("handoff output belongs to a different archive") from None
        except (OSError, ValueError) as exc:
            lan_p4._reply({"state": "handoff_publish_failed", "reason": type(exc).__name__,
                           "source_retired": True, "epoch": args.epoch}, sys.stderr)
            return 1
    lan_p4._reply({"state": "handoff_exported", "source_retired": True, "epoch": args.epoch,
                   "bundle": str(output), **cleanup})
    return 0


def _same_workspace(expected: Path, existing: Path) -> bool:
    paths = sorted(path.relative_to(expected) for path in expected.rglob("*"))
    actual = sorted(path.relative_to(existing) for path in existing.rglob("*"))
    if paths != actual:
        return False
    for name in paths:
        path = existing / name
        other = expected / name
        if path.resolve() != path or path.is_symlink() or path.is_junction():
            return False
        if other.is_dir():
            if not path.is_dir():
                return False
            continue
        if not path.is_file():
            return False
        stats = path.stat()
        if stats.st_nlink != 1 or stats.st_size != other.stat().st_size:
            return False
        with path.open("rb") as first, other.open("rb") as second:
            if file_digest(first, "sha256").digest() != file_digest(second, "sha256").digest():
                return False
    return True


def _import_handoff(args) -> int:
    with InstanceLock(_checked_dir(args.control_dir / "handoff-import")):
        ledger = args.control_dir / "authority.sqlite3"
        ticket = destination_ticket(args.control_dir / TARGET_STATE_NAME)
        workspace = _workspace(args.control_dir, initializing=True)
        already_active = ledger.exists() or ledger.is_symlink()
        with _staging(args.control_dir, ".p5-import-") as (temporary, cleanup):
            stage = temporary / "workspace"
            manifest = read_bundle(args.bundle, stage, ticket)
            task_id = bind_workspace(stage, workspace)
            epoch = manifest["source_epoch"] + 1
            _write_marker(stage)
            receipt = {"manifest": manifest, "task_id": task_id, "epoch": epoch}
            (stage / _RECEIPT).write_text(json.dumps(receipt, sort_keys=True) + "\n", encoding="utf-8")
            if already_active:
                _workspace(args.control_dir)
                recorded = workspace / _RECEIPT
                if (recorded.is_symlink() or not recorded.is_file() or recorded.stat().st_size > 16384
                        or json.loads(recorded.read_text(encoding="utf-8")) != receipt
                        or AuthorityStore(args.control_dir).initial_authority() != (ticket.owner, epoch)):
                    raise FileExistsError("this P5 handoff destination already has a different authority ledger")
            elif workspace.exists():
                if not _same_workspace(stage, workspace):
                    raise ValueError("the pending workspace does not match this handoff")
            else:
                stage.rename(workspace)
            # The restored workspace is in its final location before any process
            # can open the target authority. A failed activation can retry.
            if not already_active:
                AuthorityStore.initialize(args.control_dir, ticket.owner, epoch=epoch)
    state = "handoff_already_imported" if already_active else "handoff_imported"
    lan_p4._reply({"state": state, "owner": ticket.owner, "epoch": epoch, "task_id": task_id, **cleanup})
    return 0


def _coordinator(args, store: AuthorityStore) -> int:
    args.data_dir = _workspace(args.control_dir)
    instance = _checked_dir(args.control_dir / f"coordinator-{args.member}")
    return lan_p4._serve(
        args,
        write_guard=partial(store.guard, args.member, args.epoch),
        instance_dir=instance,
        authority_status=lambda: _workspace_status(args.control_dir, store),
    )


def _pairing(args, store: AuthorityStore) -> int:
    args.data_dir = _workspace(args.control_dir)
    with store.guard(args.member, args.epoch):
        return args.pairing_callback(args)


def _worker(args) -> int:
    args.data_dir = _local_dir(args.data_dir)
    if lan_p4._p5_managed(args.data_dir):
        raise ValueError("P5 worker data must be outside the control directory")
    return lan_p4._work(args, dynamic=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    def options(name, callback):
        command = commands.add_parser(name)
        command.add_argument("--control-dir", type=Path, required=True)
        command.set_defaults(callback=callback)
        return command

    def owner_options(name, callback):
        command = options(name, callback)
        command.add_argument("--member", choices=_MEMBERS, required=True)
        command.add_argument("--epoch", type=int, required=True)
        return command

    options("init", _prepare).add_argument("--owner", choices=_MEMBERS, required=True)
    options("status", _status)
    options("witness", _witness).add_argument("--member", choices=_MEMBERS, required=True)
    owner_options("transfer", _transfer).add_argument("--to", dest="target", choices=_MEMBERS, required=True)
    options("prepare-handoff", _prepare_handoff).add_argument("--owner", choices=_MEMBERS, required=True)
    export = owner_options("export-handoff", _export_handoff)
    export.add_argument("--ticket-file", type=Path, required=True)
    export.add_argument("--output", type=Path, required=True)
    options("import-handoff", _import_handoff).add_argument("--bundle", type=Path, required=True)

    server = owner_options("serve", _coordinator)
    server.add_argument("--bind", choices=("127.0.0.1",), default="127.0.0.1")
    server.add_argument("--port", type=int, default=lan_p4._PORT)
    server.add_argument("--agent-id", default=_AGENT)
    server.add_argument("--cert-file", type=Path, required=True)
    server.add_argument("--key-file", type=Path, required=True)

    pair = owner_options("pair", _pairing)
    pair.set_defaults(pairing_callback=lan_p4._pair)
    pair.add_argument("--node", required=True)
    pair.add_argument("--token-file", type=Path, required=True)
    pair.add_argument("--ttl-seconds", type=int, default=DEFAULT_PAIRING_TTL_SECONDS)

    revoke = owner_options("revoke", _pairing)
    revoke.set_defaults(pairing_callback=lan_p4._revoke)
    revoke.add_argument("--node", required=True)

    worker = commands.add_parser("worker")
    worker.add_argument("--data-dir", type=Path, required=True)
    worker.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    worker.add_argument("--port", type=int, default=lan_p4._PORT)
    worker.add_argument("--agent-id", default=_AGENT)
    worker.add_argument("--node", required=True)
    worker.add_argument("--task", required=True)
    worker.add_argument("--token-file", type=Path, required=True)
    worker.add_argument("--ca-file", type=Path, required=True)
    args = parser.parse_args()

    try:
        if args.command == "worker":
            return _worker(args)
        args.control_dir = _local_dir(args.control_dir)
        if args.command in {"init", "prepare-handoff", "import-handoff"}:
            return args.callback(args)
        return args.callback(args, AuthorityStore(args.control_dir))
    except (AuthorityError, NodeProtocolError) as exc:
        lan_p4._reply({"state": "startup_failed", "reason": exc.code}, sys.stderr)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        lan_p4._reply({"state": "startup_failed", "reason": type(exc).__name__}, sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

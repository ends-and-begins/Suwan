"""Run the P4 paired LAN pilot with the existing synthetic report workflow."""
from __future__ import annotations

import argparse
from functools import partial
import json
from math import isfinite
from pathlib import Path
import sqlite3
import ssl
import sys
from threading import Event, Thread
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from scripts.acceptance_p3 import _P3ReportRun, _ReplicaNode, _validate_replicated_result
from suwan.instance_lock import InstanceLock
from suwan.tasks.node_pairing import DEFAULT_PAIRING_TTL_SECONDS, NodePairingStore, validate_pairing_request
from suwan.tasks.node_protocol import NodeClient, NodeProtocolError, create_node_server
from suwan.tasks.node_store import NodeTaskStore
from suwan.tasks.node_worker import ReportNodeWorker
from suwan.tasks.replica_store import ReplicaStore

_DEFAULT_AGENT = "suwan-p4-report"
_PORT = 8744
_LEASE_SECONDS = 8
_PAIRING_DB = "node_pairing.sqlite3"
_WAITING = {"coordinator_unreachable", "connection_unavailable", "transport_timeout", "transport_interrupted"}


def _reply(value: dict, stream=None) -> None:
    print(json.dumps(value, ensure_ascii=False, allow_nan=False), file=stream, flush=True)


def _console(commands) -> None:
    for line in sys.stdin:
        action = line.strip()
        if not action:
            continue
        if action == "quit":
            _reply({"state": "stopped"})
            return
        command = commands.get(action)
        if command is None:
            _reply({"state": "command_unknown", "commands": sorted([*commands, "quit"])})
            continue
        try:
            result = command()
        except ConnectionRefusedError:
            result = {"state": "waiting_for_coordinator", "reason": "coordinator_unreachable"}
        except NodeProtocolError as exc:
            result = {"state": "waiting_for_coordinator" if exc.code in _WAITING else "protocol_error",
                      "reason": exc.code}
            if exc.sequence is not None:
                result["sequence"] = exc.sequence
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            busy = code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            result = {"state": "storage_busy" if busy else "storage_unavailable"}
        except (KeyError, TypeError, ValueError, OSError) as exc:
            result = {"state": "command_failed", "reason": type(exc).__name__}
        try:
            _reply({"command": action, "data": result})
        except (TypeError, ValueError, OverflowError, RecursionError):
            _reply({"command": action, "data": {"state": "command_failed", "reason": "invalid_command_response"}})


def _pair(args) -> int:
    validate_pairing_request(args.node, args.ttl_seconds)
    pairing = NodePairingStore(args.data_dir / _PAIRING_DB)
    pairing.issue_file(args.node, args.token_file, args.ttl_seconds)
    _reply({"state": "paired", "node_id": args.node, "ttl_seconds": args.ttl_seconds})
    return 0


def _revoke(args) -> int:
    pairing = NodePairingStore(args.data_dir / _PAIRING_DB)
    changed = pairing.revoke(args.node)
    _reply({"state": "revoked" if changed else "no_active_pairing", "node_id": args.node})
    return 0


def _server_context(args) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(args.cert_file, args.key_file)
    return context


def _queue_events(queue: NodeTaskStore) -> dict:
    events = queue.events()
    for row in events:
        times = (row["at"],) if row["expires_at"] is None else (row["at"], row["expires_at"])
        if any(type(value) not in (int, float) or not isfinite(value) for value in times):
            return {"state": "storage_integrity_error", "reason": "invalid_event_timestamp", "sequence": row["seq"]}
    return {"events": events}


def _handshake_wait_reason(client: NodeClient) -> str | None:
    try:
        client.handshake()
    except ConnectionRefusedError:
        return "coordinator_unreachable"
    except NodeProtocolError as exc:
        if exc.code in _WAITING:
            return exc.code
        raise
    return None


def _serve(args) -> int:
    context = _server_context(args)
    with InstanceLock(args.data_dir):
        pairing = NodePairingStore(args.data_dir / _PAIRING_DB)
        replica = ReplicaStore(args.data_dir / "replica.sqlite3")
        queue = NodeTaskStore(args.data_dir / "node_tasks.sqlite3",
                              result_validator=partial(_validate_replicated_result, replica))
        stop = Event()
        reports = _P3ReportRun(args.data_dir, queue, stop, replica)

        def status():
            report = reports._saved_task()
            return {"state": "idle"} if report is None else {"task_id": report["id"], **reports.status(report["id"])}

        def cancel():
            report = reports._saved_task()
            result = {"cancelled": report is not None and reports.cancel(report["id"])}
            if reports.cancellation_pending:
                result["delegation_cleanup"] = "pending"
            return result

        with create_node_server(
            queue, agent_id=args.agent_id, node_tokens={}, port=args.port, lease_seconds=_LEASE_SECONDS,
            replica=replica, replica_claim_guard=reports.claim_guard, host=args.bind,
            tls_context=context, authorize=pairing.authorize,
        ) as server:
            queue.begin_coordinator_session()
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            thread.start()
            try:
                reports.recover()
                _reply({"state": "listening", "agent_id": args.agent_id,
                        "bind": args.bind, "port": server.server_address[1]})
                _console({"start": lambda: {"task_id": reports.start()}, "status": status,
                          "cancel": cancel, "events": lambda: _queue_events(queue)})
            finally:
                stop.set()
                server.shutdown()
                thread.join()
                reports.close()
    return 0


def _work(args) -> int:
    context = ssl.create_default_context(cafile=args.ca_file)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with args.token_file.open("rb") as stream:
        raw_token = stream.read(257)
    if len(raw_token) > 256:
        raise ValueError("invalid pairing file")
    token = raw_token.decode("ascii").strip()
    client = NodeClient(args.port, agent_id=args.agent_id, node_id=args.node, instance_id=uuid4().hex,
                        token=token, host=args.host, tls_context=context)
    with InstanceLock(args.data_dir):
        waiting_reason = _handshake_wait_reason(client)
        replica = _ReplicaNode(args.data_dir, client)
        worker = ReportNodeWorker(client, replica.process)
        stop = Event()

        def retry_handshake():
            nonlocal waiting_reason
            delay = 0.25
            while not stop.wait(delay):
                try:
                    waiting_reason = _handshake_wait_reason(client)
                except NodeProtocolError as exc:
                    waiting_reason = exc.code
                    return
                if waiting_reason is None:
                    return
                delay = min(2.0, delay * 2)

        def require_pairing():
            reason = waiting_reason
            if reason is not None:
                raise NodeProtocolError(reason)

        def sync():
            require_pairing()
            return replica.handle("sync", {}, worker)

        def latest(kind):
            sync()
            return replica.local.latest(args.task, kind)

        def claim():
            checkpoint = latest("checkpoint")
            if checkpoint is None:
                return {"state": "waiting_for_checkpoint"}
            seq = checkpoint["seq"]
            replica.handle("fetch", {"seq": seq}, worker)
            return replica.handle("claim", {"checkpoint_seq": seq}, worker)

        def complete():
            require_pairing()
            result = replica.handle("complete", {}, worker)
            if result is not None:
                return result
            return {"result": worker.complete(), "status": worker.status, "reason": worker.error_code}

        def restore():
            # A registered report artifact is immutable. A complete local replica
            # can serve it even if the coordinator cannot currently be reached.
            artifact = replica.local.latest(args.task, "artifact")
            if artifact is None or replica.local.missing(artifact):
                artifact = latest("artifact")
                if artifact is None:
                    return {"state": "waiting_for_artifact"}
                replica.handle("fetch", {"seq": artifact["seq"]}, worker)
            seq = artifact["seq"]
            result = replica.restore(seq)
            if result["path"] is not None:
                result["sha256"] = artifact["payload"]["sha256"]
            return result

        def status():
            cursor = sync()["cursor"]
            return {"status": worker.status, "reason": worker.error_code, "cursor": cursor, "task_id": args.task}

        initial = {"state": "paired", "node_id": args.node, "task_id": args.task}
        if waiting_reason is not None:
            initial.update(state="waiting_for_coordinator", reason=waiting_reason)
        _reply(initial)
        retry = None
        if waiting_reason is not None:
            retry = Thread(target=retry_handshake, name="suwan-p4-handshake", daemon=True)
            retry.start()
        try:
            _console({"sync": sync, "claim": claim, "complete": complete, "restore": restore, "status": status})
        finally:
            stop.set()
            if retry is not None:
                retry.join()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    roles = parser.add_subparsers(required=True)

    def command(name, callback):
        options = roles.add_parser(name)
        options.add_argument("--data-dir", type=Path, required=True)
        options.set_defaults(callback=callback)
        return options

    pair = command("pair", _pair)
    pair.add_argument("--node", required=True)
    pair.add_argument("--token-file", type=Path, required=True)
    pair.add_argument("--ttl-seconds", type=int, default=DEFAULT_PAIRING_TTL_SECONDS)
    command("revoke", _revoke).add_argument("--node", required=True)
    server = command("serve", _serve)
    server.add_argument("--bind", required=True)
    server.add_argument("--port", type=int, default=_PORT)
    server.add_argument("--agent-id", default=_DEFAULT_AGENT)
    server.add_argument("--cert-file", type=Path, required=True)
    server.add_argument("--key-file", type=Path, required=True)
    worker = command("worker", _work)
    worker.add_argument("--host", required=True)
    worker.add_argument("--port", type=int, default=_PORT)
    worker.add_argument("--agent-id", default=_DEFAULT_AGENT)
    worker.add_argument("--node", required=True)
    worker.add_argument("--task", required=True)
    worker.add_argument("--token-file", type=Path, required=True)
    worker.add_argument("--ca-file", type=Path, required=True)
    args = parser.parse_args()
    if args.data_dir.is_symlink() or args.data_dir.is_junction():
        parser.error("data directory must not redirect to another directory")
    args.data_dir = args.data_dir.resolve()
    try:
        return args.callback(args)
    except NodeProtocolError as exc:
        _reply({"state": "startup_failed", "reason": exc.code}, sys.stderr)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        _reply({"state": "startup_failed", "reason": type(exc).__name__}, sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Paired worker for desktop reports. This process holds no model credentials."""
from __future__ import annotations

import argparse
from functools import partial
import json
from pathlib import Path
import re
import ssl
import time
from uuid import uuid4

from suwan.instance_lock import InstanceLock
from suwan.services.report_delegation import REPORT_AGENT
from suwan.services.report_replication import restore_report_artifact, work_receipt
from suwan.tasks.node_pairing import NodePairingStore
from suwan.tasks.node_protocol import NodeClient, NodeProtocolError
from suwan.tasks.node_worker import ReportNodeWorker
from suwan.tasks.replica_store import ReplicaStore
from suwan.tasks.replica_sync import fetch_objects, sync_events


class ReportReplicaWorker:
    def __init__(self, folder: Path, client: NodeClient, task_id: str):
        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise ValueError("invalid report task ID")
        self.client, self.task_id = client, task_id
        self.replica = ReplicaStore(folder / "replica.sqlite3")
        self.worker = ReportNodeWorker(client, partial(work_receipt, self.replica))
        self.output = folder / "reports"

    def claim(self) -> bool:
        event = self.replica.latest(self.task_id, "checkpoint")
        if event is None:
            return False
        fetch_objects(self.client, self.replica, event)
        return self.worker.claim(checkpoint_seq=event["seq"]) is not None

    def tick(self) -> Path | None:
        if self.worker.lease is not None:
            self.worker.complete()
            if self.worker.error_code == "not_paired":
                raise NodeProtocolError("not_paired")
            return None
        artifact = self.replica.latest(self.task_id, "artifact")
        if artifact is not None and not self.replica.missing(artifact):
            return restore_report_artifact(self.replica, artifact, self.output)
        sync_events(self.client, self.replica)
        artifact = self.replica.latest(self.task_id, "artifact")
        if artifact is not None:
            fetch_objects(self.client, self.replica, artifact)
            return restore_report_artifact(self.replica, artifact, self.output)
        if self.claim():
            self.worker.complete()
        if self.worker.error_code == "not_paired":
            raise NodeProtocolError("not_paired")
        return None


def _run(args) -> int:
    tls = ssl.create_default_context(cafile=args.ca_file)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    with args.token_file.open("rb") as stream:
        raw = stream.read(257)
    if len(raw) > 256 or not re.fullmatch(r"[0-9a-f]{32}", args.task):
        raise ValueError("invalid report worker configuration")
    client = NodeClient(args.port, agent_id=REPORT_AGENT, node_id=args.node, instance_id=uuid4().hex,
                        token=raw.decode("ascii").strip(), host=args.host, tls_context=tls)
    home = args.data_dir.resolve() / args.task
    if home.resolve() != home:
        raise ValueError("redirected report worker task directory")
    home.mkdir(parents=True, exist_ok=True)
    with InstanceLock(home):
        worker = ReportReplicaWorker(home, client, args.task)
        previous = None
        while True:
            try:
                path = worker.tick()
                if path is not None:
                    print(json.dumps({"state": "restored", "task_id": args.task, "path": str(path)}, ensure_ascii=False))
                    return 0
                state = worker.worker.status
            except (NodeProtocolError, OSError) as exc:
                state = getattr(exc, "code", "offline")
                if state in {"not_paired", "protocol_mismatch", "replica_history_mismatch", "replica_history_damaged"}:
                    print(json.dumps({"state": state, "task_id": args.task}), flush=True)
                    return 1
            if previous != state:
                print(json.dumps({"state": state, "task_id": args.task}), flush=True)
                previous = state
            time.sleep(.5)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("pair", "revoke", "work"):
        command = commands.add_parser(name)
        command.add_argument("--data-dir", type=Path, required=True)
        command.add_argument("--node", required=True)
        if name in {"pair", "work"}:
            command.add_argument("--token-file", type=Path, required=True)
        if name == "work":
            command.add_argument("--host", required=True)
            command.add_argument("--port", type=int, required=True)
            command.add_argument("--task", required=True)
            command.add_argument("--ca-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "work":
            return _run(args)
        if not args.data_dir.is_dir():
            raise ValueError("pairing directory must already exist")
        store = NodePairingStore(args.data_dir / "node_pairing.sqlite3")
        if args.command == "pair":
            store.issue_file(args.node, args.token_file)
        else:
            store.revoke(args.node)
        return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        print(json.dumps({"state": "configuration_error", "type": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

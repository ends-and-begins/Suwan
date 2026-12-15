"""One desktop report's approved replica and work queue."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import ipaddress
from pathlib import Path
import re
import sqlite3
import ssl
from threading import Event, Lock, Thread
from time import monotonic

from suwan.services.report_replication import publish_checkpoint, publish_report_artifact, work_payload, work_receipt
from suwan.services.report_task import ReportStepBlocked, ReportTaskService, _strict_report_json
from suwan.tasks.node_pairing import NodePairingStore
from suwan.tasks.node_protocol import create_node_server
from suwan.tasks.node_store import NodeTaskStore
from suwan.tasks.replica_store import ReplicaStore


REPORT_AGENT = "suwan-report-product"
_NODE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_MAX_NODES = 12


@dataclass(frozen=True, slots=True)
class ReportNodeConfig:
    bind: str
    port: int
    pairing_dir: Path
    node_ids: tuple[str, ...]
    tls: ssl.SSLContext = field(compare=False, repr=False)

    @classmethod
    def load(cls, data_dir: Path) -> ReportNodeConfig | None:
        path = data_dir / "report-nodes.json"
        if path.is_symlink() or path.is_junction():
            raise ValueError("redirected report node configuration")
        if not path.exists():
            return None
        with path.open("rb") as stream:
            raw = stream.read(16_385)
        if len(raw) > 16_384:
            raise ValueError("report node configuration is too large")
        config = _strict_report_json(raw.decode("utf-8-sig"))
        if not isinstance(config, dict) or set(config) != {"bind", "port", "pairing_dir", "cert", "key", "nodes"}:
            raise ValueError("invalid report node configuration")
        if not isinstance(config["bind"], str):
            raise ValueError("report node bind address must be a string")
        bind = ipaddress.ip_address(config["bind"])
        port, nodes = config["port"], config["nodes"]
        if (bind.is_unspecified or bind.is_multicast or type(port) is not int or not 1 <= port <= 65535
                or not isinstance(nodes, list) or not 1 <= len(nodes) <= _MAX_NODES
                or any(not isinstance(node, str) or not _NODE_NAME.fullmatch(node) for node in nodes)
                or len(set(nodes)) != len(nodes)):
            raise ValueError("invalid report node address or allowlist")
        paths = [Path(config[name]).expanduser() for name in ("pairing_dir", "cert", "key")]
        if any(not path.is_absolute() or path.resolve(strict=True) != path for path in paths):
            raise ValueError("report node paths must be canonical absolute paths")
        pairing_dir, cert, key = paths
        if not pairing_dir.is_dir() or not cert.is_file() or not key.is_file():
            raise ValueError("report node configuration files are unavailable")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(cert, key, password=lambda: "")
        return cls(str(bind), port, pairing_dir, tuple(nodes), tls)


class ReportDelegation:
    """Only this task and the explicitly approved nodes are visible on the listener."""

    def __init__(self, data_dir: Path, service: ReportTaskService, task_id: str, config: ReportNodeConfig,
                 nodes: tuple[str, ...], abort: Event, *, wait_seconds: float = 90.0, lease_seconds: float = 10.0):
        if not nodes or len(set(nodes)) != len(nodes) or not set(nodes).issubset(config.node_ids):
            raise ValueError("report nodes are outside the approved configuration")
        self.task_id, self.service, self.nodes = task_id, service, frozenset(nodes)
        self._abort = abort
        self._closed = Event()
        self._close_lock = Lock()
        self._listener_closed = False
        self._wait_seconds = wait_seconds
        self.status = "connected"
        folder = data_dir.resolve() / "report-node-tasks" / task_id
        if not re.fullmatch(r"[0-9a-f]{32}", task_id) or folder.resolve() != folder:
            raise ValueError("invalid report node task directory")
        folder.mkdir(parents=True, exist_ok=True)
        self.replica = ReplicaStore(folder / "replica.sqlite3")
        self.queue = NodeTaskStore(folder / "node_tasks.sqlite3", result_validator=self._validate_result)
        self.queue.begin_coordinator_session()
        self._pairing = NodePairingStore(config.pairing_dir / "node_pairing.sqlite3")
        self._server = create_node_server(
            self.queue, agent_id=REPORT_AGENT, node_tokens={}, host=config.bind, port=config.port,
            lease_seconds=lease_seconds, tls_context=config.tls, replica=self.replica,
            authorize=self._authorize, replica_claim_guard=self._claim_guard,
        )
        self._thread = Thread(target=self._server.serve_forever, kwargs={"poll_interval": .1}, name="suwan-report-nodes")
        try:
            self._thread.start()
        except BaseException:
            self._server.server_close()
            raise

    @contextmanager
    def _authorize(self, node_id: str, token: str):
        if self._closed.is_set() or self._abort.is_set() or node_id not in self.nodes:
            yield False
            return
        with self._pairing.authorize(node_id, token) as paired:
            yield paired and not self._closed.is_set() and not self._abort.is_set()

    @contextmanager
    def _claim_guard(self, checkpoint: dict):
        step = checkpoint["payload"]["step"]
        if step["task_id"] != self.task_id or self._abort.is_set() or self._closed.is_set():
            yield False
            return
        with self.service.store.delegation_guard(self.task_id, step["id"], step["attempt"]) as active:
            yield active and not self._abort.is_set() and not self._closed.is_set()

    def _validate_result(self, payload: dict, result: dict) -> None:
        if result != work_receipt(self.replica, payload):
            raise ValueError("worker receipt does not match the replica input")

    def prepare(self, task: dict, step: dict) -> None:
        """Wait for a fenced input receipt before the coordinator can call its model."""
        key = f"report:{self.task_id}:{step['id']}:{step['attempt']}"

        def enqueue(event: dict) -> None:
            if not self._abort.is_set() and not self._closed.is_set():
                self.queue.enqueue(key, event["payload"]["step"]["version"], work_payload(event))

        try:
            if self._abort.is_set() or self._closed.is_set():
                raise ReportStepBlocked("paused_by_user")
            publish_checkpoint(self.replica, self.service.store, task, step, after_publish=enqueue)
            until = monotonic() + self._wait_seconds
            self.status = "waiting_for_node"
            while not self._abort.is_set() and not self._closed.is_set():
                work = self.queue.get(key)
                if work is not None and work["state"] == "succeeded":
                    if work["node_id"] not in self.nodes or work["result"] != work_receipt(self.replica, work["payload"]):
                        raise ReportStepBlocked("report_node_integrity")
                    self.service._verified_sources(task["sources"])
                    return
                if work is not None and work["state"] in {"failed", "cancelled"}:
                    raise ReportStepBlocked("report_node_failed")
                if monotonic() >= until:
                    raise ReportStepBlocked("waiting_for_node")
                self._abort.wait(.1)
            raise ReportStepBlocked("paused_by_user")
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise ReportStepBlocked("report_node_integrity") from exc
        finally:
            self.status = "connected"

    def publish(self, task: dict) -> None:
        publish_report_artifact(self.replica, task, self.service.output_dir)
        self.status = "artifact_available"

    def fence(self) -> None:
        """Reject new requests even if the listener cannot be closed yet."""
        self._closed.set()

    def close(self) -> None:
        self.fence()
        with self._close_lock:
            if self._listener_closed:
                return
            if self._thread.is_alive():
                self._server.shutdown()
                self._thread.join()
            self._server.server_close()
            self._listener_closed = True

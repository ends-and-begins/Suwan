"""Product report-node scope and durable input receipts."""
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock

from suwan.services.report_delegation import ReportDelegation, ReportNodeConfig
from suwan.services.report_replication import publish_checkpoint, work_payload, work_receipt
from suwan.services.report_task import ReportTaskService
from suwan.tasks.node_protocol import NodeProtocolError
from suwan.tasks.replica_store import ReplicaStore
from suwan.tasks.report_node import ReportReplicaWorker
from suwan.tasks.report_store import ReportTaskStore


class ReportDelegationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="suwan-report-nodes-")
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def test_node_configuration_is_opt_in_and_rejects_duplicate_fields(self):
        self.assertIsNone(ReportNodeConfig.load(self.folder))
        path = self.folder / "report-nodes.json"
        path.write_text('{"bind":"127.0.0.1","bind":"0.0.0.0"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            ReportNodeConfig.load(self.folder)

    def test_receipt_depends_on_committed_step_and_verified_input(self):
        store = ReportTaskStore(self.folder / "reports.sqlite3")
        file = self.folder / "source.md"
        file.write_text("合成资料原文。", encoding="utf-8")
        task_id = ReportTaskService(store, self.folder / "output").submit([file], "测试", request_key="scope")
        step = store.claim(task_id)
        replica = ReplicaStore(self.folder / "replica.sqlite3")
        event = publish_checkpoint(replica, store, store.get(task_id), step)
        request = work_payload(event)
        self.assertRegex(work_receipt(replica, request)["input_sha256"], r"^[0-9a-f]{64}$")
        with self.assertRaises(ValueError):
            work_receipt(replica, {**request, "step": {**request["step"], "attempt": 999}})

    def test_worker_stops_when_its_held_lease_is_revoked(self):
        replica = ReportReplicaWorker(self.folder, object(), "0" * 32)
        replica.worker = SimpleNamespace(lease={"task_id": "active"}, complete=lambda: False, error_code="not_paired")
        with self.assertRaisesRegex(NodeProtocolError, "not_paired"):
            replica.tick()

    def test_failed_socket_close_leaves_admission_fenced_and_can_be_retried(self):
        delegation = ReportDelegation.__new__(ReportDelegation)
        delegation._closed = Event()
        delegation._close_lock = Lock()
        delegation._listener_closed = False
        delegation._thread = Mock()
        delegation._thread.is_alive.side_effect = [True, False]
        delegation._server = Mock()
        delegation._server.server_close.side_effect = [OSError("test socket close failure"), None]

        with self.assertRaises(OSError):
            delegation.close()
        self.assertTrue(delegation._closed.is_set())
        delegation.close()
        delegation.close()
        delegation._server.shutdown.assert_called_once_with()
        delegation._thread.join.assert_called_once_with()
        self.assertEqual(delegation._server.server_close.call_count, 2)

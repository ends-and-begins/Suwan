"""Native checkpoints through a moved P5 fixture workspace."""

from contextlib import closing, redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts import lan_p5
from scripts.acceptance_p2 import _processor
from scripts.acceptance_p3 import _P3ReportRun, _validate_replicated_result, _work_input
from suwan.tasks.authority import AuthorityError, AuthorityStore
from suwan.tasks.handoff_bundle import TARGET_STATE_NAME, TICKET_NAME, create_ticket, prepare_target, write_bundle
from suwan.tasks.handoff_workspace import bind_workspace, freeze_workspace
from suwan.tasks.node_store import NodeTaskStore
from suwan.tasks.replica_store import ReplicaStore


class P5HandoffWorkspaceTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="suwan-p5-move-tests-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()

    def open_report(self, folder):
        replica = ReplicaStore(folder / "replica.sqlite3")
        queue = NodeTaskStore(folder / "node_tasks.sqlite3", result_validator=partial(_validate_replicated_result, replica))
        report = _P3ReportRun(folder, queue, Event(), replica)
        self.addCleanup(self.close_report, report)
        return report

    @staticmethod
    def close_report(report):
        report.stop.set()
        report.close()

    def wait(self, operation):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            if result := operation():
                return result
            sleep(0.02)
        self.fail("the synthetic report did not reach its expected checkpoint")

    def claim(self, report):
        return self.wait(lambda: report.store.claim("worker", "fixture-session", 10))

    def complete(self, report, lease):
        output = _processor(_work_input(report.replica, lease["payload"]))
        self.assertTrue(report.store.submit(
            lease["task_id"], lease["version"], lease["node_id"], lease["instance_id"], lease["generation"], output,
        ))

    def test_move_running_report_preserves_pending_step_and_allows_refencing(self):
        original = self.open_report(self.home / "旧主机")
        task_id = original.start()
        self.complete(original, self.claim(original))
        leased = self.claim(original)
        self.close_report(original)

        staging = self.home / "portable"
        final = self.home / "新主机"
        freeze_workspace(original.folder, staging)
        self.assertFalse((staging / "node_pairing.sqlite3").exists())
        self.assertEqual(task_id, bind_workspace(staging, final))
        staging.rename(final)
        received = self.open_report(final)
        received.store.begin_coordinator_session()
        received.recover()
        fresh = self.claim(received)
        self.assertEqual(fresh["task_id"], leased["task_id"])
        self.assertGreater(fresh["generation"], leased["generation"])
        self.complete(received, fresh)
        for _ in range(2):
            self.complete(received, self.claim(received))
        report = self.wait(lambda: (saved if (saved := received.reports.get(task_id))["state"] == "succeeded" else None))
        self.assertEqual(Path(report["artifact"]["path"]).parent, final / "reports")
        self.assertTrue(Path(report["artifact"]["path"]).is_file())
        submitted = [event for event in received.store.events() if event["event"] == "submitted"]
        self.assertEqual(len({event["task_id"] for event in submitted}), len(submitted))
        self.assertEqual(len(submitted), 4)

    def test_completed_move_rebinds_both_immutable_artifact_receipts(self):
        original = self.open_report(self.home / "before")
        task_id = original.start()
        for _ in range(4):
            self.complete(original, self.claim(original))
        self.wait(lambda: original.status(task_id).get("replica_status") == "announced")
        old_path = original.reports.get(task_id)["artifact"]["path"]
        self.close_report(original)
        staging = self.home / "portable"
        final = self.home / "after"
        final.mkdir()
        sentinel = final / "unmodified"
        sentinel.write_text("destination already exists", encoding="utf-8")
        freeze_workspace(original.folder, staging)
        self.assertNotIn(str(original.folder).encode("utf-8"), (staging / "report_tasks.sqlite3").read_bytes())
        self.assertEqual(task_id, bind_workspace(staging, final))
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "destination already exists")
        rebound = self.open_report(staging)
        artifact = rebound.reports.get(task_id)["artifact"]
        publish = rebound.reports.steps(task_id)[-1]["result"]
        self.assertEqual(artifact, publish)
        self.assertEqual(Path(artifact["path"]), final / "reports" / Path(old_path).name)
        self.assertFalse(Path(artifact["path"]).exists())
        self.assertEqual((staging / "reports" / Path(old_path).name).read_bytes(), Path(old_path).read_bytes())

    def test_unexpected_sidecar_and_changed_fixture_source_are_rejected(self):
        original = self.open_report(self.home / "before")
        original.start()
        self.close_report(original)
        staging = self.home / "portable"
        final = self.home / "after"
        freeze_workspace(original.folder, staging)
        sidecar = staging / "report_tasks.sqlite3-wal"
        sidecar.touch()
        with self.assertRaisesRegex(ValueError, "unexpected"):
            bind_workspace(staging, final)
        sidecar.unlink()
        next((staging / "sources").iterdir()).write_bytes(b"changed fixture")
        with self.assertRaisesRegex(ValueError, "digest"):
            bind_workspace(staging, final)
        self.assertFalse(final.exists())

    def test_archive_is_signed_only_after_retirement_and_can_retry_publication(self):
        control = self.home / "source"
        store = AuthorityStore.initialize(control, "a")
        workspace = control / "workspace"
        original = self.open_report(workspace)
        original.start()
        self.close_report(original)
        lan_p5._write_marker(workspace)
        ticket_path = self.home / TICKET_NAME
        create_ticket(ticket_path, "b")
        bundle = self.home / "handoff.zip"
        command = SimpleNamespace(control_dir=control, output=bundle, member="a", epoch=1, ticket_file=ticket_path)

        def unavailable_package_destination(*args):
            self.assertTrue(AuthorityStore(control).status()["retired"])
            raise OSError("synthetic failure before archive write")

        with store.witness("a"), store.witness("b"):
            with patch.object(lan_p5, "write_bundle", side_effect=unavailable_package_destination):
                stderr = StringIO()
                with redirect_stderr(stderr):
                    self.assertEqual(lan_p5._export_handoff(command, store), 1)
                self.assertIn('"source_retired": true', stderr.getvalue())
            self.assertFalse(bundle.exists())
            with self.assertRaises(AuthorityError):
                with store.guard("a", 1):
                    self.fail("sealed source still admitted writes")
        with redirect_stdout(StringIO()):
            self.assertEqual(lan_p5._export_handoff(command, AuthorityStore(control)), 0)
        self.assertTrue(bundle.is_file())
        exported = bundle.read_bytes()
        with redirect_stdout(StringIO()):
            self.assertEqual(lan_p5._export_handoff(command, AuthorityStore(control)), 0)
        self.assertEqual(bundle.read_bytes(), exported)

    def test_same_verified_workspace_recovers_from_activation_failure(self):
        original = self.open_report(self.home / "source")
        task_id = original.start()
        self.close_report(original)
        staged = self.home / "portable"
        freeze_workspace(original.folder, staged)
        target = self.home / "target"
        target.mkdir()
        ticket = prepare_target(target / TARGET_STATE_NAME, target / TICKET_NAME, "b")
        bundle = self.home / "handoff.zip"
        write_bundle(staged, bundle, ticket, "a", 1)
        copy = self.home / "copy"
        copy.mkdir()
        (copy / TICKET_NAME).write_bytes((target / TICKET_NAME).read_bytes())
        with self.assertRaises(FileNotFoundError):
            lan_p5._import_handoff(SimpleNamespace(control_dir=copy, bundle=bundle))
        self.assertFalse((copy / "authority.sqlite3").exists())
        command = SimpleNamespace(control_dir=target, bundle=bundle)
        with patch.object(AuthorityStore, "initialize", side_effect=OSError("synthetic activation failure")):
            with self.assertRaises(OSError):
                lan_p5._import_handoff(command)
        self.assertTrue((target / "workspace" / lan_p5._RECEIPT).is_file())
        self.assertFalse((target / "authority.sqlite3").exists())
        extra = target / "workspace" / "extra"
        extra.mkdir()
        with self.assertRaisesRegex(ValueError, "pending workspace"):
            lan_p5._import_handoff(command)
        self.assertFalse((target / "authority.sqlite3").exists())
        extra.rmdir()
        with redirect_stdout(StringIO()) as result:
            self.assertEqual(lan_p5._import_handoff(command), 0)
        self.assertIn(task_id, result.getvalue())
        self.assertEqual(AuthorityStore(target).status()["epoch"], 2)
        with redirect_stdout(StringIO()) as retry:
            self.assertEqual(lan_p5._import_handoff(command), 0)
        self.assertEqual(json.loads(retry.getvalue())["state"], "handoff_already_imported")

    def test_snapshot_rejects_a_running_report_without_a_running_step(self):
        original = self.open_report(self.home / "before")
        task_id = original.start()
        self.claim(original)
        self.close_report(original)
        with closing(sqlite3.connect(original.reports.path)) as database, database:
            database.execute("UPDATE report_step SET state = 'pending' WHERE task_id = ? AND state = 'running'",
                             (task_id,))
            self.assertEqual(database.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with self.assertRaisesRegex(ValueError, "report and step states disagree"):
            freeze_workspace(original.folder, self.home / "portable")

    def test_snapshot_recovers_report_when_either_verified_copy_is_missing(self):
        original = self.open_report(self.home / "before")
        task_id = original.start()
        for _ in range(4):
            self.complete(original, self.claim(original))
        self.wait(lambda: original.status(task_id).get("replica_status") == "announced")
        self.close_report(original)
        artifact = original.reports.get(task_id)["artifact"]
        path = Path(artifact["path"])
        contents = path.read_bytes()
        path.unlink()
        local_missing = self.home / "local-missing"
        freeze_workspace(original.folder, local_missing)
        self.assertEqual((local_missing / "reports" / path.name).read_bytes(), contents)
        path.write_bytes(contents)
        with closing(sqlite3.connect(original.replica.path)) as database, database:
            database.execute("DELETE FROM replica_blob WHERE sha256 = ?", (artifact["sha256"],))
        replica_missing = self.home / "replica-missing"
        freeze_workspace(original.folder, replica_missing)
        self.assertEqual(ReplicaStore(replica_missing / "replica.sqlite3").get_blob(artifact["sha256"]), contents)

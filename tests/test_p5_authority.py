"""Exercise explicit P5 authority and its durable write fence."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from suwan.instance_lock import InstanceAlreadyRunningError
from suwan.tasks.authority import AuthorityError, AuthorityStore
from suwan.tasks.node_store import NodeTaskStore


class P5AuthorityTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="suwan-p5-authority-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.control = self.root / "control"
        self.authority = AuthorityStore.initialize(self.control, "a")
        self.peer = AuthorityStore(self.control)

    def assert_denied(self, code, store, owner, epoch):
        with self.assertRaises(AuthorityError) as denied:
            with store.guard(owner, epoch):
                self.fail("unavailable or stale authority admitted a write")
        self.assertEqual(denied.exception.code, code)

    def test_missing_ledger_and_absent_witnesses_never_create_authority(self):
        missing = self.root / "missing"
        with self.assertRaises(AuthorityError) as absent:
            AuthorityStore(missing)
        self.assertEqual(absent.exception.code, "authority_unavailable")
        self.assertFalse(missing.exists())
        self.assertEqual(self.peer.status(), {
            "owner": "a", "epoch": 1, "online": {"a": False, "b": False}, "writes_available": False,
        })
        self.assert_denied("authority_stale", self.peer, "b", 1)
        self.assert_denied("authority_stale", self.peer, "a", 2)
        self.assert_denied("authority_unavailable", self.peer, "a", 1)

    def test_both_distinct_witnesses_are_required_for_writes(self):
        with self.authority.witness("a"):
            self.assertEqual(self.peer.status()["online"], {"a": True, "b": False})
            self.assert_denied("authority_unavailable", self.peer, "a", 1)
            with self.assertRaises(AuthorityError) as denied:
                self.peer.transfer("a", 1, "b")
            self.assertEqual(denied.exception.code, "authority_unavailable")
            with self.assertRaises(InstanceAlreadyRunningError):
                with self.peer.witness("a"):
                    self.fail("two instances held the same control slot")
            with self.peer.witness("b"):
                self.assertTrue(self.authority.status()["writes_available"])
                with self.peer.guard("a", 1):
                    self.assertEqual(self.peer.status()["online"], {"a": True, "b": True})
            self.assert_denied("authority_unavailable", self.authority, "a", 1)
            self.assertEqual(self.peer.status()["epoch"], 1)

    def test_transfer_persists_and_fences_the_old_owner_immediately(self):
        with self.authority.witness("a"), self.peer.witness("b"):
            with self.authority.guard("a", 1):
                pass
            promoted = self.peer.transfer("a", 1, "b")
            self.assertEqual((promoted["owner"], promoted["epoch"]), ("b", 2))
            reopened = AuthorityStore(self.control)
            self.assertEqual(reopened.status(), promoted)
            self.assert_denied("authority_stale", self.authority, "a", 1)
            self.assert_denied("authority_stale", self.authority, "b", 1)
            with reopened.guard("b", 2):
                pass
            returned = reopened.transfer("b", 2, "a")
            self.assertEqual((returned["owner"], returned["epoch"]), ("a", 3))
            self.assert_denied("authority_stale", self.authority, "a", 1)
            with self.authority.guard("a", 3):
                pass

    def test_admission_reentry_preserves_the_current_owner_and_epoch(self):
        with self.authority.witness("a"), self.peer.witness("b"):
            with self.authority.guard("a", 1):
                self.assert_denied("authority_stale", self.authority, "b", 1)
                self.assert_denied("authority_stale", self.authority, "a", 2)
                with self.authority.guard("a", 1):
                    pass
            self.peer.transfer("a", 1, "b")
            self.assert_denied("authority_stale", self.authority, "a", 1)
            with self.authority.guard("b", 2):
                pass

    def test_transfer_waits_until_the_guarded_queue_write_has_committed(self):
        attempting_transfer = Event()
        with self.authority.witness("a"), self.peer.witness("b"), ThreadPoolExecutor(max_workers=1) as executor:
            queue = NodeTaskStore(self.root / "queue.sqlite3", write_guard=lambda: self.authority.guard("a", 1))

            def transfer():
                attempting_transfer.set()
                promoted = self.peer.transfer("a", 1, "b")
                return promoted, queue.get("handoff-work")

            with self.authority.guard("a", 1):
                pending = executor.submit(transfer)
                self.assertTrue(attempting_transfer.wait(timeout=1))
                with self.assertRaises(TimeoutError):
                    pending.result(timeout=0.05)
                self.assertEqual(self.authority.status()["epoch"], 1)
                self.assertTrue(queue.enqueue("handoff-work", 1, {"operation": "test"}))
            promoted, committed = pending.result(timeout=2)
            self.assertEqual((promoted["owner"], promoted["epoch"]), ("b", 2))
            self.assertEqual(committed["state"], "ready")
            with self.assertRaises(AuthorityError) as stale:
                queue.enqueue("stale-work", 1, {"operation": "test"})
            self.assertEqual(stale.exception.code, "authority_stale")
            self.assertIsNone(queue.get("stale-work"))

    def test_status_probe_cannot_be_counted_as_the_missing_member(self):
        probing = Event()
        release = Event()
        original = self.peer._witness_lock

        @contextmanager
        def hold_probe(member):
            with original(member):
                if member == "b":
                    probing.set()
                    if not release.wait(2):
                        self.fail("missing witness probe was not released")
                yield

        with self.authority.witness("a"), ThreadPoolExecutor(max_workers=2) as executor:
            with patch.object(self.peer, "_witness_lock", side_effect=hold_probe):
                reading = executor.submit(self.peer.status)
                try:
                    self.assertTrue(probing.wait(1))
                    checking = executor.submit(self.assert_denied, "authority_unavailable", self.authority, "a", 1)
                    with self.assertRaises(TimeoutError):
                        checking.result(timeout=0.05)
                finally:
                    release.set()
                self.assertFalse(reading.result(timeout=2)["writes_available"])
                checking.result(timeout=2)

    def test_export_failure_does_not_retire_the_live_source(self):
        with self.authority.witness("a"), self.peer.witness("b"):
            with self.assertRaises(OSError):
                with self.authority.export_guard("a", 1, "a" * 64):
                    raise OSError("synthetic snapshot failure")
            with self.peer.guard("a", 1):
                pass
            self.assertNotIn("retired", self.peer.status())

    def test_sealed_authority_retries_only_the_same_export_after_restart(self):
        with self.authority.witness("a"), self.peer.witness("b"):
            with self.authority.export_guard("a", 1, "a" * 64):
                pass
            self.assert_denied("authority_stale", self.peer, "a", 1)
            with self.assertRaises(AuthorityError):
                self.peer.transfer("a", 1, "b")
        reopened = AuthorityStore(self.control)
        self.assertTrue(reopened.status()["retired"])
        with reopened.export_guard("a", 1, "a" * 64):
            pass
        with self.assertRaises(AuthorityError):
            with reopened.export_guard("a", 1, "b" * 64):
                self.fail("retired source changed its handoff ticket")


if __name__ == "__main__":
    unittest.main()

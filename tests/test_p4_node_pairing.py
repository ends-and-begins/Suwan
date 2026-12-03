"""Exercise P4 credential expiration, rotation, and durable revocation."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from suwan.tasks.node_pairing import DEFAULT_PAIRING_TTL_SECONDS, MAX_PAIRING_TTL_SECONDS, NodePairingStore


class NodePairingStoreTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="suwan-p4-pairing-")
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "devices.sqlite3"
        self.now = 100.0
        self.tick = 10.0
        self.pairing = self.open()

    def open(self):
        return NodePairingStore(self.path, clock=lambda: self.now, monotonic=lambda: self.tick)

    def allowed(self, node, token, pairing=None):
        with (pairing or self.pairing).authorize(node, token) as permitted:
            return permitted

    def test_credential_is_bound_to_node_and_stored_as_digest(self):
        token = self.pairing.issue("laptop")
        self.assertTrue(self.allowed("laptop", token))
        self.assertFalse(self.allowed("unpaired", token))
        self.assertFalse(self.allowed("laptop", "a" * 43))
        self.assertFalse(self.allowed("laptop", "非" * 43))
        self.assertFalse(self.allowed("wrong/node", token))
        with closing(sqlite3.connect(self.path)) as db:
            recorded = db.execute("SELECT digest FROM node_pairing WHERE node_id = ?", ("laptop",)).fetchone()
        self.assertEqual(recorded, (sha256(token.encode("ascii")).digest(),))
        self.assertNotIn(token.encode("ascii"), self.path.read_bytes())

    def test_expiration_persists_across_restart_and_has_an_exact_boundary(self):
        token = self.pairing.issue("laptop")
        reopened = self.open()
        self.now = 99.9
        self.assertTrue(self.allowed("laptop", token, reopened))
        self.now = 100.0 + DEFAULT_PAIRING_TTL_SECONDS - 0.01
        self.assertTrue(self.allowed("laptop", token, reopened))
        self.now = 100.0 + DEFAULT_PAIRING_TTL_SECONDS
        self.assertFalse(self.allowed("laptop", token, self.open()))

    def test_rotated_credential_uses_the_live_coordinator_clock_after_wall_rollback(self):
        old = self.pairing.issue("laptop", 3600)
        self.now = 3100
        self.tick += 60
        self.assertTrue(self.allowed("laptop", old))
        self.now = 100
        self.tick += 1
        target = self.path.with_name("fresh.token")
        self.open().issue_file("laptop", target, 900)
        fresh = target.read_text(encoding="ascii").strip()
        self.assertFalse(self.allowed("laptop", old))
        self.assertTrue(self.allowed("laptop", fresh))
        self.assertTrue(self.allowed("laptop", fresh, self.open()))
        self.tick += 899
        self.assertTrue(self.allowed("laptop", fresh))
        self.tick += 1
        self.assertFalse(self.allowed("laptop", fresh))
        self.tick = 1
        self.assertFalse(self.allowed("laptop", fresh, self.open()))

    def test_file_delivery_time_is_excluded_from_minimum_ttl(self):
        from suwan.tasks.node_pairing import _publish_no_replace

        old = self.pairing.issue("laptop")
        peer = self.open()
        target = self.path.with_name("slow.token")

        def slow_publish(stage, path):
            self.now += 2
            self.tick += 2
            _publish_no_replace(stage, path)

        with patch("suwan.tasks.node_pairing._publish_no_replace", side_effect=slow_publish):
            self.pairing.issue_file("laptop", target, 1)
        fresh = target.read_text(encoding="ascii").strip()
        self.assertFalse(self.allowed("laptop", old, peer))
        self.assertTrue(self.allowed("laptop", fresh, peer))
        self.tick += 1
        self.assertFalse(self.allowed("laptop", fresh, peer))

    def test_version_two_migration_preserves_existing_and_expired_credentials(self):
        active = self.pairing.issue("laptop")
        expired = self.pairing.issue("desktop", 1)
        self.now += 2
        self.assertFalse(self.allowed("desktop", expired))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE pairing_clock")
            db.execute("PRAGMA user_version = 2")
        self.now -= 2
        reopened = self.open()
        self.assertTrue(self.allowed("laptop", active, reopened))
        self.assertFalse(self.allowed("desktop", expired, reopened))

    def test_reissue_only_replaces_its_own_key_and_revocation_survives_restart(self):
        old = self.pairing.issue("laptop", 300)
        unrelated = self.pairing.issue("desktop", 300)
        new = self.open().issue("laptop", 120)
        self.assertNotEqual(new, old)
        self.assertFalse(self.allowed("laptop", old))
        self.assertTrue(self.allowed("laptop", new))
        self.assertTrue(self.pairing.revoke("laptop"))
        self.assertFalse(self.open().revoke("laptop"))
        self.assertFalse(self.allowed("laptop", new, self.open()))
        self.assertTrue(self.allowed("desktop", unrelated, self.open()))

    def test_observed_expiration_survives_clock_rollback_and_reopen(self):
        token = self.pairing.issue("laptop", 10)
        self.now = 110
        self.assertFalse(self.allowed("laptop", token))
        self.now = 105
        self.assertFalse(self.allowed("laptop", token))
        self.assertFalse(self.allowed("laptop", token, self.open()))

    def test_failed_file_delivery_keeps_old_pairing_and_releases_path(self):
        old = self.pairing.issue("laptop")
        target = self.path.with_name("laptop.token")
        with self.assertRaises(ValueError):
            self.pairing.issue_file("laptop", target, 0)
        self.assertFalse(target.exists())
        with patch("suwan.tasks.node_pairing.os.fsync", side_effect=OSError("fixture disk error")), \
                self.assertRaises(OSError):
            self.pairing.issue_file("laptop", target)
        self.assertFalse(target.exists())
        self.assertEqual(list(target.parent.glob(".pairing-*")), [])
        self.assertTrue(self.allowed("laptop", old))
        with patch.object(self.pairing, "_save_clock", side_effect=sqlite3.OperationalError("fixture DB error")):
            with self.assertRaises(sqlite3.OperationalError):
                self.pairing.issue_file("laptop", target)
        self.assertFalse(target.exists())
        self.assertTrue(self.allowed("laptop", old))
        self.pairing.issue_file("laptop", target)
        self.assertFalse(self.allowed("laptop", old))
        self.assertTrue(self.allowed("laptop", target.read_text().strip()))

    def test_bounds_reject_invalid_ttl_and_clock_without_overwriting_record(self):
        token = self.pairing.issue("laptop", MAX_PAIRING_TTL_SECONDS)
        for ttl in (0, -1, 1.5, True, MAX_PAIRING_TTL_SECONDS + 1):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                self.pairing.issue("laptop", ttl)
        with self.assertRaises(ValueError):
            self.pairing.issue("bad/node", 60)
        self.now = float("nan")
        with self.assertRaises(ValueError):
            self.pairing.issue("laptop", 60)
        self.now = 110.0
        self.assertTrue(self.allowed("laptop", token))

    def test_revocation_waits_until_the_admitted_operation_finishes(self):
        token = self.pairing.issue("laptop")
        revoker = self.open()
        with ThreadPoolExecutor(max_workers=1) as executor:
            with self.pairing.authorize("laptop", token) as permitted:
                self.assertTrue(permitted)
                revoked = executor.submit(revoker.revoke, "laptop")
                with closing(sqlite3.connect(self.path, timeout=0, isolation_level=None)) as db:
                    deadline = time.monotonic() + 2
                    while True:
                        try:
                            db.execute("BEGIN IMMEDIATE")
                        except sqlite3.OperationalError as exc:
                            self.assertEqual(exc.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                            break
                        db.rollback()
                        self.assertLess(time.monotonic(), deadline, "revoker did not acquire its write reservation")
                        time.sleep(0.01)
                self.assertFalse(revoked.done())
            self.assertTrue(revoked.result(timeout=3))
        self.assertFalse(self.allowed("laptop", token))

    def test_missing_or_foreign_database_fails_closed(self):
        token = self.pairing.issue("laptop")
        self.path.unlink()
        with self.assertRaises(sqlite3.Error):
            self.allowed("laptop", token)
        self.assertFalse(self.path.exists())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE other (name TEXT)")
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.open()
        self.assertEqual(self.path.read_bytes(), before)

    def test_redirected_database_is_rejected_before_opening(self):
        link = self.path.with_name("duplicate.sqlite3")
        try:
            os.link(self.path, link)
        except OSError as exc:
            self.skipTest(f"this filesystem cannot create a local hard link ({type(exc).__name__})")
        with self.assertRaises(ValueError):
            NodePairingStore(link)


if __name__ == "__main__":
    unittest.main()

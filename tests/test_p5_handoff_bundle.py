"""Exercise the archive that is staged before P5 retires a source authority."""

from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from suwan.tasks.handoff_bundle import (
    DATABASES, MANIFEST_NAME, SOURCES, TARGET_STATE_NAME, TICKET_NAME, HandoffBundleError, create_ticket,
    destination_ticket, prepare_target, read_bundle, read_ticket, write_bundle,
)


class HandoffBundleTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="suwan-p5-handoff-bundle-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.ticket_path = self.root / "handoff-ticket.json"
        self.ticket = create_ticket(self.ticket_path, "b")
        self.bundle = self.root / "handoff.zip"
        self.destination = self.root / "staging"
        self.expected = {}
        for name in DATABASES | SOURCES | {"reports/report-" + "a" * 32 + ".md"}:
            contents = name.encode("utf-8")
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
            self.expected[name] = contents

    def test_bound_ticket_round_trip_keeps_secret_out_and_preserves_payload(self):
        write_bundle(self.source, self.bundle, self.ticket, "a", 7)
        self.assertEqual(self.ticket.identifier, read_ticket(self.ticket_path).identifier)
        self.assertNotIn(self.ticket._secret, repr(self.ticket))
        manifest = read_bundle(self.bundle, self.destination, read_ticket(self.ticket_path))
        self.assertEqual((manifest["source_owner"], manifest["source_epoch"], manifest["target_owner"]), ("a", 7, "b"))
        self.assertEqual({member["name"] for member in manifest["files"]}, set(self.expected))
        actual = {path.relative_to(self.destination).as_posix(): path.read_bytes()
                  for path in self.destination.rglob("*") if path.is_file()}
        self.assertEqual(actual, self.expected)
        self.assertNotIn(self.ticket._secret.encode("ascii"), self.bundle.read_bytes())

    def test_bundle_for_another_destination_does_not_write_files(self):
        write_bundle(self.source, self.bundle, self.ticket, "a", 7)
        other = create_ticket(self.root / "other-ticket.json", "b")
        with self.assertRaisesRegex(HandoffBundleError, "does not match this destination"):
            read_bundle(self.bundle, self.destination, other)
        self.assertFalse(self.destination.exists())

    def test_signed_manifest_detects_an_epoch_change(self):
        write_bundle(self.source, self.bundle, self.ticket, "a", 7)
        changed = self.root / "edited-manifest.zip"
        with ZipFile(self.bundle) as original, ZipFile(changed, "x") as output:
            for name in original.namelist():
                data = original.read(name)
                if name == MANIFEST_NAME:
                    data = data.replace(b'"source_epoch":7', b'"source_epoch":8')
                output.writestr(name, data)
        with self.assertRaisesRegex(HandoffBundleError, "signature does not match"):
            read_bundle(changed, self.destination, self.ticket)
        self.assertFalse(self.destination.exists())

    def test_asset_digest_detects_a_changed_report_after_manifest_was_signed(self):
        write_bundle(self.source, self.bundle, self.ticket, "a", 7)
        changed = self.root / "edited-report.zip"
        with ZipFile(self.bundle) as original, ZipFile(changed, "x") as output:
            for name in original.namelist():
                data = original.read(name)
                if name.startswith("reports/"):
                    data = data.upper()
                output.writestr(name, data)
        with self.assertRaisesRegex(HandoffBundleError, "digest does not match"):
            read_bundle(changed, self.destination, self.ticket)

    def test_stage_allowlist_and_no_overwrite(self):
        added = self.source / "notes.txt"
        added.write_bytes(b"outside the handoff file list")
        with self.assertRaisesRegex(HandoffBundleError, "unexpected handoff workspace files"):
            write_bundle(self.source, self.bundle, self.ticket, "a", 7)
        self.assertFalse(self.bundle.exists())
        added.unlink()
        write_bundle(self.source, self.bundle, self.ticket, "a", 7)
        with self.assertRaises(FileExistsError):
            write_bundle(self.source, self.bundle, self.ticket, "a", 8)
        with self.assertRaises(FileExistsError):
            create_ticket(self.ticket_path, "a")
        self.assertEqual(read_ticket(self.ticket_path).identifier, self.ticket.identifier)
        self.assertEqual(read_bundle(self.bundle, self.destination, self.ticket)["source_epoch"], 7)

    def test_transport_ticket_cannot_be_used_as_local_destination_state(self):
        target = self.root / "target"
        target.mkdir()
        state, transport = target / TARGET_STATE_NAME, target / TICKET_NAME
        prepared = prepare_target(state, transport, "b")
        write_bundle(self.source, self.bundle, read_ticket(transport), "a", 7)
        copied_ticket = self.root / TARGET_STATE_NAME
        copied_ticket.write_bytes(transport.read_bytes())
        with self.assertRaisesRegex(HandoffBundleError, "unsupported handoff destination state"):
            destination_ticket(copied_ticket)
        with self.assertRaisesRegex(HandoffBundleError, "unsupported handoff ticket"):
            read_ticket(state)
        self.assertEqual(read_bundle(self.bundle, self.destination, destination_ticket(state))["ticket_id"],
                         prepared.identifier)

    def test_independent_destination_seeds_do_not_share_authority(self):
        states = []
        for name in ("first", "second"):
            target = self.root / name
            target.mkdir()
            state = target / TARGET_STATE_NAME
            prepare_target(state, target / TICKET_NAME, "b")
            states.append(state)
        first, second = (destination_ticket(state) for state in states)
        self.assertNotEqual(first.identifier, second.identifier)
        write_bundle(self.source, self.bundle, first, "a", 7)
        with self.assertRaisesRegex(HandoffBundleError, "does not match this destination"):
            read_bundle(self.bundle, self.destination, second)
        self.assertFalse(self.destination.exists())

    def test_preparation_retry_does_not_change_destination_identity_or_overwrite(self):
        state = self.root / TARGET_STATE_NAME
        transport = self.root / "delivery" / TICKET_NAME
        with self.assertRaises(FileNotFoundError):
            prepare_target(state, transport, "b")
        initial = destination_ticket(state)

        transport.parent.mkdir()
        unrelated = create_ticket(transport, "b")
        with self.assertRaises(FileExistsError):
            prepare_target(state, transport, "b")
        self.assertEqual(read_ticket(transport), unrelated)
        with self.assertRaisesRegex(HandoffBundleError, "belongs to a different owner"):
            prepare_target(state, transport, "a")
        transport.unlink()

        self.assertEqual(prepare_target(state, transport, "b"), initial)
        self.assertEqual(prepare_target(state, transport, "b"), initial)
        self.assertEqual(read_ticket(transport), initial)

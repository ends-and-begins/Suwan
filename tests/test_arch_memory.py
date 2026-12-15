"""Ownership of returned memory records and per-turn fact reads."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from suwan.adapters.filestore import DataFileError
from suwan.bus import EventBus
from suwan.clock import ManualClock
from suwan.organs import memory as memory_module
from suwan.organs.memory import MemoryOrgan


class MemoryOwnershipTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "memories.json"
        self.memory = MemoryOrgan(EventBus(), ManualClock(), file_path=self.path)

    def test_receipts_and_queries_cannot_change_a_record_or_its_durable_value(self):
        memory = self.memory
        saved = memory.update_fact("user.name", "Alpha")
        identifier = saved.id
        readers = {
            "write receipt": lambda: saved,
            "unchanged fact": lambda: memory.update_fact("user.name", "Alpha"),
            "fact": lambda: memory.get_fact("user.name"),
            "item": lambda: memory.get_item(identifier),
            "collection": lambda: memory.items[0],
            "management page": lambda: memory.list_items()[0],
            "search": lambda: memory.search("Alpha")[0].item,
            "keyword recall": lambda: memory.recall_by_keyword("Alpha")[0],
            "recent": lambda: memory.get_recent()[0],
            "context": lambda: memory.get_context_recent()[0],
            "random": lambda: memory.get_random_fragments()[0],
            "random context": lambda: memory.recall_random(context_only=True)[0],
            "important": memory.get_high_importance_memory,
            "read snapshot": lambda: memory.read_snapshot().items[0],
        }
        version = memory.content_version(identifier)
        revision = memory.revision
        for name, read in readers.items():
            with self.subTest(name):
                copy = read()
                copy.content = "display edit"
                copy.fact_value = "display edit"
                self.assertEqual(memory.get_fact("user.name").fact_value, "Alpha")
                self.assertEqual(memory.get_item(identifier).content, "Alpha")
        memory.items.clear()
        self.assertEqual(memory.revision, revision)
        self.assertEqual(memory.content_version(identifier), version)
        memory.update_fact("user.city", "Example City")
        reopened = MemoryOrgan(EventBus(), ManualClock(), file_path=self.path)
        self.assertEqual(reopened.get_fact("user.name").fact_value, "Alpha")
        memory.update_fact("user.name", "Beta")
        self.assertGreater(memory.revision, revision)
        self.assertEqual(memory.fact_values()["user.name"], "Beta")

    def test_bootstrap_add_and_correction_receipts_are_detached(self):
        name = self.memory.bootstrap_identity("Alpha")
        name.fact_value = "edited"
        self.assertEqual(self.memory.get_fact("user.name").fact_value, "Alpha")
        for persist in (False, True):
            with self.subTest(persist=persist):
                item = self.memory.add("original", persist=persist)
                item.content = "edited"
                self.assertEqual(self.memory.get_item(item.id).content, "original")
                corrected = self.memory.correct(item.id, "corrected")
                corrected.content = "edited"
                self.assertEqual(self.memory.get_item(item.id).content, "corrected")

    def test_batch_fact_read_checks_disk_once_and_detects_external_change(self):
        self.memory.update_fact("user.name", "Alpha")
        self.memory.update_fact("user.city", "Example City")
        with patch.object(memory_module, "file_fingerprint", wraps=memory_module.file_fingerprint) as digest:
            values = self.memory.fact_values()
        self.assertEqual(values, {"user.name": "Alpha", "user.city": "Example City"})
        digest.assert_called_once_with(self.path)
        values["user.name"] = "edited"
        self.assertEqual(self.memory.fact_values()["user.name"], "Alpha")
        self.path.unlink()
        with self.assertRaises(DataFileError):
            self.memory.fact_values()
        self.assertEqual(self.memory.items, [])

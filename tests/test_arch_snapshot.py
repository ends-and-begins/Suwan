"""A complete snapshot is captured on the owner loop before disk I/O starts."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from suwan.bus import EventBus
from suwan.clock import ManualClock
from suwan.events import CLOCK_TICK
from suwan.organs.base import Organ
from suwan.organs.store import StateStoreOrgan


class VersionOrgan(Organ):
    def __init__(self, bus, clock, name):
        super().__init__(bus, clock)
        self.name = name
        self.value = {"versions": [0]}
        self.read_threads = []

    def state(self):
        self.read_threads.append(threading.get_ident())
        return self.value

    def restore_state(self, data):
        self.value = data


class SnapshotOwnershipTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.json"
        self.bus = EventBus()
        self.clock = ManualClock()
        self.first = VersionOrgan(self.bus, self.clock, "first")
        self.second = VersionOrgan(self.bus, self.clock, "second")
        self.store = StateStoreOrgan(self.bus, self.clock, organs=[self.first, self.second],
                                     file_path=self.path, save_interval=1)
        await self.bus.start()
        self.addAsyncCleanup(self.bus.stop)
        await self.store.start()
        self.addAsyncCleanup(self.store.stop)

    def versions(self):
        organs = json.loads(self.path.read_text(encoding="utf-8"))["organs"]
        return [organs[key]["versions"][0] for key in ("first", "second")]

    async def test_pair_captured_in_one_turn_and_detached_through_disk_commit(self):
        owner = threading.get_ident()
        loop = asyncio.get_running_loop()
        changed = threading.Event()
        write_threads = []
        original_read = self.first.state
        original_write = self.store._write_snapshot

        def advance_pair():
            self.first.value["versions"][0] = self.second.value["versions"][0] = 1
            changed.set()

        def first_read():
            value = original_read()
            loop.call_soon_threadsafe(advance_pair)
            return value

        def write_after_change(*args):
            write_threads.append(threading.get_ident())
            self.assertTrue(changed.wait(3))
            return original_write(*args)

        with patch.object(self.first, "state", first_read), patch.object(self.store, "_write_snapshot", write_after_change):
            await self.bus.publish(CLOCK_TICK, {"dt": 1})
            await self.bus.flush()
        self.assertEqual(self.first.read_threads, [owner])
        self.assertEqual(self.second.read_threads, [owner])
        self.assertEqual(len(write_threads), 1)
        self.assertNotEqual(write_threads[0], owner)
        self.assertEqual(self.versions(), [0, 0])
        self.assertEqual(self.store.restore(), 2)
        self.assertEqual([self.first.value["versions"], self.second.value["versions"]], [[0], [0]])

    async def test_slow_periodic_save_cannot_republish_before_a_later_explicit_save(self):
        entered, release = threading.Event(), threading.Event()
        owner = threading.get_ident()
        original = self.store._write_snapshot

        def delayed(*args):
            if threading.get_ident() != owner:
                entered.set()
                self.assertTrue(release.wait(5))
            original(*args)

        with patch.object(self.store, "_write_snapshot", delayed):
            try:
                await self.bus.publish(CLOCK_TICK, {"dt": 1})
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                self.first.value["versions"][0] = self.second.value["versions"][0] = 1
                await asyncio.to_thread(self.store.save)
                self.assertEqual(self.versions(), [1, 1])
            finally:
                release.set()
            await self.bus.flush()
        self.assertEqual(self.versions(), [1, 1])
        self.assertEqual(self.first.read_threads, [owner, owner])
        self.assertEqual(self.second.read_threads, [owner, owner])

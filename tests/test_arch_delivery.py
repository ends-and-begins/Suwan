"""Contracts for event delivery, sensory views and component lifecycle."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from suwan.bus import EventBus
from suwan.clock import ManualClock
from suwan.events import SENSOR_USER_MESSAGE
from suwan.organs.base import Organ
from suwan.organs.sensory import SensoryBufferOrgan


class DeliveryBoundaryTest(unittest.IsolatedAsyncioTestCase):
    async def test_each_consumer_and_replay_observe_the_published_value(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "events.jsonl"
            bus = EventBus(persist_path=path)
            first_ran = asyncio.Event()
            observed = []
            timestamps = []

            async def edit(event):
                timestamps.append(event.ts)
                event.data["rows"][0]["value"] = "handler"
                first_ran.set()

            async def observe(event):
                await first_ran.wait()
                observed.append((event.data["rows"][0]["value"], event.ts))

            bus.subscribe("sample", edit)
            bus.subscribe("sample", observe)
            original = {"rows": [{"value": "published"}]}
            await bus.publish("sample", original)
            # Queued events must be detached even before the bus starts workers.
            original["rows"][0]["value"] = "sender"
            await bus.start()
            try:
                await bus.flush()
                first_ran.clear()
                self.assertEqual(await bus.replay_historical(), 1)
                await bus.flush()
                saved = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(saved["data"]["rows"][0]["value"], "published")
                self.assertEqual(original["rows"][0]["value"], "sender")
                self.assertEqual(observed, [("published", saved["ts"])] * 2)
                self.assertEqual(timestamps, [saved["ts"]] * 2)
            finally:
                await bus.stop()

    async def test_reading_history_does_not_expose_its_storage(self):
        bus = EventBus()
        sensory = SensoryBufferOrgan(bus, ManualClock())
        await bus.start()
        try:
            await sensory.start()
            await bus.publish(SENSOR_USER_MESSAGE, {"text": "original"})
            await bus.flush()
            sensory.recent(1)[0]["text"] = "private edit"
            sensory.lines[0]["text"] = "other edit"
            self.assertEqual(sensory.recent(1)[0]["text"], "original")
            self.assertIn("original", sensory.as_history_lines(1))
            for count in (0, -1):
                self.assertEqual(sensory.recent(count), [])
                self.assertEqual(sensory.as_history_lines(count), "无。")
        finally:
            await sensory.stop()
            await bus.stop()


class StartupBoundaryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bus = EventBus()
        await self.bus.start()
        self.addAsyncCleanup(self.bus.stop)

    async def test_failed_component_can_retry_without_duplicate_resources(self):
        class Component(Organ):
            attempts = 0
            normal_stops = 0

            async def _on_start(self):
                self.attempts += 1
                self.sub = self._subscribe("sample", self.receive)
                self.worker = self._spawn(asyncio.Event().wait())
                if self.attempts == 1:
                    raise RuntimeError("storage not ready")

            async def receive(self, event):
                pass

            async def _on_stop(self):
                self.normal_stops += 1

        component = Component(self.bus, ManualClock())
        with self.assertRaisesRegex(RuntimeError, "storage not ready"):
            await component.start()
        self.assertFalse(component.started)
        self.assertTrue(component.worker.done())
        self.assertTrue(component.sub.task.done())
        self.assertEqual(self.bus.stats()["subscribers"], 0)
        await component.abort_start()
        await asyncio.gather(component.start(), component.start())
        self.assertTrue(component.started)
        self.assertEqual(component.attempts, 2)
        self.assertEqual(self.bus.stats()["subscribers"], 1)
        await component.abort_start()
        await component.abort_start()
        self.assertEqual(component.normal_stops, 0)
        self.assertEqual(self.bus.stats()["subscribers"], 0)
        await component.start()
        await component.stop()
        self.assertEqual(component.normal_stops, 1)

    async def test_cancelling_start_retires_partial_resources(self):
        entered = asyncio.Event()

        class Component(Organ):
            async def _on_start(self):
                self.sub = self._subscribe("sample", self.receive)
                self.worker = self._spawn(asyncio.Event().wait())
                entered.set()
                await asyncio.Event().wait()

            async def receive(self, event):
                pass

        component = Component(self.bus, ManualClock())
        start = asyncio.create_task(component.start())
        await asyncio.wait_for(entered.wait(), 1)
        self.assertFalse(component.started)
        start.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await start
        self.assertTrue(component.worker.done())
        self.assertTrue(component.sub.task.done())
        self.assertFalse(component.started)
        self.assertEqual(self.bus.stats()["subscribers"], 0)

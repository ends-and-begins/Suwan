"""Check authority and thread ownership through public runtime entry points."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from suwan.app import SuwanRuntime
from suwan.clock import ManualClock
from suwan.config import Settings
from suwan.frontends.bridge import RuntimeThread
from suwan.rpc import register_user_name


class RuntimeBoundaryTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = Settings.from_env(env={}, load_env=False, home_dir=Path(folder.name))

    def runtime(self):
        return SuwanRuntime(self.settings, clock=ManualClock(), api_enabled=False, network_enabled=False,
                            migrate_legacy_data=False)

    def test_name_commands_agree_with_memory_after_each_write_and_restart(self):
        async def scenario():
            runtime = self.runtime()
            await runtime.start()
            try:
                memory = runtime.organs["memory"]
                def check(name):
                    self.assertEqual(memory.get_fact("user.name").fact_value, name)
                    self.assertEqual(runtime.status()["identity"]["user_name"], name)

                await runtime.ask("我叫小明")
                check("小明")
                result = await runtime.memory_command("/memory set user.name=Alpha")
                self.assertTrue(result["ok"])
                check("Alpha")
                self.assertTrue(await register_user_name(runtime.bus, "Beta"))
                check("Beta")
                with patch.object(memory, "update_fact", side_effect=OSError("write failed")):
                    self.assertFalse(await register_user_name(runtime.bus, "Uncommitted"))
                check("Beta")
                await runtime.memory_command("/memory pause")
                self.assertFalse(await register_user_name(runtime.bus, "Unrecorded"))
                check("Beta")
            finally:
                await runtime.stop()
            resumed = self.runtime()
            await resumed.start()
            try:
                self.assertEqual(resumed.status()["identity"]["user_name"], "Beta")
                self.assertEqual(resumed.organs["memory"].get_fact("user.name").fact_value, "Beta")
            finally:
                await resumed.stop()
        asyncio.run(scenario())

    def test_status_is_collected_on_runtime_thread_and_detached(self):
        runtime = self.runtime()
        bridge = RuntimeThread(runtime)
        bridge.start()
        try:
            owner = bridge._thread.ident
            readings = []
            actual = runtime.status
            def observe():
                readings.append(threading.get_ident())
                return actual()
            with patch.object(runtime, "status", observe), patch(
                "suwan.organs.memory.file_fingerprint", side_effect=AssertionError("status read disk")
            ):
                state = bridge.status_view().result(timeout=5)
                state["identity"]["user_name"] = "only in view"
                self.assertIsNone(bridge.status()["identity"]["user_name"])
            self.assertEqual(readings, [owner, owner])
        finally:
            bridge.stop()

    def test_gui_can_request_status_while_owner_is_committing(self):
        runtime = self.runtime()
        bridge = RuntimeThread(runtime)
        entered, release = threading.Event(), threading.Event()
        bridge.start()
        try:
            memory = runtime.organs["memory"]
            update = memory.update_fact

            def paused_update(*args, **kwargs):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("writer did not resume")
                return update(*args, **kwargs)

            with patch.object(memory, "update_fact", paused_update):
                write = bridge.memory_command("/memory set user.name=Updated")
                self.assertTrue(entered.wait(5))
                status = bridge.status_view()
                self.assertFalse(status.done())
                release.set()
                self.assertTrue(write.result(timeout=5)["ok"])
                self.assertEqual(status.result(timeout=5)["identity"]["user_name"], "Updated")
        finally:
            release.set()
            bridge.stop()

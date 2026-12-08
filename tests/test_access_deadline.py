import asyncio
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('access_deadline', Path(__file__).resolve().parents[1] / 'voice_agent/runtime/access_deadline.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class DeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_deadline_stops_only_its_job_and_handles_clock_changes(self):
        current, stops = [1000], []
        async def sleep(seconds):
            current[0] += seconds
        guard = module.AccessDeadline(1031, lambda **kw: stops.append(kw), clock=lambda: current[0], sleep=sleep)
        await guard.task
        self.assertEqual(len(stops), 1)
        self.assertEqual(current[0], 1031)
        await guard.aclose()

    async def test_normal_access_has_no_timer_and_shutdown_cancels_pending_deadline(self):
        stops = []
        ordinary = module.AccessDeadline(None, lambda **kw: stops.append(kw))
        self.assertIsNone(ordinary.task)
        await ordinary.aclose()
        demo = module.AccessDeadline(9999999999, lambda **kw: stops.append(kw))
        await asyncio.sleep(0)
        await demo.aclose()
        self.assertTrue(demo.task.cancelled())
        self.assertEqual(stops, [])

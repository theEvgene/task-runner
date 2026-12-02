import unittest

from scripts.t_gitlab.status_monitor import monitor_status


class MonitorTest(unittest.TestCase):
    def test_stops_at_terminal_without_extra_observation(self):
        calls = []
        def observe():
            calls.append(1)
            return {"verdict": "running" if len(calls) == 1 else "passed"}
        self.assertEqual(monitor_status(observe, 5)["verdict"], "passed")
        self.assertEqual(len(calls), 2)

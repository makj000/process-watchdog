import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import watchdog


class WatchdogGroupAlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        self.config_file = os.path.join(self.tmp.name, "config.json")
        self.state_file = os.path.join(self.tmp.name, "state.json")
        self.log_file = os.path.join(self.tmp.name, "watchdog.log")
        self.sent = []

        self.patches = [
            mock.patch.object(watchdog, "CONFIG_FILE", self.config_file),
            mock.patch.object(watchdog, "STATE_FILE", self.state_file),
            mock.patch.object(watchdog, "LOG_FILE", self.log_file),
            mock.patch.object(watchdog, "load_env", return_value={}),
            mock.patch.object(watchdog, "send_telegram", self.record_telegram),
            mock.patch.object(watchdog, "ps_commands", return_value={}),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def record_telegram(self, env, text):
        self.sent.append(text)

    def write_config(self, **overrides):
        config = {
            "single_proc_rss_mb": 2048,
            "single_proc_cpu_pct": 200,
            "cpu_sustained_seconds": 600,
            "group_total_rss_mb": 3000,
            "group_count": 20,
            "group_count_min_rss_mb": 300,
            "group_count_sustained_seconds": 900,
            "ongoing_reminder_seconds": 1800,
            "ignore_commands": [],
        }
        config.update(overrides)
        with open(self.config_file, "w") as f:
            json.dump(config, f)

    def write_state(self, state):
        with open(self.state_file, "w") as f:
            json.dump(state, f)

    def read_state(self):
        with open(self.state_file) as f:
            return json.load(f)

    def processes(self, count, rss_mb, comm="mdworker_shared"):
        return [
            {"pid": pid, "rss_mb": rss_mb, "pcpu": 0, "comm": comm}
            for pid in range(1, count + 1)
        ]

    def run_with_processes(self, procs):
        with mock.patch.object(watchdog, "ps_snapshot", return_value=procs):
            watchdog.main()

    def test_group_count_alert_waits_until_sustained_threshold(self):
        self.write_config()

        self.run_with_processes(self.processes(count=20, rss_mb=16))

        self.assertEqual([], self.sent)
        state = self.read_state()
        self.assertIn("mdworker_shared", state["pending_groups"])

        state["pending_groups"]["mdworker_shared"] = (
            datetime.now(timezone.utc) - timedelta(seconds=901)
        ).isoformat()
        self.write_state(state)

        self.run_with_processes(self.processes(count=20, rss_mb=16))

        self.assertEqual(1, len(self.sent))
        self.assertIn("NEW: Many instances: 20x mdworker_shared using 320 MB combined", self.sent[0])

    def test_group_count_pending_state_clears_when_condition_recovers(self):
        self.write_config()
        self.write_state({
            "pending_groups": {
                "mdworker_shared": datetime.now(timezone.utc).isoformat()
            }
        })

        self.run_with_processes(self.processes(count=19, rss_mb=16))

        self.assertEqual([], self.sent)
        self.assertEqual({}, self.read_state()["pending_groups"])

    def test_group_total_memory_alerts_immediately(self):
        self.write_config()

        self.run_with_processes(self.processes(count=1, rss_mb=3001, comm="llama-server"))

        self.assertEqual(1, len(self.sent))
        self.assertIn("NEW: Many instances: 1x llama-server using 3001 MB combined", self.sent[0])
        self.assertEqual({}, self.read_state()["pending_groups"])


if __name__ == "__main__":
    unittest.main()

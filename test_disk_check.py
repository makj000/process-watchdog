import os
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timezone

import disk_check


class DiskCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name

    def mkdirs(self, *names):
        for n in names:
            os.makedirs(os.path.join(self.root, n))

    def test_parse_du_ignores_error_lines(self):
        out = "10\t/a\ndu: /b: Operation not permitted\n20\t/a/c d\n"
        self.assertEqual(disk_check.parse_du(out), {"/a": 10, "/a/c d": 20})

    def test_growth_reports_only_above_threshold_including_new_folders(self):
        prev = {"/a": 100, "/b": 100}
        cur = {"/a": 150, "/b": 400, "/new": 300}
        rows = disk_check.growth(prev, cur, 100)
        self.assertEqual([r[0] for r in rows], ["/b", "/new"])

    def test_orphan_processes_flags_trashed_and_missing_executables(self):
        exe = os.path.join(self.root, "alive")
        open(exe, "w").close()
        ps = "\n".join([
            f"1 {exe}",
            "2 /Users/x/.Trash/Recorder.app/Contents/MacOS/rec",
            f"3 {self.root}/gone/binary",
            "4 kernel_task",
        ])
        found = disk_check.orphan_processes(ps)
        self.assertEqual([pid for pid, _ in found], [2, 3])

    def test_prune_versions_keeps_newest_per_name(self):
        self.mkdirs("chromium-1208", "chromium-1243", "chromium-1234",
                    "chromium_headless_shell-1208", "chromium_headless_shell-1243", "ffmpeg-1011", ".links")
        removed, errors = disk_check.prune_versions(self.root, 2)
        self.assertEqual(errors, [])
        self.assertEqual([os.path.basename(p) for p, _ in removed], ["chromium-1208"])
        self.assertEqual(sorted(os.listdir(self.root)),
                         [".links", "chromium-1234", "chromium-1243",
                          "chromium_headless_shell-1208", "chromium_headless_shell-1243", "ffmpeg-1011"])

    def test_prune_versions_orders_dotted_versions_numerically(self):
        self.mkdirs("mac_arm-131.0.6778.204", "mac_arm-149.0.7827.22", "mac_arm-148.0.7778.97", "mac_arm-157.0.8103.50")
        disk_check.prune_versions(self.root, 2)
        self.assertEqual(sorted(os.listdir(self.root)), ["mac_arm-149.0.7827.22", "mac_arm-157.0.8103.50"])

    def test_prune_versions_skips_symlinks_and_rejects_keep_zero(self):
        self.mkdirs("real-1", "real-2", "real-3")
        os.symlink(os.path.join(self.root, "real-1"), os.path.join(self.root, "link-9"))
        disk_check.prune_versions(self.root, 1)
        self.assertEqual(sorted(os.listdir(self.root)), ["link-9", "real-3"])
        with self.assertRaises(ValueError):
            disk_check.prune_versions(self.root, 0)

    def test_growth_skips_home_and_parents_explained_by_children(self):
        prev = {"/h": 0, "/h/Library": 0, "/h/Library/Caches": 0, "/h/dev": 0, "/h/dev/a": 0, "/h/dev/b": 0}
        cur = {"/h": 500, "/h/Library": 300, "/h/Library/Caches": 300, "/h/dev": 200, "/h/dev/a": 50, "/h/dev/b": 50}
        rows = disk_check.growth(prev, cur, 100, skip=("/h",))
        self.assertEqual([r[0] for r in rows], ["/h/Library/Caches", "/h/dev"])

    def test_du_tree_raises_when_root_missing_from_output(self):
        with mock.patch.object(disk_check, "run", return_value=(False, "TimeoutExpired")):
            with self.assertRaises(RuntimeError):
                disk_check.du_tree("/h", 2)

    def test_telegram_text_is_capped(self):
        lines = [f"alert {i} " + "x" * 100 for i in range(100)]
        text = disk_check.telegram_text(lines, "http://localhost:8091/")
        self.assertLessEqual(len(text), 3600)
        self.assertIn("more, see the report", text)
        self.assertTrue(text.endswith("http://localhost:8091/"))

    def test_newest_backup_age(self):
        self.mkdirs("20261126T080001Z", "20261202T230001Z", "latest-not-a-snapshot")
        now = datetime(2026, 12, 4, 23, 0, 1, tzinfo=timezone.utc)
        self.assertAlmostEqual(disk_check.newest_backup_age_days(self.root, now), 2.0, places=3)
        self.assertIsNone(disk_check.newest_backup_age_days(os.path.join(self.root, "missing"), now))

    def test_blocked_present(self):
        self.mkdirs("Removed")
        present = disk_check.blocked_present([os.path.join(self.root, "Removed"), os.path.join(self.root, "Other")])
        self.assertEqual(present, [os.path.join(self.root, "Removed")])

    def test_render_html_escapes_paths(self):
        report = {
            "generated": "now", "generated_iso": "2026-12-04T00:00:00+00:00", "free_gb": 10, "used_pct": 50, "freed_gb": 1, "backup_age": "1 d",
            "free_level": "red", "backup_level": "green",
            "alerts": [("<b>x</b>", "中")], "actions": [], "failures": [], "growth": [], "growth_gb": 1,
            "caches": [{"name": "npm", "kb": 7 * 1024 ** 2, "warn_gb": 5, "level": "red", "limit_en": "none", "limit_zh": "无"}],
            "top": [], "pending": [{"en": "decide", "zh": "决定"}],
        }
        page = disk_check.render_html(report)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page)
        self.assertNotIn("<b>x</b>", page)
        focus = page.split("Where to focus")[1].split("<h2>Alerts")[0]
        self.assertLess(focus.index("Only 10 GB free"), focus.index("decide"))
        self.assertIn("npm is 7.0 GB, over its 5 GB mark", focus)
        self.assertIn("Home Ops Dashboard / 家庭运维看板", page)
        self.assertNotIn("Home network fixed IPs", page)

    def test_render_html_renders_and_escapes_fixed_ips(self):
        report = {
            "generated": "now", "generated_iso": "2026-12-04T00:00:00+00:00", "free_gb": 200, "used_pct": 50, "freed_gb": 0, "backup_age": "0.1 d",
            "free_level": "green", "backup_level": "green",
            "alerts": [], "actions": [], "failures": [], "growth": [], "growth_gb": 1,
            "caches": [], "top": [], "pending": [],
            "fixed_ips": [{
                "ip": "192.168.1.85",
                "device_en": "TP-Link <HS100>",
                "device_zh": "充电插座",
                "mac": "70:4F:57:7B:AC:87",
                "purpose_en": "Wiko charge guard",
                "purpose_zh": "Wiko 充电保护",
            }],
        }
        page = disk_check.render_html(report)
        self.assertIn("Home network fixed IPs / 家庭网络固定 IP", page)
        self.assertIn("192.168.1.85", page)
        self.assertIn("70:4F:57:7B:AC:87", page)
        self.assertIn("TP-Link &lt;HS100&gt;", page)
        self.assertNotIn("<HS100>", page)

    def test_du_kb_returns_none_when_privacy_blocks_reading(self):
        out = "du: /x/Data: Operation not permitted\n0\t/x"
        with mock.patch.object(disk_check, "run", return_value=(False, out)):
            self.assertIsNone(disk_check.du_kb(self.root))

    def test_levels(self):
        self.assertEqual(disk_check.free_level(40, 50, 100), "red")
        self.assertEqual(disk_check.free_level(80, 50, 100), "yellow")
        self.assertEqual(disk_check.free_level(240, 50, 100), "green")
        self.assertEqual(disk_check.backup_level(None, 4), "red")
        self.assertEqual(disk_check.backup_level(4.5, 4), "red")
        self.assertEqual(disk_check.backup_level(3.5, 4), "yellow")
        self.assertEqual(disk_check.backup_level(0.5, 4), "green")
        self.assertEqual(disk_check.cache_level(21 * 1024 ** 2, 20), "red")
        self.assertEqual(disk_check.cache_level(19 * 1024 ** 2, 20), "green")
        self.assertEqual(disk_check.cache_level(None, 20), "yellow")
        self.assertEqual(disk_check.growth_level(6 * 1024 ** 2), "red")
        self.assertEqual(disk_check.growth_level(2 * 1024 ** 2), "yellow")


if __name__ == "__main__":
    unittest.main()

"""Use synthetic counters only. No live /proc data is required."""

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from tools import observe


class ObserverTests(unittest.TestCase):
    def test_disks_and_writeback(self):
        names = "sata1 sata2 sata1p1 md0 dm-0 nvme0n1".split()
        lines = [f"8 0 {name} 12 0 40 0 8 0 20 0 0 0 0" for name in names]
        with patch.object(observe, "read", return_value="\n".join(lines)):
            drives = observe.disks()
        self.assertEqual(set(drives), {"sata1", "sata2"})
        with patch.object(observe, "glob", return_value=["cache"]), \
             patch.object(observe, "read", return_value="dirty_writeback_sync_kb=1 dirty_writeback_kb=58"):
            cache = observe.writeback()
        zeros = {k: (0, 0, 0, 0) for k in drives}
        line = observe.report((zeros, {"cache": 16}, {}), (drives, cache, {}), 2)
        self.assertEqual(line, "sata1 10.0 IOPS 10.0/5.0 | sata2 10.0 IOPS 10.0/5.0"
                               " | dirty_writeback_kb=+42 | top -")

    def test_missing_and_reset_counters(self):
        start = ({"sata1": (10, 0, 0, 0)}, {"cache": 1}, {("5", "10"): (0, 0)})
        end = ({"sata1": (0, 0, 0, 0)}, {"cache": 0}, {("5", "11"): (99999, 0)})
        self.assertEqual(observe.report(start, end, 2), "drives=n/a | top -")
        self.assertEqual(observe.report(start, ({}, {}, {}), 2), "drives=n/a | top -")

    def test_process_parsing_and_privacy(self):
        stat = "5 (private) name) S " + "0 " * 18 + "300 0"
        counters = "rchar: 5000\nread_bytes: 4096\nwrite_bytes: 1024\n"
        with patch.object(observe, "glob", return_value=["/proc/5", "/proc/6"]), \
             patch.object(observe, "read", side_effect=[stat, counters, PermissionError()]):
            self.assertEqual(observe.processes(), {("5", "300"): (4096, 1024)})
        before = {(str(i), "1"): (1024, 0) for i in range(1, 5)}
        after = {key: (1024 + int(key[0]) * 1024, 2048) for key in before}
        groups = ["2:name=synomonitor:/Photos.slice/private.service\n1:name=systemd:/other",
                  "2:name=synomonitor:/192.0.2.1.slice", FileNotFoundError()]
        with patch.object(observe, "read", side_effect=groups):
            self.assertEqual(observe.busiest(before, after, 2),
                             "4@Photos 2.0/1.0, 3@? 1.5/1.0, 2@? 1.0/1.0")

    def test_short_final_interval_and_limited_access(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(observe.sys, "argv", ["observe.py", "--seconds", "7"]), \
             patch.object(observe.os, "geteuid", return_value=1000), \
             patch.object(observe, "snapshot", return_value=({}, {}, {})), \
             patch.object(observe.time, "monotonic", side_effect=[0, 0, 5, 5, 7]), \
             patch.object(observe.time, "sleep") as sleep, \
             redirect_stdout(stdout), redirect_stderr(stderr):
            observe.main()
        self.assertIn("without root", stderr.getvalue())
        self.assertEqual([args[0][0] for args in sleep.call_args_list], [5, 2])
        self.assertEqual(stdout.getvalue().count("top -"), 2)

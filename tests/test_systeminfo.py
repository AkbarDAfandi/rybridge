import tempfile
import unittest
from pathlib import Path

from rybridge.systeminfo import (
    SystemInfoCollector,
    parse_cpu_stat,
    parse_meminfo,
    parse_net_dev,
)


class SystemInfoParsingTests(unittest.TestCase):
    def test_meminfo_uses_memavailable(self):
        text = (
            "MemTotal:       16000000 kB\n"
            "MemFree:         2000000 kB\n"
            "MemAvailable:    8000000 kB\n"
        )
        total, used = parse_meminfo(text)
        self.assertEqual(total, 16000000 * 1024)
        self.assertEqual(used, (16000000 - 8000000) * 1024)

    def test_net_dev_sums_all_interfaces_except_lo(self):
        text = (
            "Inter-|   Receive                                                |  Transmit\n"
            " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
            "    lo: 999999 0 0 0 0 0 0 0 888888 0 0 0 0 0 0 0\n"
            "  eth0: 1000 10 0 0 0 0 0 0 2500 20 0 0 0 0 0 0\n"
            " wlan0:  500 5 0 0 0 0 0 0  700 7 0 0 0 0 0 0\n"
        )
        up, down = parse_net_dev(text)
        self.assertEqual(down, 1500)
        self.assertEqual(up, 3200)

    def test_cpu_stat_parse_and_usage_delta(self):
        first = parse_cpu_stat("cpu  100 0 50 850 0 0 0 0 0 0\ncpu0 1 2 3 4 5 6 7 8\n")
        self.assertEqual(first, (150, 1000))
        second = parse_cpu_stat("cpu  150 0 50 900 0 0 0 0 0 0\n")
        self.assertEqual(second, (200, 1100))

    def test_collector_reads_fake_proc_and_sys_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "proc" / "net").mkdir(parents=True)
            (root / "sys" / "class" / "thermal" / "thermal_zone0").mkdir(parents=True)
            (root / "proc" / "meminfo").write_text(
                "MemTotal:       1000 kB\nMemAvailable:    400 kB\n", encoding="ascii"
            )
            (root / "proc" / "stat").write_text(
                "cpu  100 0 50 850 0 0 0 0 0 0\n", encoding="ascii"
            )
            (root / "proc" / "net" / "dev").write_text(
                "    lo: 1 0 0 0 0 0 0 0 2 0 0 0 0 0 0 0\n"
                "  eth0: 100 1 0 0 0 0 0 0 50 1 0 0 0 0 0 0\n",
                encoding="ascii",
            )
            (root / "sys" / "class" / "thermal" / "thermal_zone0" / "temp").write_text(
                "45000\n", encoding="ascii"
            )
            data_dir = root / "data"
            data_dir.mkdir()
            collector = SystemInfoCollector(
                proc_root=root / "proc",
                sys_root=root / "sys",
                disk_path=str(data_dir),
            )
            info = collector.collect()
            self.assertEqual(info["memTotal"], 1000 * 1024)
            self.assertEqual(info["memUsed"], 600 * 1024)
            self.assertEqual(info["netWorkTotalDown"], 100)
            self.assertEqual(info["netWorkTotalUp"], 50)
            self.assertEqual(info["cpuTemperater"], 45.0)
            self.assertGreater(info["diskSpaceTotal"], 0)
            self.assertGreater(info["diskSpceAvailable"], 0)
            # Second sample: busy +100 and idle +500 of 600 total ticks.
            (root / "proc" / "stat").write_text(
                "cpu  200 0 50 1350 0 0 0 0 0 0\n", encoding="ascii"
            )
            info2 = collector.collect()
            self.assertAlmostEqual(info2["cpuUsage"], 100.0 / 600.0 * 100.0, places=2)


if __name__ == "__main__":
    unittest.main()

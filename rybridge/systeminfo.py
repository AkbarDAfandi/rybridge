"""Collect Linux system statistics for the ``watchSystemInfo`` stream."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path


def parse_meminfo(text: str) -> tuple[int, int]:
    """Return ``(memTotalBytes, memUsedBytes)`` from /proc/meminfo text."""

    values: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        parts = rest.split()
        if not parts:
            continue
        try:
            values[key.strip()] = int(parts[0]) * 1024
        except ValueError:
            continue
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable")
    if available is None:
        available = (
            values.get("MemFree", 0)
            + values.get("Buffers", 0)
            + values.get("Cached", 0)
        )
    used = max(0, total - available)
    return total, used


def parse_net_dev(text: str) -> tuple[int, int]:
    """Return ``(totalUpBytes, totalDownBytes)`` excluding loopback."""

    up = 0
    down = 0
    for line in text.splitlines():
        if ":" not in line:
            continue
        name, _, rest = line.partition(":")
        if name.strip().startswith("lo") or name.strip().startswith("Inter") or name.strip().startswith("face"):
            continue
        fields = rest.split()
        if len(fields) < 9:
            continue
        try:
            down += int(fields[0])  # rx bytes
            up += int(fields[8])  # tx bytes
        except ValueError:
            continue
    return up, down


def parse_cpu_stat(text: str) -> tuple[int, int] | None:
    """Return ``(busyTicks, totalTicks)`` from the aggregate /proc/stat line."""

    for line in text.splitlines():
        if not line.startswith("cpu "):
            continue
        parts = line.split()
        try:
            numbers = [int(part) for part in parts[1:9]]
        except ValueError:
            return None
        while len(numbers) < 8:
            numbers.append(0)
        total = sum(numbers)
        idle = numbers[3] + numbers[4]
        busy = total - idle
        return busy, total
    return None


class SystemInfoCollector:
    def __init__(
        self,
        proc_root: str | os.PathLike[str] = "/proc",
        sys_root: str | os.PathLike[str] = "/sys",
        disk_path: str | os.PathLike[str] = "/",
    ):
        self.proc_root = Path(proc_root)
        self.sys_root = Path(sys_root)
        self.disk_path = str(disk_path)
        self._lock = threading.Lock()
        self._last_cpu: tuple[int, int] | None = None

    def _read_text(self, path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _disk(self) -> tuple[int, int]:
        try:
            st = os.statvfs(self.disk_path)
        except OSError:
            return 0, 0
        unit = st.f_frsize or st.f_bsize
        return st.f_blocks * unit, st.f_bavail * unit

    def _cpu_temperature(self) -> float:
        candidates: list[Path] = []
        thermal = self.sys_root / "class" / "thermal"
        try:
            candidates.extend(sorted(thermal.glob("thermal_zone*/temp")))
        except OSError:
            pass
        hwmon = self.sys_root / "class" / "hwmon"
        try:
            candidates.extend(sorted(hwmon.glob("hwmon*/temp1_input")))
        except OSError:
            pass
        for path in candidates:
            try:
                raw = float(path.read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                continue
            if raw > 1000.0:
                raw /= 1000.0
            elif raw > 200.0:
                raw /= 10.0
            if raw > 0:
                return raw
        return 0.0

    def _cpu_usage(self) -> float:
        text = self._read_text(self.proc_root / "stat")
        sample = parse_cpu_stat(text)
        if sample is None:
            return 0.0
        with self._lock:
            prev = self._last_cpu
            self._last_cpu = sample
        if prev is None:
            return 0.0
        busy, total = sample
        pbusy, ptotal = prev
        dtotal = total - ptotal
        dbusy = busy - pbusy
        if dtotal <= 0:
            return 0.0
        usage = dbusy / dtotal * 100.0
        return max(0.0, min(100.0, usage))

    def collect(self) -> dict:
        mem_total, mem_used = parse_meminfo(
            self._read_text(self.proc_root / "meminfo")
        )
        net_up, net_down = parse_net_dev(
            self._read_text(self.proc_root / "net" / "dev")
        )
        disk_total, disk_avail = self._disk()
        return {
            "diskSpaceTotal": disk_total,
            "diskSpceAvailable": disk_avail,
            "netWorkTotalUp": net_up,
            "netWorkTotalDown": net_down,
            "cpuTemperater": self._cpu_temperature(),
            "memTotal": mem_total,
            "memUsed": mem_used,
            "cpuUsage": self._cpu_usage(),
        }

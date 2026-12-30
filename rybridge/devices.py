"""Device table, HID report-descriptor parsing and Linux hidraw discovery."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

DEV_TYPE_NORMAL = 0
DEV_TYPE_BOOT = 1
DEV_TYPE_VENDER = 2

BUS_BLUETOOTH = 0x0005

_TABLE_PATH = Path(__file__).with_name("devices.toml")


@dataclass
class DeviceInfo:
    path: str
    vid: int
    pid: int
    usage: int
    usage_page: int
    interface_number: int
    dev_type: int = DEV_TYPE_NORMAL
    dongle_common: bool = False
    ble: bool = False
    libusb_index: int | None = None
    name: str = ""
    bus: int = 0
    extra: dict = field(default_factory=dict)


def parse_report_descriptors(data: bytes) -> list[tuple[int, int]]:
    """Return ``(usage_page, usage)`` for every top-level application collection.

    The parser tracks global Usage Page (including Push/Pop) and local Usage
    items across the HID short/long item stream and records each top-level
    Collection item; it deliberately ignores report sizes and field details.
    """

    if not data:
        raise ValueError("empty report descriptor")
    collections: list[tuple[int, int]] = []
    i = 0
    usage_page = 0
    usage: int | None = None
    extended_usage_page: int | None = None
    depth = 0
    stack: list[int] = []
    n = len(data)
    while i < n:
        prefix = data[i]
        i += 1
        if prefix == 0xFE:  # long item
            if i + 2 > n:
                raise ValueError("truncated long item")
            size = data[i]
            i += 2 + size
            if i > n:
                raise ValueError("truncated long item data")
            continue
        size_code = prefix & 0x03
        size = 4 if size_code == 3 else size_code
        if i + size > n:
            raise ValueError("truncated report descriptor item")
        value = int.from_bytes(data[i : i + size], "little")
        i += size
        item_type = (prefix >> 2) & 0x03
        tag = (prefix >> 4) & 0x0F
        if item_type == 1:  # Global
            if tag == 0x0:  # Usage Page
                usage_page = value & 0xFFFF
            elif tag == 0xA:  # Push
                stack.append(usage_page)
            elif tag == 0xB:  # Pop
                if stack:
                    usage_page = stack.pop()
        elif item_type == 2:  # Local
            if tag == 0x0 and usage is None:  # Usage
                if size == 4:
                    extended_usage_page = (value >> 16) & 0xFFFF
                    usage = value & 0xFFFF
                else:
                    extended_usage_page = None
                    usage = value & 0xFFFF
        elif item_type == 0:  # Main
            if tag == 0xA:  # Collection
                if depth == 0 and usage is not None:
                    page = (
                        extended_usage_page
                        if extended_usage_page is not None
                        else usage_page
                    )
                    collections.append((page, usage))
                depth += 1
            elif tag == 0xC:  # End Collection
                depth = max(0, depth - 1)
            # Local items are cleared after every Main item.
            usage = None
            extended_usage_page = None
    if not collections:
        raise ValueError("no top-level collection in report descriptor")
    return collections


def parse_report_descriptor(data: bytes) -> tuple[int, int]:
    """Return ``(usage_page, usage)`` of the first top-level application collection."""

    return parse_report_descriptors(data)[0]


def parse_uevent(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            result[key.strip()] = value.strip()
    return result


def parse_hid_id(value: str) -> tuple[int, int, int]:
    parts = value.strip().split(":")
    if len(parts) != 3:
        raise ValueError(f"invalid HID_ID: {value!r}")
    return int(parts[0], 16), int(parts[1], 16), int(parts[2], 16)


def find_interface_number(sysdev_path: str | os.PathLike[str]) -> int:
    """Find the USB interface number from sysfs ancestors of a hidraw device."""

    path = Path(os.path.realpath(sysdev_path))
    candidates: Iterable[Path] = (path, *path.parents)
    for candidate in candidates:
        number_file = candidate / "bInterfaceNumber"
        try:
            text = number_file.read_text(encoding="ascii").strip()
        except OSError:
            continue
        if text:
            try:
                return int(text, 16)
            except ValueError:
                try:
                    return int(text, 10)
                except ValueError:
                    continue
    return -1


class DeviceTable:
    """The support/boot/vender tables extracted from the Windows bridge."""

    def __init__(self, path: str | os.PathLike[str] | None = None):
        with open(path or _TABLE_PATH, "rb") as fh:
            data = tomllib.load(fh)
        self.support: list[dict] = data.get("support", [])
        self.boot: list[dict] = data.get("boot", [])
        self.vender: list[dict] = data.get("vender", [])

    @staticmethod
    def _row_matches(
        row: dict,
        vid: int,
        pid: int,
        usage: int,
        usage_page: int,
        interface_number: int,
        *,
        ignore_interface_when_minus_one: bool = False,
    ) -> bool:
        if "vid" in row and row["vid"] != vid:
            return False
        if "pid" in row and row["pid"] != pid:
            return False
        if row.get("usage") != usage or row.get("usage_page") != usage_page:
            return False
        row_iface = row.get("interface_number", -1)
        if row_iface != interface_number:
            if not (ignore_interface_when_minus_one and row_iface == -1):
                return False
        return True

    def classify(
        self,
        vid: int,
        pid: int,
        usage: int,
        usage_page: int,
        interface_number: int,
        *,
        allow_ble: bool = False,
    ) -> DeviceInfo | None:
        base = {
            "path": "",
            "vid": vid,
            "pid": pid,
            "usage": usage,
            "usage_page": usage_page,
            "interface_number": interface_number,
        }
        # Vendor interfaces are matched first: one row is product-agnostic.
        for row in self.vender:
            if self._row_matches(row, vid, pid, usage, usage_page, interface_number):
                return DeviceInfo(**base, dev_type=DEV_TYPE_VENDER)
        for row in self.support:
            is_ble = bool(row.get("ble", False))
            if is_ble and not allow_ble:
                continue  # BLE rows are only matched for Bluetooth hidraw nodes
            if not self._row_matches(row, vid, pid, usage, usage_page, interface_number):
                continue
            return DeviceInfo(
                path="",
                vid=vid,
                pid=pid,
                usage=usage,
                usage_page=usage_page,
                interface_number=-1 if is_ble else interface_number,
                dev_type=DEV_TYPE_NORMAL,
                dongle_common=bool(row.get("dongle_common", False)),
                ble=is_ble,
                libusb_index=row.get("libusb_index"),
            )
        for row in self.boot:
            if self._row_matches(
                row,
                vid,
                pid,
                usage,
                usage_page,
                interface_number,
                ignore_interface_when_minus_one=True,
            ):
                return DeviceInfo(**base, dev_type=DEV_TYPE_BOOT)
        return None


def discover_hidraw(
    sysfs_root: str | os.PathLike[str] = "/sys/class/hidraw",
    dev_root: str | os.PathLike[str] = "/dev",
    table: DeviceTable | None = None,
) -> list[DeviceInfo]:
    """Enumerate supported USB HID interfaces via /sys/class/hidraw."""

    table = table or DeviceTable()
    root = Path(sysfs_root)
    dev_root_path = Path(dev_root)
    result: list[DeviceInfo] = []
    if not root.exists():
        return result
    try:
        entries = sorted(root.iterdir(), key=lambda p: _node_sort_key(p.name))
    except OSError:
        return result
    for entry in entries:
        if not entry.name.startswith("hidraw"):
            continue
        sysdev = entry / "device"
        try:
            uevent = parse_uevent((sysdev / "uevent").read_text(encoding="utf-8", errors="replace"))
            bus, vid, pid = parse_hid_id(uevent.get("HID_ID", ""))
            descriptor = (sysdev / "report_descriptor").read_bytes()
        except (OSError, ValueError):
            continue
        if bus == BUS_BLUETOOTH:
            try:
                collections = parse_report_descriptors(descriptor)
            except ValueError:
                continue
            info = None
            for usage_page, usage in collections:
                candidate = table.classify(
                    vid, pid, usage, usage_page, -1, allow_ble=True
                )
                if candidate is not None:
                    info = candidate
                    break
            if info is None:
                continue
        else:
            try:
                usage_page, usage = parse_report_descriptor(descriptor)
            except ValueError:
                continue
            interface_number = find_interface_number(sysdev)
            info = table.classify(vid, pid, usage, usage_page, interface_number)
            if info is None:
                continue
        info.path = str(dev_root_path / entry.name)
        info.name = uevent.get("HID_NAME", "")
        info.bus = bus
        result.append(info)
    return result


def _node_sort_key(name: str) -> tuple[int, int, str]:
    match = re.fullmatch(r"([A-Za-z_]+)(\d+)", name)
    if match:
        return (0, int(match.group(2)), name)
    return (1, 0, name)

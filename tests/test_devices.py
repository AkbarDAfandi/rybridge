import os
import tempfile
import unittest
from pathlib import Path

from rybridge import devices


DONGLE_DESCRIPTOR = bytes.fromhex("06ffff0902a10109021580257f95407508b102c0")
# Mouse collection (with nested Physical collection) followed by vendor 0xff55:0x0202.
BLE_MULTI_COLLECTION_DESCRIPTOR = bytes.fromhex(
    "05010902a1010901a100c0c0"
    "0655ff0a0202a10185069541750881029102c0"
)


def add_hidraw(
    root: Path,
    node: str,
    vid: int,
    pid: int,
    interface: int,
    descriptor: bytes,
    name: str = "Test HID",
    bus: int = 0x0003,
) -> Path:
    if bus == devices.BUS_BLUETOOTH:
        # UHID/HOGP devices have no USB bInterfaceNumber ancestor.
        hid_dir = root / "devices" / "virtual" / "misc" / "uhid" / node / "hidraw" / node
        hid_dir.mkdir(parents=True, exist_ok=True)
    else:
        # /sys/class/hidraw/hidrawN/device -> .../usb1/1-3/1-3:1.<iface>/hidraw/hidrawN
        iface_dir = root / "devices" / "pci0000:00" / "usb1" / "1-3" / f"1-3:1.{interface}"
        hid_dir = iface_dir / "hidraw" / node
        hid_dir.mkdir(parents=True, exist_ok=True)
        (iface_dir / "bInterfaceNumber").write_text(f"{interface:02x}\n", encoding="ascii")
    (hid_dir / "report_descriptor").write_bytes(descriptor)
    (hid_dir / "uevent").write_text(
        f"DRIVER=hid-generic\nHID_ID={bus:04X}:{vid:08X}:{pid:08X}\nHID_NAME={name}\n",
        encoding="utf-8",
    )
    link_dir = root / node
    link_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(hid_dir, link_dir / "device")
    return link_dir / "device"


class DescriptorTests(unittest.TestCase):
    def test_parses_vendor_top_level_collection(self):
        self.assertEqual(devices.parse_report_descriptor(DONGLE_DESCRIPTOR), (0xFFFF, 0x0002))

    def test_parses_boot_collection(self):
        desc = bytes.fromhex("0601ff0901a101c0")
        self.assertEqual(devices.parse_report_descriptor(desc), (0xFF01, 1))

    def test_extended_usage_sets_usage_page(self):
        # Usage Page (0xff00), Usage (0xff55:0x0202), Collection (Application)
        desc = bytes.fromhex("0600ff0b020255ffa101c0")
        self.assertEqual(devices.parse_report_descriptor(desc), (0xFF55, 0x0202))

    def test_parses_multiple_top_level_collections(self):
        self.assertEqual(
            devices.parse_report_descriptors(BLE_MULTI_COLLECTION_DESCRIPTOR),
            [(0x0001, 0x0002), (0xFF55, 0x0202)],
        )
        # Existing single-collection helper still returns the first collection.
        self.assertEqual(
            devices.parse_report_descriptor(BLE_MULTI_COLLECTION_DESCRIPTOR),
            (0x0001, 0x0002),
        )

    def test_invalid_descriptor_raises(self):
        with self.assertRaises(ValueError):
            devices.parse_report_descriptor(b"\x06\xff")
        with self.assertRaises(ValueError):
            devices.parse_report_descriptors(b"\x06\xff")


class TableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.table = devices.DeviceTable()

    def test_matches_real_dongle_row(self):
        info = self.table.classify(0x3151, 0x4027, 0x0002, 0xFFFF, 2)
        self.assertIsNotNone(info)
        self.assertEqual(info.dev_type, 0)
        self.assertTrue(info.dongle_common)
        self.assertFalse(info.ble)

    def test_matches_plain_support_row(self):
        info = self.table.classify(0x3151, 0x4017, 0x0002, 0xFFFF, 2)
        self.assertIsNotNone(info)
        self.assertTrue(info.dongle_common)

    def test_ble_rows_are_not_matched_through_hidraw(self):
        self.assertIsNone(self.table.classify(0x3151, 0x4028, 0x0202, 0xFF55, -1))

    def test_ble_rows_match_only_when_allow_ble_is_true(self):
        info = self.table.classify(
            0x3151, 0x4028, 0x0202, 0xFF55, -1, allow_ble=True
        )
        self.assertIsNotNone(info)
        self.assertTrue(info.ble)
        self.assertEqual(info.dev_type, 0)
        self.assertFalse(info.dongle_common)
        self.assertEqual(info.interface_number, -1)

    def test_matches_boot_row(self):
        info = self.table.classify(0x3151, 0x4001, 0x0001, 0xFF01, -1)
        self.assertIsNotNone(info)
        self.assertEqual(info.dev_type, 1)
        self.assertFalse(info.dongle_common)

    def test_matches_vender_row(self):
        info = self.table.classify(0x3151, 0x4017, 0x0001, 0xFFFE, 1)
        self.assertIsNotNone(info)
        self.assertEqual(info.dev_type, 2)

    def test_interface_must_match(self):
        self.assertIsNone(self.table.classify(0x3151, 0x4027, 0x0002, 0xFFFF, 0))


class DiscoveryTests(unittest.TestCase):
    def test_discovers_supported_hidraw_node_and_ignores_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            add_hidraw(root, "hidraw0", 0x04F3, 0x30A0, 0, bytes.fromhex("0601ff0901a101c0"), "Touchpad")
            add_hidraw(root, "hidraw4", 0x3151, 0x4027, 2, DONGLE_DESCRIPTOR, "ROYUAN 2.4G Wireless Mouse")
            found = devices.discover_hidraw(root, dev_root=root / "dev")
            self.assertEqual(len(found), 1)
            info = found[0]
            self.assertEqual(info.path, str(root / "dev" / "hidraw4"))
            self.assertEqual((info.vid, info.pid), (0x3151, 0x4027))
            self.assertEqual((info.usage_page, info.usage), (0xFFFF, 2))
            self.assertEqual(info.interface_number, 2)
            self.assertTrue(info.dongle_common)
            self.assertEqual(info.name, "ROYUAN 2.4G Wireless Mouse")
            self.assertEqual(info.dev_type, 0)

    def test_hex_interface_number_larger_than_nine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            link = add_hidraw(root, "hidraw1", 0x3151, 0x4027, 10, DONGLE_DESCRIPTOR)
            self.assertEqual(devices.find_interface_number(link), 10)

    def test_vender_and_boot_nodes_get_correct_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            add_hidraw(root, "hidraw1", 0x3151, 0x4017, 1, bytes.fromhex("06feff0901a101c0"))
            add_hidraw(root, "hidraw2", 0x3151, 0x4001, 0, bytes.fromhex("0601ff0901a101c0"))
            found = {Path(i.path).name: i for i in devices.discover_hidraw(root, dev_root=root / "dev")}
            self.assertEqual(found["hidraw1"].dev_type, 2)
            self.assertEqual(found["hidraw2"].dev_type, 1)

    def test_discovers_bluetooth_vendor_collection_and_ignores_usb_ble_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # USB bus with the same VID/PID/collection must stay unmatched.
            add_hidraw(
                root,
                "hidraw0",
                0x3151,
                0x4028,
                0,
                bytes.fromhex("0655ff0a0202a101c0"),
                "USB Fake BLE",
                bus=0x0003,
            )
            # Bluetooth bus with malformed descriptor is skipped fail-soft.
            add_hidraw(
                root,
                "hidraw1",
                0x3151,
                0x4028,
                -1,
                b"\x06\xff",
                "Broken BLE",
                bus=devices.BUS_BLUETOOTH,
            )
            # Bluetooth bus with mouse collection first and vendor 0xff55:0x0202 second.
            add_hidraw(
                root,
                "hidraw5",
                0x3151,
                0x4028,
                -1,
                BLE_MULTI_COLLECTION_DESCRIPTOR,
                "GOZO E Mouse",
                bus=devices.BUS_BLUETOOTH,
            )
            found = devices.discover_hidraw(root, dev_root=root / "dev")
            self.assertEqual(len(found), 1)
            info = found[0]
            self.assertEqual(info.path, str(root / "dev" / "hidraw5"))
            self.assertTrue(info.ble)
            self.assertEqual(info.bus, 5)
            self.assertEqual((info.vid, info.pid), (0x3151, 0x4028))
            self.assertEqual((info.usage_page, info.usage), (0xFF55, 0x0202))
            self.assertEqual(info.interface_number, -1)
            self.assertEqual(info.name, "GOZO E Mouse")


if __name__ == "__main__":
    unittest.main()

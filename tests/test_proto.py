import struct
import unittest

from rybridge import proto


class ProtoTests(unittest.TestCase):
    def test_version_round_trip(self):
        wire = proto.encode("Version", {"baseversion": "222", "timestamp": "1766130363329"})
        self.assertEqual(
            wire,
            b"\x0a\x03" + b"222" + b"\x12\x0d" + b"1766130363329",
        )
        self.assertEqual(
            proto.decode("Version", wire),
            {"baseversion": "222", "timestamp": "1766130363329"},
        )

    def test_proto3_default_scalars_are_omitted(self):
        wire = proto.encode(
            "Device",
            {
                "devtype": 0,
                "is24": False,
                "path": "",
                "id": 0,
                "battery": 0,
                "isonline": False,
                "vid": 0,
                "pid": 0,
            },
        )
        self.assertEqual(wire, b"")

    def test_negative_int32_uses_ten_byte_varint(self):
        wire = proto.encode("Device", {"id": -5, "path": "/dev/hidraw4"})
        self.assertIn(b"\x20" + b"\xfb" + b"\xff" * 8 + b"\x01", wire)
        self.assertEqual(proto.decode("Device", wire)["id"], -5)

    def test_uint32_high_bit_round_trip(self):
        wire = proto.encode("DangleCommon", {"keyboardId": 0x800008E8})
        self.assertEqual(proto.decode("DangleCommon", wire)["keyboardId"], 0x800008E8)

    def test_repeated_nested_oneof_preserves_empty_presence(self):
        msg = {
            "devlistList": [
                {
                    "danglecommondev": {
                        "keyboard": {"empty": {}},
                        "mouse": {"status": {"battery": 82, "isOnline": True}},
                        "path": "/dev/hidraw4",
                        "mouseId": 0x800008E8,
                        "vid": 0x3151,
                        "pid": 0x4027,
                    }
                },
                {
                    "dev": {
                        "is24": True,
                        "path": "/dev/hidraw9",
                        "id": 2280,
                        "battery": 55,
                        "isonline": True,
                        "vid": 0x3151,
                        "pid": 0x4026,
                    }
                },
            ],
            "type": 1,
        }
        wire = proto.encode("DeviceList", msg)
        decoded = proto.decode("DeviceList", wire)
        self.assertEqual(decoded, msg)
        # Empty nested messages must still be encoded (length-delimited zero bytes).
        first = decoded["devlistList"][0]["danglecommondev"]
        self.assertEqual(first["keyboard"], {"empty": {}})

    def test_system_info_float_and_uint64(self):
        msg = {
            "diskSpaceTotal": 2**40 + 7,
            "diskSpceAvailable": 2**39,
            "netWorkTotalUp": 123456789,
            "netWorkTotalDown": 987654321,
            "cpuTemperater": 42.5,
            "memTotal": 16 * 1024**3,
            "memUsed": 8 * 1024**3,
            "cpuUsage": 12.25,
        }
        wire = proto.encode("SystemInfo", msg)
        # field 5 (CPU temperature) is fixed32 little endian, tag 0x2d.
        self.assertIn(b"\x2d" + struct.pack("<f", 42.5), wire)
        decoded = proto.decode("SystemInfo", wire)
        self.assertEqual(decoded["cpuTemperater"], 42.5)
        self.assertEqual(decoded["cpuUsage"], 12.25)
        for key in ("diskSpaceTotal", "diskSpceAvailable", "netWorkTotalUp", "netWorkTotalDown", "memTotal", "memUsed"):
            self.assertEqual(decoded[key], msg[key])

    def test_repeated_bytes_keep_empty_elements(self):
        wire = proto.encode("AllList", {"data": [b"", b'"hello"']})
        self.assertEqual(wire, b"\x0a\x00\x0a\x07" + b'"hello"')
        self.assertEqual(proto.decode("AllList", wire), {"data": [b"", b'"hello"']})

    def test_unknown_fields_are_skipped(self):
        wire = proto.encode("ResSend", {"err": "oops"})
        wire += b"\x98\x06\x96\x01"  # field 99, varint 150
        wire += b"\xa2\x06\x03abc"  # field 100, length-delimited
        self.assertEqual(proto.decode("ResSend", wire), {"err": "oops"})

    def test_truncated_message_raises(self):
        with self.assertRaises(proto.ProtoError):
            proto.decode("Version", b"\x0a\x05abc")


if __name__ == "__main__":
    unittest.main()

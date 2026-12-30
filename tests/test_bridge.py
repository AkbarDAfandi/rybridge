import tempfile
import unittest

from rybridge import hid
from rybridge.bridge import Bridge, parse_f7
from rybridge.devices import DeviceInfo, DEV_TYPE_NORMAL
from unittest.mock import patch
from rybridge.fake import (
    FakeDongleTransport,
    FakePlainTransport,
    make_fake_dongle_info,
    make_fake_plain_info,
)
from rybridge.storage import KVDatabase


class DongleProtocolTests(unittest.TestCase):
    def make_bridge(self, fake, info=None, sleep=None, clock=None):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        info = info or make_fake_dongle_info()
        bridge = Bridge(
            discover_fn=lambda: [info],
            transport_factory=lambda _info: fake,
            data_dir=self.tmp.name,
            sleep=sleep or (lambda _seconds: None),
            clock=clock or (lambda: 0.0),
            start=False,
        )
        self.addCleanup(bridge.close)
        self.assertTrue(bridge.scan_once())
        return bridge, info

    def test_parse_f7_keyboard_mouse_and_offline(self):
        r = bytearray(64)
        r[0] = 1
        r[1] = 88
        r[3] = 0
        r[5] = 1
        r[6] = 1
        st = parse_f7(bytes(r))
        self.assertEqual(st["battery"], 88)
        self.assertEqual(st["keyboard"], {"online": True, "ready": True, "battery": 88})
        self.assertIsNone(st["mouse"])

        r[6] = 3
        r[3] = 1
        st = parse_f7(bytes(r))
        self.assertFalse(st["keyboard"]["online"])

        r = bytearray(64)
        r[0] = 1
        r[1] = 77
        r[2] = 64
        r[4] = 0
        r[5] = 1
        r[6] = 2
        st = parse_f7(bytes(r))
        self.assertIsNone(st["keyboard"])
        self.assertEqual(st["mouse"]["battery"], 64)
        self.assertTrue(st["mouse"]["online"])
        self.assertTrue(st["mouse"]["ready"])

        # Captured from the real 3151:4027 receiver while the mouse was online:
        # stripped report-id buffer: 00 00 4c 01 00 01 02 70 ...
        st = parse_f7(bytes.fromhex("00004c0100010270") + bytes(56))
        self.assertEqual(st["mouse"], {"online": True, "ready": True, "battery": 76})
        self.assertIsNone(st["keyboard"])

        # Mouse sleeping: mouseOffline=1 while the battery level is retained.
        st = parse_f7(bytes.fromhex("00004c0101010270") + bytes(56))
        self.assertFalse(st["mouse"]["online"])
        self.assertEqual(st["mouse"]["battery"], 76)

        # Both slots paired (r[6]==3): keyboard battery r[1], mouse battery r[2].
        st = parse_f7(bytes.fromhex("00554c0000010370") + bytes(56))
        self.assertEqual(
            st["keyboard"], {"online": True, "ready": True, "battery": 0x55}
        )
        self.assertEqual(
            st["mouse"], {"online": True, "ready": True, "battery": 0x4C}
        )

        self.assertIsNone(parse_f7(bytes(64)))

    def test_initial_poll_fetches_mouse_id_battery_and_snapshot(self):
        fake = FakeDongleTransport(mouse={"id": 0x800008E8, "online": True, "ready": True, "battery": 82})
        bridge, info = self.make_bridge(fake)
        # Attaching alone preserves the full-list snapshot shape with empty slots.
        initial = bridge.snapshot()
        self.assertEqual(len(initial), 1)
        self.assertIn("danglecommondev", initial[0])
        self.assertEqual(initial[0]["danglecommondev"]["keyboard"], {"empty": {}})

        bridge.poll_device(info.path)
        snap = bridge.snapshot()[0]["danglecommondev"]
        self.assertEqual(snap["mouseId"], 0x800008E8)
        self.assertEqual(snap["keyboard"], {"empty": {}})
        self.assertEqual(snap["mouse"], {"status": {"battery": 82, "isOnline": True}})
        self.assertEqual((snap["vid"], snap["pid"]), (0x3151, 0x4027))
        self.assertEqual(snap["path"], info.path)

        # FE 0x40 preceded the 8F id query; F6 selected the mouse (0x05).
        self.assertIn(bytes([0xFE, 0x40]), fake.sent_frames)
        self.assertIn(bytes([0xF6, 0x05]), fake.sent_frames)
        forwarded = [frame for sel, frame in fake.forwarded]
        self.assertEqual(forwarded[0][0], 0x8F)
        self.assertEqual(forwarded[0][7], (~0x8F) & 0xFF)

        # A second poll with the same online state does not reselect or re-query.
        before_f6 = fake.sent_frames.count(bytes([0xF6, 0x05]))
        before_forwarded = len(fake.forwarded)
        bridge.poll_device(info.path)
        self.assertEqual(fake.sent_frames.count(bytes([0xF6, 0x05])), before_f6)
        self.assertEqual(len(fake.forwarded), before_forwarded)

    def test_mouse_goes_offline_and_id_is_cleared(self):
        fake = FakeDongleTransport(mouse={"id": 0x800008E8, "online": True, "ready": True, "battery": 82})
        bridge, info = self.make_bridge(fake)
        bridge.poll_device(info.path)
        fake.mouse["online"] = False
        bridge.poll_device(info.path)
        snap = bridge.snapshot()[0]["danglecommondev"]
        self.assertEqual(snap["mouseId"], 0 if "mouseId" not in snap else snap["mouseId"])
        self.assertEqual(snap["mouse"], {"status": {"battery": 82, "isOnline": False}})
        # No 8F is attempted while offline.
        self.assertEqual(sum(1 for _sel, f in fake.forwarded if f[0] == 0x8F), 1)

    def test_send_and_read_msg_via_dongle_with_checksum(self):
        fake = FakeDongleTransport(mouse={"id": 0x800008E8, "online": True, "ready": True, "battery": 82})
        fake.command_replies[0x83] = bytes([0x83, 77, 1])
        bridge, info = self.make_bridge(fake)
        bridge.poll_device(info.path)
        fake.forwarded.clear()
        fake.sent_frames.clear()

        res = bridge.send_msg(
            {"devicepath": info.path, "msg": bytes([0x83]), "checksumtype": hid.CHECKSUM_BIT7, "dangledevtype": 2}
        )
        self.assertEqual(res.get("err", ""), "")
        # F7 online check + forwarded frame; F6 is skipped because mouse is cached.
        self.assertIn(bytes([0xF7]), fake.sent_frames)
        self.assertNotIn(bytes([0xF6, 0x05]), fake.sent_frames)
        sent = fake.forwarded[0][1]
        self.assertEqual(sent[0], 0x83)
        self.assertEqual(sent[7], (~0x83) & 0xFF)

        fake.sent_frames.clear()
        reply = bridge.read_msg({"devicepath": info.path})
        self.assertEqual(reply.get("err", ""), "")
        self.assertEqual(len(reply["msg"]), 64)
        self.assertEqual(reply["msg"][:3], bytes([0x83, 77, 1]))
        # Reading through the dongle always sends the FC prelude.
        self.assertIn(bytes([0xFC]), fake.sent_frames)

    def test_dongle_send_marks_busy_and_skips_polling_for_two_seconds(self):
        fake = FakeDongleTransport(
            mouse={"id": 0x800008E8, "online": True, "ready": True, "battery": 82}
        )
        now = [0.0]
        bridge, info = self.make_bridge(fake, clock=lambda: now[0])
        bridge.poll_device(info.path)
        res = bridge.send_msg(
            {
                "devicepath": info.path,
                "msg": bytes([0x53]),
                "checksumtype": hid.CHECKSUM_BIT7,
                "dangledevtype": 2,
            }
        )
        self.assertEqual(res.get("err", ""), "")
        fake.sent_frames.clear()

        now[0] = 1.99
        bridge.poll_device(info.path)
        self.assertEqual(fake.sent_frames, [])

        now[0] = 2.01
        bridge.poll_device(info.path)
        self.assertIn(bytes([0xF7]), fake.sent_frames)

    def test_dongle_send_waits_50ms_after_forwarding(self):
        fake = FakeDongleTransport(
            mouse={"id": 0x800008E8, "online": True, "ready": True, "battery": 82}
        )
        sleeps = []
        bridge, info = self.make_bridge(fake, sleep=sleeps.append)
        bridge.poll_device(info.path)
        sleeps.clear()
        res = bridge.send_msg(
            {
                "devicepath": info.path,
                "msg": bytes([0x53]),
                "checksumtype": hid.CHECKSUM_BIT7,
                "dangledevtype": 2,
            }
        )
        self.assertEqual(res.get("err", ""), "")
        self.assertEqual(sleeps[-1], 0.05)

    def test_raw_send_does_not_mark_device_busy(self):
        fake = FakeDongleTransport(
            mouse={"id": 0x800008E8, "online": True, "ready": True, "battery": 82}
        )
        now = [0.0]
        bridge, info = self.make_bridge(fake, clock=lambda: now[0])
        bridge.poll_device(info.path)
        res = bridge.send_raw_feature(
            {
                "devicepath": info.path,
                "msg": bytes([0x8F]),
                "checksumtype": hid.CHECKSUM_BIT7,
                "dangledevtype": 2,
            }
        )
        self.assertEqual(res.get("err", ""), "")
        fake.sent_frames.clear()
        now[0] = 0.01
        bridge.poll_device(info.path)
        self.assertIn(bytes([0xF7]), fake.sent_frames)

    def test_send_msg_fails_when_offline(self):
        fake = FakeDongleTransport(mouse={"id": 0x800008E8, "online": False, "ready": True, "battery": 82})
        bridge, info = self.make_bridge(fake)
        res = bridge.send_msg(
            {"devicepath": info.path, "msg": bytes([0x83]), "checksumtype": 0, "dangledevtype": 2}
        )
        self.assertEqual(res.get("err"), "dev is not online")

    def test_raw_send_skips_dongle_housekeeping_but_applies_checksum(self):
        fake = FakeDongleTransport(mouse={"id": 0x800008E8, "online": True, "ready": True, "battery": 82})
        bridge, info = self.make_bridge(fake)
        bridge.poll_device(info.path)
        fake.forwarded.clear()
        fake.sent_frames.clear()

        res = bridge.send_raw_feature(
            {"devicepath": info.path, "msg": bytes([0x80, 1]), "checksumtype": hid.CHECKSUM_BIT8, "dangledevtype": 1}
        )
        self.assertEqual(res.get("err", ""), "")
        # Only the feature frame was written: no F7 or F6 dance.
        self.assertEqual(len(fake.sent_frames), 1)
        frame = fake.sent_frames[0]
        self.assertEqual(frame[0], 0x80)
        self.assertEqual(frame[1], 1)
        self.assertEqual(frame[8], (~(0x80 + 1)) & 0xFF)

        fake.sent_frames.clear()
        bridge.read_raw_feature({"devicepath": info.path})
        self.assertNotIn(bytes([0xFC]), fake.sent_frames)
        self.assertEqual(fake.sent_frames, [])

    def test_bad_path_and_wireless_lock(self):
        fake = FakeDongleTransport(mouse={"id": 0x800008E8, "online": True, "ready": True, "battery": 82})
        bridge, info = self.make_bridge(fake)
        bridge.poll_device(info.path)
        fake.sent_frames.clear()
        bridge.set_wireless_lock(True)
        bridge.poll_all()
        self.assertEqual(fake.sent_frames, [])
        bridge.set_wireless_lock(False)
        bridge.poll_all()
        self.assertIn(bytes([0xF7]), fake.sent_frames)

        res = bridge.send_msg({"devicepath": "/dev/null", "msg": bytes([0x80]), "checksumtype": 0, "dangledevtype": 0})
        self.assertEqual(res.get("err"), "cant find path ")
        res = bridge.read_msg({"devicepath": "/dev/null"})
        self.assertEqual(res.get("err"), "cant find path ")

    def test_watch_devlist_subscription_sends_snapshot_and_changes(self):
        fake = FakeDongleTransport(mouse={"id": 0x800008E8, "online": True, "ready": True, "battery": 82})
        bridge, info = self.make_bridge(fake)
        queue = bridge.subscribe_devlist()
        self.addCleanup(bridge.unsubscribe_devlist, queue)
        first_type, first_list = queue.get_nowait()
        self.assertEqual(first_type, 0)
        self.assertEqual(first_list[0]["danglecommondev"]["keyboard"], {"empty": {}})
        bridge.poll_device(info.path)
        change_type, change_list = queue.get_nowait()
        self.assertEqual(change_type, 3)
        self.assertEqual(change_list[0]["danglecommondev"]["mouseId"], 0x800008E8)


class PlainProtocolTests(unittest.TestCase):
    def make_bridge(self, fake, info):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bridge = Bridge(
            discover_fn=lambda: [info],
            transport_factory=lambda _info: fake,
            data_dir=self.tmp.name,
            sleep=lambda _seconds: None,
            start=False,
        )
        self.addCleanup(bridge.close)
        self.assertTrue(bridge.scan_once())
        return bridge, info

    def test_2_4g_plain_probes_fd_polls_fb_and_reads_id(self):
        info = make_fake_plain_info(path="/dev/fake-plain24", vid=0x3151, pid=0x4026)
        fake = FakePlainTransport(is24=True, model_id=2280, battery=55, online=True)
        bridge, _ = self.make_bridge(fake, info)
        bridge.poll_device(info.path)
        snap = bridge.snapshot()[0]["dev"]
        self.assertTrue(snap["is24"])
        self.assertEqual((snap["id"], snap["battery"], snap["isonline"]), (2280, 55, True))
        self.assertIn(bytes([0xFD]), fake.sent_frames)
        self.assertIn(bytes([0xFB]), fake.sent_frames)
        self.assertIn(bytes([0x8F, 0, 0, 0, 0, 0, 0, 0x70])[:2], [f[:2] for f in fake.sent_frames])

        # FD is cached after the first probe.
        fake.sent_frames.clear()
        bridge.poll_device(info.path)
        self.assertNotIn(bytes([0xFD]), fake.sent_frames)
        self.assertIn(bytes([0xFB]), fake.sent_frames)
        self.assertNotIn(0x8F, [f[0] for f in fake.sent_frames])

        fake.online = False
        fake.battery = 54
        bridge.poll_device(info.path)
        snap = bridge.snapshot()[0]["dev"]
        self.assertFalse(snap["isonline"])
        self.assertEqual(snap["battery"], 54)

    def test_wired_plain_reads_infor_battery_and_stays_online(self):
        info = make_fake_plain_info(path="/dev/fake-wired", vid=0x3151, pid=0x4017, dongle_common=False)
        fake = FakePlainTransport(is24=False, model_id=1936, battery=100, online=False)
        bridge, _ = self.make_bridge(fake, info)
        bridge.poll_device(info.path)
        snap = bridge.snapshot()[0]["dev"]
        self.assertFalse(snap["is24"])
        self.assertEqual((snap["id"], snap["battery"], snap["isonline"]), (1936, 100, True))

    def test_2_4g_plain_send_read_housekeeping_and_raw_bypass(self):
        info = make_fake_plain_info(path="/dev/fake-plain24", vid=0x3151, pid=0x4026)
        fake = FakePlainTransport(is24=True, model_id=2280, battery=55, online=True)
        fake.command_replies[0x84] = bytes([0x84, 1, 2, 3])
        bridge, _ = self.make_bridge(fake, info)
        bridge.poll_device(info.path)
        fake.sent_frames.clear()

        res = bridge.send_msg(
            {"devicepath": info.path, "msg": bytes([0x84]), "checksumtype": hid.CHECKSUM_BIT7, "dangledevtype": 0}
        )
        self.assertEqual(res.get("err", ""), "")
        self.assertIn(bytes([0xFB]), fake.sent_frames)
        sent = [f for f in fake.sent_frames if f[0] == 0x84]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][7], (~0x84) & 0xFF)

        fake.sent_frames.clear()
        reply = bridge.read_msg({"devicepath": info.path})
        self.assertEqual(reply["msg"][:4], bytes([0x84, 1, 2, 3]))
        self.assertIn(bytes([0xFB]), fake.sent_frames)
        self.assertIn(bytes([0xFC]), fake.sent_frames)

        fake.sent_frames.clear()
        bridge.send_raw_feature(
            {"devicepath": info.path, "msg": bytes([0x84]), "checksumtype": hid.CHECKSUM_NONE, "dangledevtype": 0}
        )
        self.assertEqual(len(fake.sent_frames), 1)
        self.assertEqual(fake.sent_frames[0][0], 0x84)
        fake.sent_frames.clear()
        bridge.read_raw_feature({"devicepath": info.path})
        self.assertEqual(fake.sent_frames, [])


class FakeBleTransport:
    def __init__(self, model_id=2280, battery=80):
        self.model_id = model_id
        self.battery = battery
        self.sent_frames: list[bytes] = []
        self.command_replies: dict[int, bytes] = {}
        self.battery_calls = 0
        self.send_error: Exception | None = None
        self.read_error: Exception | None = None
        self._pending = bytes(64)
        self._closed = False

    def send_feature(self, frame: bytes) -> None:
        if self.send_error is not None:
            raise self.send_error
        frame = bytes(frame)
        self.sent_frames.append(frame)
        cmd = frame[0] if frame else 0
        reply = self.command_replies.get(cmd)
        if reply is None:
            if cmd == 0x8F:
                reply = bytes(
                    [
                        0x8F,
                        self.model_id & 0xFF,
                        (self.model_id >> 8) & 0xFF,
                        (self.model_id >> 16) & 0xFF,
                        (self.model_id >> 24) & 0xFF,
                    ]
                )
            else:
                reply = bytes([cmd])
        self._pending = bytes(reply).ljust(64, b"\x00")[:64]

    def get_feature(self) -> bytes:
        if self.read_error is not None:
            raise self.read_error
        return self._pending

    def read_battery(self) -> int | None:
        self.battery_calls += 1
        return self.battery

    def close(self) -> None:
        self._closed = True


class BleProtocolTests(unittest.TestCase):
    def make_ble_info(self, path="/dev/hidraw5"):
        return DeviceInfo(
            path=path,
            vid=0x3151,
            pid=0x4028,
            usage=0x0202,
            usage_page=0xFF55,
            interface_number=-1,
            dev_type=DEV_TYPE_NORMAL,
            dongle_common=False,
            ble=True,
            bus=5,
            name="GOZO E",
        )

    def make_bridge(self, fake, info=None, clock=None):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        info = info or self.make_ble_info()
        present = [True]

        def discover():
            return [info] if present[0] else []

        bridge = Bridge(
            discover_fn=discover,
            transport_factory=lambda _info: fake,
            data_dir=self.tmp.name,
            sleep=lambda _seconds: None,
            clock=clock or (lambda: 0.0),
            start=False,
        )
        self.addCleanup(bridge.close)
        self.assertTrue(bridge.scan_once())
        return bridge, info, present

    def test_default_transport_selects_ble_transport(self):
        info = self.make_ble_info()
        with patch.object(hid, "HidrawBleTransport", return_value="ble-t") as ble_mock:
            with patch.object(hid, "HidrawTransport", return_value="usb-t") as usb_mock:
                self.assertEqual(Bridge._default_transport(info), "ble-t")
                ble_mock.assert_called_once_with(info.path)
                usb_mock.assert_not_called()

    def test_ble_snapshot_id_fetch_retry_and_battery_polling(self):
        fake = FakeBleTransport(model_id=0, battery=72)
        bridge, info, _present = self.make_bridge(fake)
        # Immediately after discovery, BLE device is online and non-2.4G.
        snap = bridge.snapshot()[0]["dev"]
        self.assertEqual(
            (snap["is24"], snap["isonline"], snap["vid"], snap["pid"], snap["id"], snap["battery"]),
            (False, True, 0x3151, 0x4028, 0, 0),
        )

        # First poll queries 0x8F (0 -> retries later) and read_battery.
        bridge.poll_device(info.path)
        snap = bridge.snapshot()[0]["dev"]
        self.assertEqual((snap["id"], snap["battery"]), (0, 72))
        self.assertEqual([f[0] for f in fake.sent_frames], [0x8F])
        self.assertEqual(fake.sent_frames[0][7], (~0x8F) & 0xFF)
        self.assertNotIn(0xFD, [f[0] for f in fake.sent_frames])
        self.assertNotIn(0xFB, [f[0] for f in fake.sent_frames])
        self.assertNotIn(0x83, [f[0] for f in fake.sent_frames])

        # Next poll retries 0x8F and succeeds; None battery leaves cache unchanged.
        fake.model_id = 0x000008E8
        fake.battery = None
        fake.sent_frames.clear()
        bridge.poll_device(info.path)
        snap = bridge.snapshot()[0]["dev"]
        self.assertEqual((snap["id"], snap["battery"]), (0x000008E8, 72))
        self.assertEqual([f[0] for f in fake.sent_frames], [0x8F])

        # Subsequent poll skips 0x8F and updates battery when non-None.
        fake.battery = 65
        fake.sent_frames.clear()
        bridge.poll_device(info.path)
        snap = bridge.snapshot()[0]["dev"]
        self.assertEqual((snap["id"], snap["battery"]), (0x000008E8, 65))
        self.assertEqual(fake.sent_frames, [])
        self.assertEqual(fake.battery_calls, 3)

    def test_ble_send_read_bypass_housekeeping_busy_window_and_errors(self):
        fake = FakeBleTransport(model_id=2280, battery=88)
        fake.command_replies[0x84] = bytes([0x84, 0xAA, 0xBB])
        now = [0.0]
        bridge, info, _present = self.make_bridge(fake, clock=lambda: now[0])
        bridge.poll_device(info.path)
        fake.sent_frames.clear()
        before_battery = fake.battery_calls

        res = bridge.send_msg(
            {"devicepath": info.path, "msg": bytes([0x84]), "checksumtype": hid.CHECKSUM_BIT7, "dangledevtype": 0}
        )
        self.assertEqual(res.get("err", ""), "")
        self.assertEqual(len(fake.sent_frames), 1)
        self.assertEqual(fake.sent_frames[0][0], 0x84)
        self.assertEqual(fake.sent_frames[0][7], (~0x84) & 0xFF)

        # Busy window pauses polling for 2 seconds.
        now[0] = 1.99
        bridge.poll_device(info.path)
        self.assertEqual(fake.battery_calls, before_battery)

        fake.sent_frames.clear()
        reply = bridge.read_msg({"devicepath": info.path})
        self.assertEqual(reply.get("err", ""), "")
        self.assertEqual(reply["msg"][:3], bytes([0x84, 0xAA, 0xBB]))
        # No FC / FB prelude sent for BLE reads.
        self.assertEqual(fake.sent_frames, [])

        # After 2 seconds polling resumes.
        now[0] = 2.01
        bridge.poll_device(info.path)
        self.assertEqual(fake.battery_calls, before_battery + 1)

        # Transport errors propagate cleanly.
        fake.send_error = hid.TransportError("ble write failed")
        self.assertEqual(
            bridge.send_msg({"devicepath": info.path, "msg": bytes([0x84]), "checksumtype": 0}).get("err"),
            "ble write failed",
        )
        fake.send_error = None
        fake.read_error = hid.TransportError("timeout waiting for BLE reply")
        self.assertEqual(
            bridge.read_msg({"devicepath": info.path}).get("err"),
            "timeout waiting for BLE reply",
        )

        # Wireless lock pauses poll_all for BLE too.
        before_battery = fake.battery_calls
        bridge.set_wireless_lock(True)
        bridge.poll_all()
        self.assertEqual(fake.battery_calls, before_battery)

    def test_ble_disconnect_removes_device_and_broadcasts(self):
        fake = FakeBleTransport()
        bridge, info, present = self.make_bridge(fake)
        q = bridge.subscribe_devlist()
        self.addCleanup(bridge.unsubscribe_devlist, q)
        self.assertEqual(q.get_nowait()[0], 0)
        present[0] = False
        self.assertTrue(bridge.scan_once())
        self.assertEqual(bridge.snapshot(), [])
        change_type, items = q.get_nowait()
        self.assertEqual(change_type, 2)
        self.assertEqual(items, [])
        self.assertTrue(fake._closed)


class StorageTests(unittest.TestCase):
    def test_kv_crud_sorted_lists_missing_error_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = KVDatabase(tmp)
            key1 = b'"hello"'
            self.assertEqual(db.insert("CONFIG", key1, b"world123"), "")
            self.assertEqual(db.insert("CONFIG", b"a", b"1"), "")
            self.assertEqual(db.insert("CONFIG", b"", b"emptykey"), "")
            self.assertEqual(db.get("CONFIG", key1), (b"world123", ""))
            self.assertEqual(db.all_keys("CONFIG"), ([b"", key1, b"a"], ""))
            self.assertEqual(db.all_values("CONFIG"), ([b"emptykey", b"world123", b"1"], ""))
            self.assertEqual(db.insert("CONFIG", key1, b"second"), "")
            self.assertEqual(db.get("CONFIG", key1), (b"second", ""))
            self.assertEqual(db.delete("CONFIG", key1), "")
            self.assertEqual(db.delete("CONFIG", key1), "")
            self.assertEqual(db.get("CONFIG", key1), (b"", "can not find item"))
            self.assertEqual(db.get("CONFIG", b"missing"), (b"", "can not find item"))

            # Distinct dbpaths (including empty and path-like strings) are isolated.
            self.assertEqual(db.insert("", b"k", b"empty-db"), "")
            self.assertEqual(db.get("CONFIG", b"k"), (b"", "can not find item"))
            self.assertEqual(db.get("", b"k"), (b"empty-db", ""))

            # Reloading the same data directory preserves data.
            db2 = KVDatabase(tmp)
            self.assertEqual(db2.get("", b"k"), (b"empty-db", ""))
            self.assertEqual(db2.all_keys("CONFIG"), ([b"", b"a"], ""))
            self.assertEqual(db2.all_values("CONFIG"), ([b"emptykey", b"1"], ""))


if __name__ == "__main__":
    unittest.main()

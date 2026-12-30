import os
import select
import socket
import unittest

from rybridge import hid


class FrameTests(unittest.TestCase):
    def test_pads_to_64_and_leaves_tail_zero(self):
        frame = hid.build_frame(bytes([0x80, 0x01]), hid.CHECKSUM_NONE)
        self.assertEqual(len(frame), 64)
        self.assertEqual(frame[:2], bytes([0x80, 0x01]))
        self.assertEqual(frame[2:], bytes(62))

    def test_bit7_checksum(self):
        msg = bytes([0x80, 1, 2, 3, 4, 5, 6])
        frame = hid.build_frame(msg, hid.CHECKSUM_BIT7)
        self.assertEqual(frame[7], (~sum(msg)) & 0xFF)
        frame = hid.build_frame(bytes([0x83]), hid.CHECKSUM_BIT7)
        self.assertEqual(frame[7], (~0x83) & 0xFF)
        self.assertEqual(frame[0], 0x83)

    def test_bit8_checksum_includes_byte7(self):
        msg = bytes([0x83, 0, 0, 0, 0, 0, 0, 0x7C])
        frame = hid.build_frame(msg, hid.CHECKSUM_BIT8)
        self.assertEqual(frame[8], (~sum(msg[:8])) & 0xFF)

    def test_none_checksum(self):
        msg = bytes([0xF7])
        frame = hid.build_frame(msg, hid.CHECKSUM_NONE)
        self.assertEqual(frame, msg + bytes(63))

    def test_ble_checksum_is_shifted_by_report_id_byte(self):
        # The BLE buffer carries a leading report-id byte at index 0, so the
        # checksum covers buf[1..] rather than buf[0..].
        msg = bytes([0x00, 0x83, 1, 2])
        frame = hid.build_frame(msg, hid.CHECKSUM_BIT7, ble=True)
        self.assertEqual(frame[8], (~sum(msg)) & 0xFF)
        frame = hid.build_frame(msg, hid.CHECKSUM_BIT8, ble=True)
        self.assertEqual(frame[9], (~sum(msg)) & 0xFF)

    def test_long_message_is_truncated_to_64(self):
        msg = bytes(range(100))
        frame = hid.build_frame(msg, hid.CHECKSUM_NONE)
        self.assertEqual(frame, msg[:64])

    def test_hidraw_ioctl_numbers(self):
        # HIDIOCSFEATURE/HIDIOCGFEATURE for a 65-byte buffer including report id.
        import fcntl
        self.assertEqual(hid.HIDIOCSFEATURE(65), 0xC0414806)
        self.assertEqual(hid.HIDIOCGFEATURE(65), 0xC0414807)


class HidrawBleTransportTests(unittest.TestCase):
    def make_transport(self, *, sleep=None, clock=None, select_fn=None, timeout=2.0):
        # SEQPACKET preserves per-report boundaries like Linux hidraw.
        dev_sock, peer_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(peer_sock.close)
        fd = os.dup(dev_sock.fileno())
        dev_sock.close()
        transport = hid.HidrawBleTransport(
            "/dev/fake-ble",
            fd=fd,
            sleep=sleep or (lambda _s: None),
            clock=clock or (lambda: 0.0),
            select=select_fn or select.select,
            timeout=timeout,
        )
        self.addCleanup(transport.close)
        return transport, peer_sock

    def test_send_drains_stale_wraps_frame_and_sleeps_60ms(self):
        sleeps: list[float] = []
        transport, peer = self.make_transport(sleep=sleeps.append)
        # Queue a stale report before sending; it must be drained.
        peer.send(bytes([6, 0x55, 0xEE]) + bytes(63))

        block = hid.build_frame(bytes([0x8F]), hid.CHECKSUM_BIT7)
        transport.send_feature(block)
        sent = peer.recv(128)
        self.assertEqual(len(sent), 66)
        self.assertEqual(sent[0], 6)
        self.assertEqual(sent[1], 0x55)
        self.assertEqual(sent[2:], block)
        self.assertEqual(sent[2 + 7], (~0x8F) & 0xFF)
        self.assertEqual(sleeps, [0.06])

        # Send unrelated, short, long, echoed, and wrong-marker reports before valid reply.
        peer.send(bytes([5, 0x55]) + bytes(64))  # wrong report id
        peer.send(bytes([6, 0x55, 1, 2]))  # short report
        peer.send(bytes([6, 0x55]) + bytes(70))  # long report
        peer.send(sent)  # exact echo of last sent command
        peer.send(bytes([6, 0x77, 88]) + bytes(63))  # wrong marker (battery)
        expected = bytes([0x8F, 0x11, 0x22, 0x33, 0x00]).ljust(64, b"\x00")
        peer.send(bytes([6, 0x55]) + expected)

        reply = transport.get_feature()
        self.assertEqual(reply, expected)

    def test_get_feature_times_out_cleanly(self):
        now = [0.0]

        def fake_select(_r, _w, _x, timeout):
            now[0] += timeout
            return ([], [], [])

        transport, _peer = self.make_transport(clock=lambda: now[0], select_fn=fake_select)
        with self.assertRaises(hid.TransportError) as ctx:
            transport.get_feature()
        self.assertIn("timeout", str(ctx.exception).lower())

    def test_read_battery_valid_boundary_sleep_invalid_echo_and_timeout(self):
        transport, peer = self.make_transport()
        req_expected = bytes([6, 0x77]) + bytes(64)
        sent_packets: list[bytes] = []
        replies: list[bytes] = [
            bytes([5, 0x77, 99]) + bytes(63),  # wrong report id
            req_expected,  # exact echo
            bytes([6, 0x55, 0x01]) + bytes(63),  # command marker
            bytes([6, 0x77, 73]) + bytes(63),  # valid
        ]
        real_select = select.select

        def scripted_select(r, w, x, timeout):
            if timeout == 0.0:
                return real_select(r, w, x, 0.0)
            if not sent_packets:
                sent_packets.append(peer.recv(128))
            if replies:
                peer.send(replies.pop(0))
                return real_select(r, w, x, 0.1)
            return ([], [], [])

        transport._select = scripted_select
        # Queue a stale report before calling read_battery; it must be drained.
        peer.send(bytes([6, 0x77, 12]) + bytes(63))
        self.assertEqual(transport.read_battery(), 73)
        self.assertEqual(sent_packets[0], req_expected)

        # Boundary 0 (distinct from the all-zero request echo) and 100 are valid.
        replies[:] = [bytes([6, 0x77, 0, 1]) + bytes(62)]
        self.assertEqual(transport.read_battery(), 0)
        replies[:] = [bytes([6, 0x77, 100]) + bytes(63)]
        self.assertEqual(transport.read_battery(), 100)

        # Sleeping (0x88) returns None.
        replies[:] = [bytes([6, 0x88, 50]) + bytes(63)]
        self.assertIsNone(transport.read_battery())

        # Invalid percentages (>100) return None.
        replies[:] = [bytes([6, 0x77, 101]) + bytes(63)]
        self.assertIsNone(transport.read_battery())

        # Timeout returns None.
        replies[:] = []
        self.assertIsNone(transport.read_battery())

    def test_closed_transport_raises_transport_error(self):
        transport, _peer = self.make_transport()
        transport.close()
        with self.assertRaises(hid.TransportError):
            transport.send_feature(bytes(64))
        with self.assertRaises(hid.TransportError):
            transport.get_feature()
        with self.assertRaises(hid.TransportError):
            transport.read_battery()


if __name__ == "__main__":
    unittest.main()

"""Virtual HID transports used by tests and by the ``--fake`` demo mode.

These emulate the feature-report command/response behaviour of a 2.4G dongle
and of a plain (wired or 2.4G) mouse.  They are not used for real hardware.
"""

from __future__ import annotations

from typing import Iterable

from .devices import DeviceInfo, DEV_TYPE_NORMAL


def make_fake_dongle_info(
    path: str = "/dev/fake-dongle",
    vid: int = 0x3151,
    pid: int = 0x4027,
    name: str = "ROYUAN 2.4G Wireless Mouse",
) -> DeviceInfo:
    return DeviceInfo(
        path=path,
        vid=vid,
        pid=pid,
        usage=2,
        usage_page=0xFFFF,
        interface_number=2,
        dev_type=DEV_TYPE_NORMAL,
        dongle_common=True,
        ble=False,
        name=name,
    )


def make_fake_plain_info(
    path: str = "/dev/fake-plain",
    vid: int = 0x3151,
    pid: int = 0x4017,
    dongle_common: bool = False,
    name: str = "ROYUAN Mouse",
) -> DeviceInfo:
    return DeviceInfo(
        path=path,
        vid=vid,
        pid=pid,
        usage=2,
        usage_page=0xFFFF,
        interface_number=2,
        dev_type=DEV_TYPE_NORMAL,
        dongle_common=dongle_common,
        ble=False,
        name=name,
    )


def _trim(frame: bytes) -> bytes:
    return bytes(frame).rstrip(b"\x00")


class FakeDongleTransport:
    """Emulates a dongle (F6/F7/FE/FC/8F/forwarded command set)."""

    def __init__(
        self,
        mouse: dict | None = None,
        keyboard: dict | None = None,
    ):
        self.mouse = mouse
        self.keyboard = keyboard
        self.sent_frames: list[bytes] = []
        self.forwarded: list[tuple[int, bytes]] = []
        self.command_replies: dict[int, bytes] = {}
        self.sel = 0
        self._pending = bytearray(64)
        self._last_cmd: int | None = None
        self._closed = False

    def send_feature(self, frame: bytes) -> None:
        if self._closed:
            raise OSError("device is closed")
        frame = bytes(frame)
        self.sent_frames.append(_trim(frame))
        cmd = frame[0] if frame else 0
        self._last_cmd = cmd
        if cmd == 0xF6:
            value = frame[1] if len(frame) > 1 else 0x0A
            self.sel = {0x0A: 0, 0x05: 1, 0x0D: 2}.get(value, 0)
        elif cmd == 0xFC:
            pass
        elif cmd in (0xF7, 0xFE):
            pass
        else:
            self.forwarded.append((self.sel, frame))
            self._pending = bytearray(64)
            reply = self.command_replies.get(cmd)
            if reply is None:
                if cmd == 0x8F:
                    target = self.mouse if self.sel == 1 else self.keyboard
                    model_id = int(target.get("id", 0)) if target else 0
                    reply = bytes(
                        [
                            0x8F,
                            model_id & 0xFF,
                            (model_id >> 8) & 0xFF,
                            (model_id >> 16) & 0xFF,
                            (model_id >> 24) & 0x7F,
                        ]
                    )
                else:
                    reply = bytes([cmd])
            self._pending[: min(64, len(reply))] = reply[:64]

    def _f7_reply(self) -> bytes:
        target = None
        word = 0
        if self.mouse is not None:
            target = self.mouse
            word = 2
        elif self.keyboard is not None:
            target = self.keyboard
            word = 1
        if target is None:
            return bytes(64)
        r = bytearray(64)
        r[0] = 1
        online = bool(target.get("online", True))
        ready = bool(target.get("ready", True))
        battery = int(target.get("battery", 0)) & 0xFF
        if word == 2:
            r[2] = battery  # mouse battery slot
            r[4] = 0 if online else 1
        else:
            r[1] = battery  # keyboard battery slot
            r[3] = 0 if online else 1
        r[5] = 1 if ready else 0
        r[6] = word
        return bytes(r)

    def get_feature(self) -> bytes:
        if self._closed:
            raise OSError("device is closed")
        cmd = self._last_cmd
        if cmd == 0xF7:
            return self._f7_reply()
        if cmd == 0xFC:
            return bytes(self._pending)
        if cmd in (0xF6, 0xFE):
            return bytes(64)
        return bytes(self._pending)

    def close(self) -> None:
        self._closed = True


class FakePlainTransport:
    """Emulates a plain wired / 2.4G mouse (FD/FB/FC/8F/83/84/...)."""

    def __init__(
        self,
        is24: bool = True,
        model_id: int = 2280,
        battery: int = 55,
        online: bool = True,
    ):
        self.is24 = is24
        self.model_id = model_id
        self.battery = battery
        self.online = online
        self.sent_frames: list[bytes] = []
        self.command_replies: dict[int, bytes] = {}
        self._pending = bytearray(64)
        self._last_cmd: int | None = None
        self._closed = False

    def send_feature(self, frame: bytes) -> None:
        if self._closed:
            raise OSError("device is closed")
        frame = bytes(frame)
        self.sent_frames.append(_trim(frame))
        cmd = frame[0] if frame else 0
        self._last_cmd = cmd
        # Status/probing commands never clobber the pending forwarded reply.
        if cmd in (0xFD, 0xFB, 0xFC):
            return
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
            elif cmd == 0x83:
                reply = bytes([0x83, self.battery & 0xFF, 0])
            else:
                reply = bytes([cmd])
        self._pending = bytearray(64)
        self._pending[: min(64, len(reply))] = reply[:64]

    def get_feature(self) -> bytes:
        if self._closed:
            raise OSError("device is closed")
        cmd = self._last_cmd
        if cmd == 0xFC:
            return bytes(self._pending)
        if cmd == 0xFD:
            r = bytearray(64)
            r[0] = 0xFD
            r[1] = 0x55 if self.is24 else 0x00
            return bytes(r)
        if cmd == 0xFB:
            r = bytearray(64)
            r[0] = 1
            r[1] = self.battery & 0xFF
            r[2] = 0 if self.online else 1
            r[3] = 1
            return bytes(r)
        return bytes(self._pending)

    def close(self) -> None:
        self._closed = True

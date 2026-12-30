"""HID feature-report framing, checksums and Linux hidraw transport."""

from __future__ import annotations

import errno
import fcntl
import os
import select as _select
import time
from typing import Callable, Protocol

CHECKSUM_BIT7 = 0
CHECKSUM_BIT8 = 1
CHECKSUM_NONE = 2
CHECKSUM_NAMES = {0: "BIT7", 1: "BIT8", 2: "NONE"}

REPORT_SIZE = 64
FRAME_BUFFER_SIZE = 66

BLE_REPORT_ID = 6
BLE_PAYLOAD_SIZE = 65
BLE_CMD_MARKER = 0x55
BLE_BATTERY_MARKER = 0x77
BLE_SLEEP_MARKER = 0x88
BLE_POST_WRITE_DELAY = 0.06
BLE_READ_TIMEOUT = 2.0
_BLE_READ_BUFFER_SIZE = 256

# Linux _IOC encoding for HIDIOCSFEATURE/HIDIOCGFEATURE.
_IOC_WRITE = 1
_IOC_READ = 2


def _IOC(direction: int, type_char: str, number: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord(type_char) << 8) | number


def HIDIOCSFEATURE(length: int) -> int:
    # _IOC(_IOC_WRITE | _IOC_READ, 'H', 0x06, length)
    return _IOC(_IOC_WRITE | _IOC_READ, "H", 0x06, length)


def HIDIOCGFEATURE(length: int) -> int:
    # _IOC(_IOC_WRITE | _IOC_READ, 'H', 0x07, length)
    return _IOC(_IOC_WRITE | _IOC_READ, "H", 0x07, length)


class TransportError(OSError):
    pass


class Transport(Protocol):
    def send_feature(self, frame: bytes) -> None: ...
    def get_feature(self) -> bytes: ...
    def close(self) -> None: ...


def build_frame(
    msg: bytes | bytearray | memoryview,
    checksum_type: int,
    ble: bool = False,
) -> bytes:
    """Return the 64-byte feature report for *msg* with the requested checksum.

    The device protocol works on 66-byte buffers, of which only the first 64
    bytes are transferred.  For BLE rows the checksum is shifted by one byte
    because that transport prepends its own report id.
    """

    data = bytes(msg)
    buf = bytearray(FRAME_BUFFER_SIZE)
    buf[: min(len(data), FRAME_BUFFER_SIZE)] = data[:FRAME_BUFFER_SIZE]
    if checksum_type == CHECKSUM_BIT7:
        if ble:
            buf[8] = (~sum(buf[1:8])) & 0xFF
        else:
            buf[7] = (~sum(buf[0:7])) & 0xFF
    elif checksum_type == CHECKSUM_BIT8:
        if ble:
            buf[9] = (~sum(buf[1:9])) & 0xFF
        else:
            buf[8] = (~sum(buf[0:8])) & 0xFF
    elif checksum_type == CHECKSUM_NONE:
        pass
    else:
        raise ValueError(f"unknown checksum type: {checksum_type}")
    return bytes(buf[:REPORT_SIZE])


class HidrawTransport:
    """Feature-report transport over /dev/hidrawN.

    Linux hidraw always includes the report-id byte as byte 0 for feature
    reports.  The vendor interface uses unnumbered reports, so both directions
    carry a leading 0 byte in addition to the logical 64-byte frame.
    """

    def __init__(self, path: str, report_size: int = REPORT_SIZE):
        self.path = path
        self.report_size = report_size
        self._fd = -1
        try:
            self._fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
        except OSError as exc:
            raise TransportError(exc.errno, f"{exc.strerror}: {path}") from exc

    def _ioctl_buffer(self) -> bytearray:
        return bytearray(self.report_size + 1)

    def send_feature(self, frame: bytes) -> None:
        if self._fd < 0:
            raise TransportError("device is closed")
        buf = self._ioctl_buffer()
        buf[0] = 0
        data = bytes(frame)
        buf[1 : 1 + min(len(data), self.report_size)] = data[: self.report_size]
        try:
            fcntl.ioctl(self._fd, HIDIOCSFEATURE(len(buf)), buf, True)
        except OSError as exc:
            raise TransportError(exc.errno, f"{exc.strerror}: {self.path}") from exc

    def get_feature(self) -> bytes:
        if self._fd < 0:
            raise TransportError("device is closed")
        buf = self._ioctl_buffer()
        buf[0] = 0
        try:
            result = fcntl.ioctl(self._fd, HIDIOCGFEATURE(len(buf)), buf, True)
        except OSError as exc:
            raise TransportError(exc.errno, f"{exc.strerror}: {self.path}") from exc
        if isinstance(result, (bytes, bytearray)):
            buf = bytearray(result)
        return bytes(buf[1 : 1 + self.report_size]).ljust(self.report_size, b"\x00")[
            : self.report_size
        ]

    def close(self) -> None:
        if self._fd >= 0:
            try:
                os.close(self._fd)
            finally:
                self._fd = -1

    def __enter__(self) -> "HidrawTransport":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class HidrawBleTransport:
    """Report-6 input/output transport for Bluetooth HOGP/UHID hidraw nodes.

    Unlike USB vendor feature reports, GearHub Bluetooth mice exchange
    65-byte payloads on HID report ID 6 (66 bytes on the wire including the
    leading report ID).  Commands wrap a standard 64-byte USB block as
    ``0x55 || block``; battery requests send ``0x77 || 64 zero bytes`` and
    receive ``0x77, percent, ...`` or ``0x88, ...`` when sleeping.
    """

    def __init__(
        self,
        path: str,
        *,
        fd: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        select: Callable[..., tuple] = _select.select,
        clock: Callable[[], float] = time.monotonic,
        timeout: float = BLE_READ_TIMEOUT,
        post_write_delay: float = BLE_POST_WRITE_DELAY,
    ):
        self.path = path
        self._sleep = sleep
        self._select = select
        self._clock = clock
        self._timeout = timeout
        self._post_write_delay = post_write_delay
        self._last_sent: bytes | None = None
        self._fd = -1
        if fd is not None:
            self._fd = fd
        else:
            try:
                self._fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
            except OSError as exc:
                raise TransportError(exc.errno, f"{exc.strerror}: {path}") from exc

    def _drain_input(self) -> None:
        while True:
            try:
                readable, _, _ = self._select([self._fd], [], [], 0.0)
            except OSError as exc:
                raise TransportError(exc.errno, f"{exc.strerror}: {self.path}") from exc
            if not readable:
                return
            try:
                data = os.read(self._fd, _BLE_READ_BUFFER_SIZE)
            except BlockingIOError:
                return
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    return
                raise TransportError(exc.errno, f"{exc.strerror}: {self.path}") from exc
            if not data:
                return

    def _write_payload(self, payload: bytes) -> None:
        if self._fd < 0:
            raise TransportError("device is closed")
        if len(payload) != BLE_PAYLOAD_SIZE:
            raise ValueError(
                f"BLE payload must be {BLE_PAYLOAD_SIZE} bytes, got {len(payload)}"
            )
        packet = bytes([BLE_REPORT_ID]) + payload
        try:
            written = os.write(self._fd, packet)
        except OSError as exc:
            raise TransportError(exc.errno, f"{exc.strerror}: {self.path}") from exc
        if written != len(packet):
            raise TransportError(
                f"short write to {self.path}: {written}/{len(packet)} bytes"
            )

    def _read_report(
        self, deadline: float, echo_payload: bytes | None
    ) -> bytes | None:
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                return None
            try:
                readable, _, _ = self._select([self._fd], [], [], remaining)
            except OSError as exc:
                raise TransportError(exc.errno, f"{exc.strerror}: {self.path}") from exc
            if not readable:
                return None
            try:
                raw = os.read(self._fd, _BLE_READ_BUFFER_SIZE)
            except BlockingIOError:
                continue
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                raise TransportError(exc.errno, f"{exc.strerror}: {self.path}") from exc
            if not raw:
                raise TransportError(f"device disconnected: {self.path}")
            if len(raw) != 1 + BLE_PAYLOAD_SIZE or raw[0] != BLE_REPORT_ID:
                continue
            payload = raw[1:]
            if echo_payload is not None and payload == echo_payload:
                continue
            return payload

    def send_feature(self, frame: bytes) -> None:
        if self._fd < 0:
            raise TransportError("device is closed")
        self._drain_input()
        block = bytes(frame).ljust(REPORT_SIZE, b"\x00")[:REPORT_SIZE]
        payload = bytes([BLE_CMD_MARKER]) + block
        self._write_payload(payload)
        self._last_sent = payload
        self._sleep(self._post_write_delay)

    def get_feature(self) -> bytes:
        if self._fd < 0:
            raise TransportError("device is closed")
        deadline = self._clock() + self._timeout
        while True:
            payload = self._read_report(deadline, self._last_sent)
            if payload is None:
                raise TransportError(f"timeout waiting for BLE reply on {self.path}")
            if payload[0] != BLE_CMD_MARKER:
                continue
            return payload[1 : 1 + REPORT_SIZE]

    def read_battery(self) -> int | None:
        if self._fd < 0:
            raise TransportError("device is closed")
        self._drain_input()
        payload = bytes([BLE_BATTERY_MARKER]) + bytes(BLE_PAYLOAD_SIZE - 1)
        self._write_payload(payload)
        self._last_sent = payload
        deadline = self._clock() + self._timeout
        while True:
            reply = self._read_report(deadline, payload)
            if reply is None:
                return None
            if reply[0] == BLE_SLEEP_MARKER:
                return None
            if reply[0] == BLE_BATTERY_MARKER:
                level = reply[1]
                return level if 0 <= level <= 100 else None

    def close(self) -> None:
        if self._fd >= 0:
            try:
                os.close(self._fd)
            finally:
                self._fd = -1

    def __enter__(self) -> "HidrawBleTransport":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

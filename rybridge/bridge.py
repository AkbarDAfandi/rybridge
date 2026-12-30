"""Device manager implementing the RongYuan HID command protocol.

This is an independent implementation based on the observed gRPC surface and
protocol behaviour of the Windows bridge.  A device is any supported HID
feature-report interface discovered through ``/sys/class/hidraw`` (or supplied
by a test/fake transport).
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable

from . import hid
from .devices import (
    DEV_TYPE_BOOT,
    DEV_TYPE_NORMAL,
    DEV_TYPE_VENDER,
    DeviceInfo,
    DeviceTable,
    discover_hidraw,
)
from .storage import KVDatabase

log = logging.getLogger(__name__)

BAD_PATH_ERROR = "cant find path "
NOT_ONLINE_ERROR = "dev is not online"
DONGLE_BUSY_ERROR = "f7 wait write 超时"
VENDER_SEND_ERROR = "cant sent msg to vender"
VENDER_READ_ERROR = "cant read msg from vender"

F6_SELECT_BYTES = (0x0A, 0x05, 0x0D)
ONLINE_TRIES = 15
RETRY_SECONDS = 0.1
SEND_BUSY_SECONDS = 2.0
DONGLE_SEND_DELAY = 0.05


class BridgeError(Exception):
    """Protocol-level error reported as ``ResSend.err`` / ``ResRead.err``."""


def parse_f7(reply: bytes | bytearray) -> dict | None:
    """Decode the 64-byte F7 dongle status reply.

    Returns ``None`` when no paired device status is present (all-zero reply).
    Otherwise returns the battery byte and whichever of keyboard/mouse status
    words the reply describes (``r[6]`` selects the populated word).
    """

    if not reply or len(reply) < 7 or all(b == 0 for b in reply):
        return None
    # HidrawTransport strips the report-id byte. Relative to the raw 65-byte
    # GetFeature buffer (where [0] is the report id), the fields are:
    #   r[0]=canRead, r[1]=keyboard%, r[2]=mouse%, r[3]=keyboardOffline,
    #   r[4]=mouseOffline, r[5]=canSend/ready, r[6]=deviceTypes
    # (types: 1=keyboard, 2=mouse, 3=both). Offline is 0=connected.
    r = bytes(reply)

    def word(offline_byte: int, battery_byte: int) -> dict:
        return {
            "online": r[offline_byte] == 0,
            "ready": r[5] == 1,
            "battery": r[battery_byte],
        }

    keyboard = None
    mouse = None
    if r[6] in (1, 3):
        keyboard = word(3, 1)
    if r[6] in (2, 3):
        mouse = word(4, 2)
    battery = r[1] if keyboard is not None else (r[2] if mouse is not None else 0)
    return {"battery": battery, "keyboard": keyboard, "mouse": mouse}


@dataclass
class DeviceRuntime:
    info: DeviceInfo
    transport: object
    lock: threading.RLock = field(default_factory=threading.RLock)
    last_sel: int | None = None
    # Dongle state
    keyboard_id: int = 0
    mouse_id: int = 0
    keyboard_status: dict | None = None
    mouse_status: dict | None = None
    # Plain device state
    is24: bool | None = None
    model_id: int = 0
    battery: int = 0
    isonline: bool = False
    # While a non-raw send is in flight or recently completed, leave the
    # receiver alone so background F7/FE/FC polling cannot interrupt it.
    busy_until: float = 0.0


class Bridge:
    def __init__(
        self,
        discover_fn: Callable[[], Iterable[DeviceInfo]] | None = None,
        transport_factory: Callable[[DeviceInfo], object] | None = None,
        data_dir: str = "data",
        sleep: Callable[[float], None] = time.sleep,
        start: bool = True,
        poll_interval: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._discover_fn = discover_fn or self._default_discover
        self._transport_factory = transport_factory or self._default_transport
        self.sleep = sleep
        self.clock = clock
        self.poll_interval = poll_interval
        self.db = KVDatabase(data_dir)
        self._lock = threading.RLock()
        self._devices: dict[str, DeviceRuntime] = {}
        self._open_failures: set[str] = set()
        self._subscribers: set[queue.Queue] = set()
        self._wireless_lock = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        if start:
            self.start()

    # ------------------------------------------------------------------
    # Discovery / lifecycle
    # ------------------------------------------------------------------
    @staticmethod
    def _default_discover() -> list[DeviceInfo]:
        return discover_hidraw(table=DeviceTable())

    @staticmethod
    def _default_transport(info: DeviceInfo) -> object:
        if info.ble:
            return hid.HidrawBleTransport(info.path)
        return hid.HidrawTransport(info.path)

    def scan_once(self) -> bool:
        """Refresh the set of attached devices.  Returns True if it changed."""

        try:
            found = list(self._discover_fn())
        except Exception:
            log.exception("device discovery failed")
            return False
        by_path = {info.path: info for info in found}
        added: list[str] = []
        removed: list[str] = []
        with self._lock:
            for info in found:
                if info.path in self._devices:
                    continue
                try:
                    transport = self._transport_factory(info)
                except Exception as exc:
                    if info.path not in self._open_failures:
                        self._open_failures.add(info.path)
                        log.warning(
                            "could not open %s: %s "
                            "(check device permissions; see udev/70-rybridge.rules)",
                            info.path,
                            exc,
                        )
                    else:
                        log.debug("could not open %s: %s", info.path, exc)
                    continue
                self._open_failures.discard(info.path)
                runtime = DeviceRuntime(info=info, transport=transport)
                if info.dev_type == DEV_TYPE_BOOT:
                    runtime.isonline = True
                elif info.ble:
                    runtime.is24 = False
                    runtime.isonline = True
                self._devices[info.path] = runtime
                added.append(info.path)
            for path in list(self._open_failures):
                if path not in by_path:
                    self._open_failures.discard(path)
            for path in list(self._devices):
                if path not in by_path:
                    runtime = self._devices.pop(path)
                    removed.append(path)
                    try:
                        runtime.transport.close()  # type: ignore[attr-defined]
                    except Exception:
                        pass
        changed = False
        if added:
            changed = True
            self._broadcast(1)  # ADD
        if removed:
            changed = True
            self._broadcast(2)  # REMOVE
        return changed

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop, name="rybridge-poll", daemon=True
        )
        self._thread.start()

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.scan_once()
                self.poll_all()
            except Exception:
                log.exception("poll round failed")
            if self._stop_event.wait(self.poll_interval):
                break

    def close(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            runtimes = list(self._devices.values())
            self._devices.clear()
            self._subscribers.clear()
        for runtime in runtimes:
            try:
                runtime.transport.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Watching / snapshots
    # ------------------------------------------------------------------
    def snapshot(self) -> list[dict]:
        with self._lock:
            result: list[dict] = []
            for runtime in self._devices.values():
                info = runtime.info
                if info.dev_type == DEV_TYPE_VENDER:
                    continue
                if info.dongle_common:
                    kb = (
                        {"status": dict(runtime.keyboard_status)}
                        if runtime.keyboard_status is not None
                        else {"empty": {}}
                    )
                    ms = (
                        {"status": dict(runtime.mouse_status)}
                        if runtime.mouse_status is not None
                        else {"empty": {}}
                    )
                    payload: dict = {
                        "keyboard": kb,
                        "mouse": ms,
                        "path": info.path,
                        "keyboardId": runtime.keyboard_id,
                        "mouseId": runtime.mouse_id,
                        "vid": info.vid,
                        "pid": info.pid,
                    }
                    result.append({"danglecommondev": payload})
                else:
                    result.append(
                        {
                            "dev": {
                                "devtype": info.dev_type,
                                "is24": bool(runtime.is24),
                                "path": info.path,
                                "id": runtime.model_id,
                                "battery": runtime.battery,
                                "isonline": bool(runtime.isonline),
                                "vid": info.vid,
                                "pid": info.pid,
                            }
                        }
                    )
            return result

    def subscribe_devlist(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=32)
        with self._lock:
            self._subscribers.add(q)
        self._put_latest(q, (0, self.snapshot()))  # INIT
        return q

    def unsubscribe_devlist(self, q: queue.Queue) -> None:
        with self._lock:
            self._subscribers.discard(q)

    @staticmethod
    def _put_latest(q: queue.Queue, item: tuple[int, list[dict]]) -> None:
        try:
            q.put_nowait(item)
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(item)
            except queue.Full:
                pass

    def _broadcast(self, change_type: int) -> None:
        snapshot = self.snapshot()
        with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            self._put_latest(q, (change_type, snapshot))

    # ------------------------------------------------------------------
    # Low-level device helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _get_feature(runtime: DeviceRuntime) -> bytes:
        data = bytes(runtime.transport.get_feature())  # type: ignore[attr-defined]
        return data.ljust(hid.REPORT_SIZE, b"\x00")[: hid.REPORT_SIZE]

    def _comman_feature(
        self, runtime: DeviceRuntime, msg: bytes, checksum: int = hid.CHECKSUM_NONE
    ) -> bytes:
        """send housekeeping frame, wait 1 ms, then read feature report."""

        runtime.transport.send_feature(hid.build_frame(msg, checksum))  # type: ignore[attr-defined]
        self.sleep(0.001)
        return self._get_feature(runtime)

    def _f7_status(self, runtime: DeviceRuntime) -> dict | None:
        reply = self._comman_feature(runtime, bytes([0xF7]), hid.CHECKSUM_NONE)
        status = parse_f7(reply)
        if status is None:
            # The helper re-issues F7 once when the reply is empty.
            reply = self._comman_feature(runtime, bytes([0xF7]), hid.CHECKSUM_NONE)
            status = parse_f7(reply)
        return status

    def _wait_online(self, runtime: DeviceRuntime, need_ready: bool = True) -> dict | None:
        last_st: dict | None = None
        for _ in range(ONLINE_TRIES):
            st = self._f7_status(runtime)
            last_st = st
            if st is None:
                online = False
                ready = False
            else:
                kb = st.get("keyboard")
                ms = st.get("mouse")
                online = bool((kb and kb["online"]) or (ms and ms["online"]))
                ready = bool((kb and kb["ready"]) or (ms and ms["ready"]))
            if not online:
                raise BridgeError(NOT_ONLINE_ERROR)
            if not need_ready or ready:
                return st
            self.sleep(RETRY_SECONDS)
        raise BridgeError(DONGLE_BUSY_ERROR)

    def _f6_select(self, runtime: DeviceRuntime, sel: int) -> None:
        if runtime.last_sel == sel:
            return
        byte = F6_SELECT_BYTES[sel] if 0 <= sel < len(F6_SELECT_BYTES) else F6_SELECT_BYTES[0]
        runtime.transport.send_feature(  # type: ignore[attr-defined]
            hid.build_frame(bytes([0xF6, byte]), hid.CHECKSUM_NONE)
        )
        self.sleep(0.010)
        runtime.last_sel = sel

    def _fe_next_len(self, runtime: DeviceRuntime, length: int) -> None:
        runtime.transport.send_feature(  # type: ignore[attr-defined]
            hid.build_frame(bytes([0xFE, length & 0xFF]), hid.CHECKSUM_NONE)
        )
        self.sleep(0.010)

    def _send_to_dongle(
        self,
        runtime: DeviceRuntime,
        msg: bytes,
        checksum: int,
        sel: int,
        pause: bool = True,
    ) -> None:
        self._wait_online(runtime)
        self.sleep(0.001)
        self._f6_select(runtime, sel)
        runtime.transport.send_feature(hid.build_frame(msg, checksum))  # type: ignore[attr-defined]

    def _read_from_dongle(self, runtime: DeviceRuntime, pause: bool = True) -> bytes:
        self._wait_online(runtime)
        runtime.transport.send_feature(  # type: ignore[attr-defined]
            hid.build_frame(bytes([0xFC]), hid.CHECKSUM_NONE)
        )
        self.sleep(0.010)
        self.sleep(0.010)
        return self._get_feature(runtime)

    def _get_dongle_device_id(self, runtime: DeviceRuntime, sel: int) -> int:
        self._fe_next_len(runtime, 0x40)
        self._send_to_dongle(
            runtime, bytes([0x8F]), hid.CHECKSUM_BIT7, sel, pause=False
        )
        self.sleep(0.010)
        reply = self._read_from_dongle(runtime, pause=False)
        if len(reply) < 5 or reply[0] != 0x8F:
            return 0
        return (
            reply[1] | (reply[2] << 8) | (reply[3] << 16) | ((reply[4] | 0x80) << 24)
        ) & 0xFFFFFFFF

    def _fd_check_is24(self, runtime: DeviceRuntime) -> bool:
        reply = self._comman_feature(runtime, bytes([0xFD]), hid.CHECKSUM_NONE)
        return len(reply) > 1 and reply[1] == 0x55

    def _fb_status(self, runtime: DeviceRuntime) -> dict | None:
        reply = self._comman_feature(runtime, bytes([0xFB]), hid.CHECKSUM_NONE)
        if not reply or len(reply) < 4 or reply[0] not in (0, 1):
            # Keep parsing even if the first byte is unusual: the fields we
            # rely on are r[1] battery and r[2]==0 online.
            if not reply or len(reply) < 4:
                return None
        return {"battery": reply[1], "online": reply[2] == 0}

    def _plain_get_infor(self, runtime: DeviceRuntime) -> int:
        reply = self._comman_feature(runtime, bytes([0x8F]), hid.CHECKSUM_BIT7)
        if len(reply) < 5 or reply[0] != 0x8F:
            return 0
        return (
            reply[1] | (reply[2] << 8) | (reply[3] << 16) | (reply[4] << 24)
        ) & 0xFFFFFFFF

    def _plain_get_battery(self, runtime: DeviceRuntime) -> int:
        reply = self._comman_feature(runtime, bytes([0x83]), hid.CHECKSUM_BIT7)
        if not reply or reply[0] != 0x83:
            return 0
        return reply[1]

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------
    def poll_all(self) -> None:
        if self._wireless_lock:
            return
        with self._lock:
            paths = list(self._devices.keys())
        for path in paths:
            if self._wireless_lock:
                return
            try:
                self.poll_device(path)
            except BridgeError:
                pass
            except Exception:
                log.exception("polling %s failed", path)

    def poll_device(self, path: str) -> None:
        with self._lock:
            runtime = self._devices.get(path)
        if runtime is None:
            return
        old_snapshot = self.snapshot()
        with runtime.lock:
            if self.clock() < runtime.busy_until:
                return
            if runtime.info.dongle_common:
                self._poll_dongle(runtime)
            elif runtime.info.dev_type == DEV_TYPE_VENDER:
                return
            elif runtime.info.ble:
                self._poll_ble(runtime)
            else:
                self._poll_plain(runtime)
        new_snapshot = self.snapshot()
        if new_snapshot != old_snapshot:
            self._broadcast(3)  # CHANGE

    def _poll_dongle(self, runtime: DeviceRuntime) -> None:
        st = self._f7_status(runtime)
        if st is None:
            return
        kb = st.get("keyboard")
        ms = st.get("mouse")
        if kb is not None:
            runtime.keyboard_status = {
                "battery": kb["battery"],
                "isOnline": bool(kb["online"]),
            }
            if not kb["online"]:
                runtime.keyboard_id = 0
            elif runtime.keyboard_id == 0:
                try:
                    runtime.keyboard_id = self._get_dongle_device_id(runtime, 0)
                except (BridgeError, OSError):
                    log.debug("keyboard id query failed", exc_info=True)
        if ms is not None:
            runtime.mouse_status = {
                "battery": ms["battery"],
                "isOnline": bool(ms["online"]),
            }
            if not ms["online"]:
                runtime.mouse_id = 0
            elif runtime.mouse_id == 0:
                try:
                    runtime.mouse_id = self._get_dongle_device_id(runtime, 1)
                except (BridgeError, OSError):
                    log.debug("mouse id query failed", exc_info=True)

    def _poll_ble(self, runtime: DeviceRuntime) -> None:
        runtime.is24 = False
        runtime.isonline = True
        if runtime.model_id == 0:
            try:
                runtime.model_id = self._plain_get_infor(runtime)
            except (BridgeError, OSError):
                log.debug("BLE id query failed", exc_info=True)
        try:
            battery = runtime.transport.read_battery()  # type: ignore[attr-defined]
        except (BridgeError, OSError):
            log.debug("BLE battery query failed", exc_info=True)
            return
        if battery is not None:
            runtime.battery = battery

    def _poll_plain(self, runtime: DeviceRuntime) -> None:
        info = runtime.info
        if info.dev_type == DEV_TYPE_BOOT:
            runtime.is24 = False
            runtime.model_id = 0
            runtime.battery = 0
            runtime.isonline = True
            return
        if runtime.is24 is None:
            runtime.is24 = self._fd_check_is24(runtime)
        if runtime.is24:
            st = self._fb_status(runtime)
            if st is not None:
                runtime.battery = st["battery"]
                runtime.isonline = st["online"]
            if runtime.model_id == 0:
                try:
                    runtime.model_id = self._plain_get_infor(runtime)
                except OSError:
                    log.debug("plain id query failed", exc_info=True)
        else:
            runtime.isonline = True
            if runtime.model_id == 0:
                try:
                    runtime.model_id = self._plain_get_infor(runtime)
                except OSError:
                    log.debug("plain id query failed", exc_info=True)
            runtime.battery = self._plain_get_battery(runtime)

    # ------------------------------------------------------------------
    # gRPC operations
    # ------------------------------------------------------------------
    def _lookup(self, req: dict) -> DeviceRuntime | None:
        path = req.get("devicepath", "")
        with self._lock:
            return self._devices.get(path)

    def send_msg(self, req: dict) -> dict:
        return self._send(req, raw=False)

    def send_raw_feature(self, req: dict) -> dict:
        return self._send(req, raw=True)

    def _send(self, req: dict, raw: bool) -> dict:
        runtime = self._lookup(req)
        if runtime is None:
            return {"err": BAD_PATH_ERROR}
        if runtime.info.dev_type == DEV_TYPE_VENDER:
            return {"err": VENDER_SEND_ERROR}
        msg = bytes(req.get("msg", b"") or b"")
        checksum = int(req.get("checksumtype", hid.CHECKSUM_BIT7) or 0)
        dev_type = int(req.get("dangledevtype", 0) or 0)
        try:
            with runtime.lock:
                if raw:
                    runtime.transport.send_feature(hid.build_frame(msg, checksum))  # type: ignore[attr-defined]
                elif runtime.info.dongle_common:
                    sel = 1 if dev_type == 2 else 0
                    self._send_to_dongle(runtime, msg, checksum, sel)
                    self.sleep(DONGLE_SEND_DELAY)
                    runtime.busy_until = max(
                        runtime.busy_until, self.clock() + SEND_BUSY_SECONDS
                    )
                else:
                    self._send_plain(runtime, msg, checksum)
                    runtime.busy_until = max(
                        runtime.busy_until, self.clock() + SEND_BUSY_SECONDS
                    )
        except (BridgeError, OSError, ValueError) as exc:
            return {"err": str(exc)}
        return {"err": ""}

    def _send_plain(self, runtime: DeviceRuntime, msg: bytes, checksum: int) -> None:
        if (
            runtime.info.dev_type == DEV_TYPE_NORMAL
            and not runtime.info.dongle_common
            and not runtime.info.ble
        ):
            if runtime.is24 is None:
                runtime.is24 = self._fd_check_is24(runtime)
            if runtime.is24:
                self._fb_status(runtime)
        runtime.transport.send_feature(hid.build_frame(msg, checksum))  # type: ignore[attr-defined]
        if (
            runtime.is24
            and runtime.info.dev_type == DEV_TYPE_NORMAL
            and not runtime.info.dongle_common
            and not runtime.info.ble
        ):
            try:
                self._fb_status(runtime)
            except OSError:
                pass

    def read_msg(self, req: dict) -> dict:
        return self._read(req, raw=False)

    def read_raw_feature(self, req: dict) -> dict:
        return self._read(req, raw=True)

    def _read(self, req: dict, raw: bool) -> dict:
        runtime = self._lookup(req)
        if runtime is None:
            return {"err": BAD_PATH_ERROR}
        if runtime.info.dev_type == DEV_TYPE_VENDER:
            return {"err": VENDER_READ_ERROR}
        try:
            with runtime.lock:
                if raw:
                    data = self._get_feature(runtime)
                elif runtime.info.dongle_common:
                    data = self._read_from_dongle(runtime)
                elif runtime.info.ble:
                    data = self._get_feature(runtime)
                elif runtime.is24:
                    self._fb_status(runtime)
                    runtime.transport.send_feature(  # type: ignore[attr-defined]
                        hid.build_frame(bytes([0xFC]), hid.CHECKSUM_NONE)
                    )
                    self.sleep(0.010)
                    self.sleep(0.010)
                    data = self._get_feature(runtime)
                else:
                    data = self._get_feature(runtime)
        except (BridgeError, OSError, ValueError) as exc:
            return {"err": str(exc)}
        return {"err": "", "msg": data}

    def clean_dev(self, req: dict) -> dict:
        path = req.get("devicepath", "")
        with self._lock:
            runtime = self._devices.pop(path, None)
        if runtime is None:
            return {"err": BAD_PATH_ERROR}
        try:
            runtime.transport.close()  # type: ignore[attr-defined]
        except Exception:
            pass
        self._broadcast(2)  # REMOVE
        return {"err": ""}

    def set_wireless_lock(self, lock: bool) -> None:
        self._wireless_lock = bool(lock)

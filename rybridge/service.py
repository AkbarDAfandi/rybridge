"""Implementation of the ``driver.DriverGrpc`` RPC surface."""

from __future__ import annotations

import json
import queue
import threading
import time
import urllib.parse
from datetime import datetime

from .systeminfo import SystemInfoCollector

# The current official web UI requires Windows SDK version >= v225 and refuses
# to initialize the bridge for older versions (including the supplied Windows
# iot_driver.exe, which reports 222). Report the version expected by the latest
# single-port configurator; the RPC surface is compatible with it.
VERSION = "225"
VERSION_TIMESTAMP = "1766130363329"


class RpcError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _as_bytes(value) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return bytes(value)


def _fallback_weather(req: dict) -> dict:
    language = req.get("language") or "en"
    raw_address = req.get("address") or ""
    try:
        address = urllib.parse.unquote(str(raw_address))
    except Exception:
        address = str(raw_address)
    city = address.strip() or ("未知" if language == "zh" else "Unknown")
    now = datetime.now().astimezone()
    payload = {
        "errcode": 0,
        "errmsg": "SUCCESS",
        "nums": 0,
        "updateTime": now.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "updateTimeFormat": now.strftime("%Y-%m-%d %H:%M:%S"),
        "timeZone": getattr(now.tzinfo, "key", None) or now.tzname() or "UTC",
        "city": city,
        "country": "",
        "day": {
            "temperature": "20",
            "phrase": "Sunny",
        },
        "night": {
            "temperature": "14",
            "phrase": "Clear",
        },
    }
    return {"res": json.dumps(payload, ensure_ascii=False)}


class Service:
    """Maps gRPC method names to bridge operations and streams.

    Request/response protobuf types are exposed here so the HTTP transport can
    stay generic and frame any method without knowing field details.
    """

    UNARY_TYPES: dict[str, tuple[str, str]] = {
        "sendMsg": ("SendMsg", "ResSend"),
        "readMsg": ("ReadMsg", "ResRead"),
        "sendRawFeature": ("SendMsg", "ResSend"),
        "readRawFeature": ("ReadMsg", "ResRead"),
        "setLightType": ("SetLight", "Empty"),
        "muteMicrophone": ("MuteMicrophone", "ResSend"),
        "toggleMicrophoneMute": ("Empty", "ResSend"),
        "getMicrophoneMute": ("Empty", "MicrophoneMuteStatus"),
        "changeWirelessLoopStatus": ("WirelessLoopStatus", "Empty"),
        "insertDb": ("InsertDb", "ResSend"),
        "deleteItemFromDb": ("DeleteItem", "ResSend"),
        "getItemFromDb": ("GetItem", "Item"),
        "getAllKeysFromDb": ("GetAll", "AllList"),
        "getAllValuesFromDb": ("GetAll", "AllList"),
        "cleanDev": ("ReadMsg", "ResSend"),
        "getVersion": ("Empty", "Version"),
        "getWeather": ("WeatherReq", "WeatherRes"),
    }

    STREAM_TYPES: dict[str, tuple[str, str]] = {
        "watchDevList": ("Empty", "DeviceList"),
        "watchVender": ("Empty", "VenderMsg"),
        "watchSystemInfo": ("Empty", "SystemInfo"),
        "upgradeOTAGATT": ("OTAUpgrade", "Progress"),
    }

    def __init__(
        self,
        bridge,
        system_info_fn=None,
        weather_fn=None,
        system_info_interval: float = 1.0,
        version: str = VERSION,
        version_timestamp: str = VERSION_TIMESTAMP,
    ):
        self.bridge = bridge
        self.system_info_interval = system_info_interval
        if system_info_fn is None:
            collector = SystemInfoCollector()
            system_info_fn = collector.collect
        self.system_info_fn = system_info_fn
        self.weather_fn = weather_fn or _fallback_weather
        self.version = version
        self.version_timestamp = version_timestamp
        self._mic_lock = threading.Lock()
        self._mic_muted = False

    # ------------------------------------------------------------------
    # Method lookup
    # ------------------------------------------------------------------
    def is_unary(self, method: str) -> bool:
        return method in self.UNARY_TYPES

    def is_stream(self, method: str) -> bool:
        return method in self.STREAM_TYPES

    def request_type(self, method: str) -> str:
        if method in self.UNARY_TYPES:
            return self.UNARY_TYPES[method][0]
        if method in self.STREAM_TYPES:
            return self.STREAM_TYPES[method][0]
        raise RpcError(12, f"Method not found: {method}")

    def response_type(self, method: str) -> str:
        if method in self.UNARY_TYPES:
            return self.UNARY_TYPES[method][1]
        if method in self.STREAM_TYPES:
            return self.STREAM_TYPES[method][1]
        raise RpcError(12, f"Method not found: {method}")

    # ------------------------------------------------------------------
    # Unary dispatch
    # ------------------------------------------------------------------
    def call_unary(self, method: str, req: dict) -> dict:
        if method not in self.UNARY_TYPES:
            raise RpcError(12, f"Method not found: {method}")
        handler = getattr(self, f"_rpc_{method}", None)
        if handler is None:
            raise RpcError(12, f"Method not found: {method}")
        return handler(req)

    def _rpc_sendMsg(self, req: dict) -> dict:
        return self.bridge.send_msg(req)

    def _rpc_readMsg(self, req: dict) -> dict:
        return self.bridge.read_msg(req)

    def _rpc_sendRawFeature(self, req: dict) -> dict:
        return self.bridge.send_raw_feature(req)

    def _rpc_readRawFeature(self, req: dict) -> dict:
        return self.bridge.read_raw_feature(req)

    def _rpc_setLightType(self, req: dict) -> dict:
        # The old Windows bridge accepts this RPC even for devices without a
        # screen; the light state itself is driven by feature reports.
        return {}

    def _rpc_muteMicrophone(self, req: dict) -> dict:
        with self._mic_lock:
            self._mic_muted = bool(req.get("needMute", False))
        return {"err": ""}

    def _rpc_toggleMicrophoneMute(self, req: dict) -> dict:
        with self._mic_lock:
            self._mic_muted = not self._mic_muted
        return {"err": ""}

    def _rpc_getMicrophoneMute(self, req: dict) -> dict:
        with self._mic_lock:
            muted = self._mic_muted
        return {"isMute": muted, "err": ""}

    def _rpc_changeWirelessLoopStatus(self, req: dict) -> dict:
        self.bridge.set_wireless_lock(bool(req.get("lock", False)))
        return {}

    def _rpc_insertDb(self, req: dict) -> dict:
        err = self.bridge.db.insert(
            str(req.get("dbpath", "")),
            _as_bytes(req.get("key", b"")),
            _as_bytes(req.get("value", b"")),
        )
        return {"err": err}

    def _rpc_deleteItemFromDb(self, req: dict) -> dict:
        err = self.bridge.db.delete(
            str(req.get("dbpath", "")), _as_bytes(req.get("key", b""))
        )
        return {"err": err}

    def _rpc_getItemFromDb(self, req: dict) -> dict:
        value, err = self.bridge.db.get(
            str(req.get("dbpath", "")), _as_bytes(req.get("key", b""))
        )
        return {"value": value, "errStr": err}

    def _rpc_getAllKeysFromDb(self, req: dict) -> dict:
        values, err = self.bridge.db.all_keys(str(req.get("dbpath", "")))
        return {"data": values, "errStr": err}

    def _rpc_getAllValuesFromDb(self, req: dict) -> dict:
        values, err = self.bridge.db.all_values(str(req.get("dbpath", "")))
        return {"data": values, "errStr": err}

    def _rpc_cleanDev(self, req: dict) -> dict:
        return self.bridge.clean_dev(req)

    def _rpc_getVersion(self, req: dict) -> dict:
        return {
            "baseversion": self.version,
            "timestamp": self.version_timestamp,
        }

    def _rpc_getWeather(self, req: dict) -> dict:
        return self.weather_fn(req)

    # ------------------------------------------------------------------
    # Server-streaming dispatch
    # ------------------------------------------------------------------
    def open_stream(self, method: str, req: dict, is_closed=lambda: False):
        if method not in self.STREAM_TYPES:
            raise RpcError(12, f"Method not found: {method}")
        if method == "watchDevList":
            return self._stream_devlist(is_closed)
        if method == "watchVender":
            return self._stream_vender(is_closed)
        if method == "watchSystemInfo":
            return self._stream_system_info(is_closed)
        if method == "upgradeOTAGATT":
            return self._stream_ota(req, is_closed)
        raise RpcError(12, f"Method not found: {method}")

    def _stream_devlist(self, is_closed):
        q = self.bridge.subscribe_devlist()
        try:
            while not is_closed():
                try:
                    change_type, devices = q.get(timeout=0.1)
                except queue.Empty:
                    continue
                yield {"devlistList": devices, "type": change_type}
        finally:
            self.bridge.unsubscribe_devlist(q)

    @staticmethod
    def _idle(is_closed, seconds: float):
        deadline = time.monotonic() + seconds
        while not is_closed():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.05, remaining))

    def _stream_vender(self, is_closed):
        while not is_closed():
            time.sleep(0.05)
        if False:  # pragma: no cover - makes this a generator function
            yield {}

    def _stream_system_info(self, is_closed):
        while not is_closed():
            yield self.system_info_fn()
            if is_closed():
                return
            self._idle(is_closed, self.system_info_interval)

    def _stream_ota(self, req, is_closed):
        yield {"err": "OTA upgrade is not supported for USB devices"}

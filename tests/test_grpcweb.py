import base64
import http.client
import json
import struct
import tempfile
import unittest

from rybridge import proto
from rybridge.bridge import Bridge
from rybridge.fake import FakeDongleTransport, make_fake_dongle_info
from rybridge.grpcweb import GrpcWebServer, frame, parse_frames
from rybridge.service import Service


ORIGIN = "https://iotdriver.gearhub.top"


def text_request_body(message: bytes) -> bytes:
    return base64.b64encode(frame(message))


def decode_text_body(data: bytes) -> bytes:
    """Decode concatenated separately-padded base64 frames like grpc-web JS."""

    out = bytearray()
    text = b"".join(data.split())
    for i in range(0, len(text), 4):
        out.extend(base64.b64decode(text[i : i + 4]))
    return bytes(out)


class GrpcWebServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.info = make_fake_dongle_info()
        self.fake = FakeDongleTransport(
            mouse={"id": 0x800008E8, "online": True, "ready": True, "battery": 82}
        )
        self.bridge = Bridge(
            discover_fn=lambda: [self.info],
            transport_factory=lambda _info: self.fake,
            data_dir=self.tmp.name,
            sleep=lambda _seconds: None,
            start=False,
        )
        self.addCleanup(self.bridge.close)
        self.assertTrue(self.bridge.scan_once())
        self.service = Service(
            self.bridge,
            system_info_fn=lambda: {"memTotal": 1000, "memUsed": 400},
            system_info_interval=0.02,
        )
        self.server = GrpcWebServer(self.service, host="127.0.0.1", port=0)
        self.server.start()
        self.addCleanup(self.server.stop)
        self.port = self.server.port

    def post(self, method, message=b"", *, text=False, headers=None, timeout=4):
        body = text_request_body(message) if text else frame(message)
        h = {
            "Origin": ORIGIN,
            "X-Grpc-Web": "1",
            "X-User-Agent": "grpc-web-javascript/0.1",
        }
        if text:
            h["Content-Type"] = "application/grpc-web-text"
            h["Accept"] = "application/grpc-web-text"
        else:
            h["Content-Type"] = "application/grpc-web+proto"
        if headers:
            h.update(headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        conn.request("POST", f"/driver.DriverGrpc/{method}", body=body, headers=h)
        resp = conn.getresponse()
        data = resp.read()
        hdrs = resp.getheaders()
        status = resp.status
        conn.close()
        return status, hdrs, data

    @staticmethod
    def header(hdrs, name):
        wanted = name.lower()
        for key, value in hdrs:
            if key.lower() == wanted:
                return value
        return None

    def test_binary_get_version_response_and_cors_headers(self):
        status, hdrs, data = self.post("getVersion", proto.encode("Empty", {}))
        self.assertEqual(status, 200)
        self.assertEqual(self.header(hdrs, "content-type"), "application/grpc-web+proto")
        self.assertEqual(self.header(hdrs, "access-control-allow-origin"), ORIGIN)
        self.assertEqual(self.header(hdrs, "access-control-allow-credentials"), "true")
        self.assertEqual(
            self.header(hdrs, "access-control-expose-headers"),
            "grpc-status,grpc-message,grpc-status-details-bin",
        )
        vary = [v.lower() for k, v in hdrs if k.lower() == "vary"]
        self.assertIn("origin", vary)
        frames, tail = parse_frames(data)
        self.assertEqual(tail, b"")
        self.assertEqual(len(frames), 2)
        flag, payload = frames[0]
        self.assertEqual(flag, 0)
        self.assertEqual(
            proto.decode("Version", payload),
            {"baseversion": "225", "timestamp": "1766130363329"},
        )
        flag, trailer = frames[1]
        self.assertEqual(flag, 0x80)
        self.assertEqual(trailer, b"grpc-status:0\r\n")

    def test_text_mode_get_version_uses_text_content_type_and_base64_frames(self):
        status, hdrs, data = self.post(
            "getVersion", proto.encode("Empty", {}), text=True
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            self.header(hdrs, "content-type"), "application/grpc-web-text+proto"
        )
        decoded = decode_text_body(data)
        frames, tail = parse_frames(decoded)
        self.assertEqual(tail, b"")
        self.assertEqual(len(frames), 2)
        self.assertEqual(
            proto.decode("Version", frames[0][1]),
            {"baseversion": "225", "timestamp": "1766130363329"},
        )
        self.assertEqual(frames[1][0], 0x80)
        self.assertEqual(frames[1][1], b"grpc-status:0\r\n")

    def test_text_mode_send_msg_error_round_trip(self):
        req = proto.encode(
            "SendMsg",
            {
                "devicepath": "/dev/null",
                "msg": bytes([0x80, 0x01]),
                "checksumtype": 0,
            },
        )
        status, hdrs, data = self.post("sendMsg", req, text=True)
        self.assertEqual(status, 200)
        frames, _ = parse_frames(decode_text_body(data))
        self.assertEqual(
            proto.decode("ResSend", frames[0][1]), {"err": "cant find path "}
        )

    def test_preflight_options_and_private_network(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        conn.request(
            "OPTIONS",
            "/driver.DriverGrpc/getVersion",
            headers={
                "Origin": ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-grpc-web,x-user-agent,grpc-timeout",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        resp = conn.getresponse()
        body = resp.read()
        hdrs = resp.getheaders()
        status = resp.status
        conn.close()
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(self.header(hdrs, "access-control-allow-origin"), ORIGIN)
        self.assertEqual(self.header(hdrs, "access-control-allow-credentials"), "true")
        allowed = self.header(hdrs, "access-control-allow-headers")
        self.assertIn("content-type", allowed)
        self.assertIn("x-grpc-web", allowed)
        methods = self.header(hdrs, "access-control-allow-methods")
        self.assertIn("POST", methods)
        self.assertEqual(self.header(hdrs, "access-control-max-age"), "86400")
        self.assertEqual(
            self.header(hdrs, "access-control-allow-private-network"), "true"
        )

    def test_db_rpcs_preserve_empty_key_bytes_and_missing_error(self):
        _, _, data = self.post(
            "insertDb",
            proto.encode(
                "InsertDb", {"dbpath": "CONFIG", "key": b"", "value": b"empty"}
            ),
        )
        frames, _ = parse_frames(data)
        self.assertEqual(proto.decode("ResSend", frames[0][1]), {})

        self.post(
            "insertDb",
            proto.encode(
                "InsertDb", {"dbpath": "CONFIG", "key": b"k", "value": b"value"}
            ),
        )
        _, _, data = self.post(
            "getAllKeysFromDb", proto.encode("GetAll", {"dbpath": "CONFIG"})
        )
        frames, _ = parse_frames(data)
        keys_msg = proto.decode("AllList", frames[0][1])
        self.assertEqual(keys_msg.get("data"), [b"", b"k"])
        # Empty repeated bytes must be on the wire as 0a 00.
        self.assertTrue(frames[0][1].startswith(b"\x0a\x00\x0a\x01k"))

        _, _, data = self.post(
            "getItemFromDb",
            proto.encode("GetItem", {"dbpath": "CONFIG", "key": b"missing"}),
        )
        frames, _ = parse_frames(data)
        self.assertEqual(
            proto.decode("Item", frames[0][1]),
            {"errStr": "can not find item"},
        )

        _, _, data = self.post(
            "getItemFromDb",
            proto.encode("GetItem", {"dbpath": "CONFIG", "key": b""}),
        )
        frames, _ = parse_frames(data)
        self.assertEqual(proto.decode("Item", frames[0][1]), {"value": b"empty"})

    def test_misc_unary_rpcs(self):
        # toggle + get microphone
        _, _, data = self.post("toggleMicrophoneMute", b"")
        frames, _ = parse_frames(data)
        self.assertEqual(proto.decode("ResSend", frames[0][1]), {})
        _, _, data = self.post("getMicrophoneMute", b"")
        frames, _ = parse_frames(data)
        self.assertEqual(
            proto.decode("MicrophoneMuteStatus", frames[0][1]), {"isMute": True}
        )
        self.post("muteMicrophone", proto.encode("MuteMicrophone", {"needMute": False}))
        _, _, data = self.post("getMicrophoneMute", b"")
        frames, _ = parse_frames(data)
        self.assertEqual(proto.decode("MicrophoneMuteStatus", frames[0][1]), {})
        # wireless lock
        status, _, data = self.post(
            "changeWirelessLoopStatus",
            proto.encode("WirelessLoopStatus", {"lock": True}),
        )
        self.assertEqual(status, 200)
        frames, _ = parse_frames(data)
        self.assertEqual(proto.decode("Empty", frames[0][1]), {})
        # weather fallback has the fields the old UI parses
        req = proto.encode("WeatherReq", {"language": "en", "address": "London"})
        _, _, data = self.post("getWeather", req)
        frames, _ = parse_frames(data)
        weather = proto.decode("WeatherRes", frames[0][1])
        payload = json.loads(weather["res"])
        self.assertNotEqual(payload["errcode"], "100")
        self.assertEqual(payload["errmsg"], "SUCCESS")
        self.assertEqual(payload["city"], "London")
        self.assertIn("temperature", payload["day"])
        self.assertIn("phrase", payload["day"])
        # setLightType / cleanDev
        _, _, data = self.post(
            "setLightType",
            proto.encode("SetLight", {"devicepath": "/dev/null", "lighttype": 2}),
        )
        frames, _ = parse_frames(data)
        self.assertEqual(proto.decode("Empty", frames[0][1]), {})
        _, _, data = self.post(
            "cleanDev", proto.encode("ReadMsg", {"devicepath": "/dev/null"})
        )
        frames, _ = parse_frames(data)
        self.assertEqual(
            proto.decode("ResSend", frames[0][1]), {"err": "cant find path "}
        )

    def test_watch_dev_list_streams_initial_snapshot_and_change(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        conn.request(
            "POST",
            "/driver.DriverGrpc/watchDevList",
            body=frame(proto.encode("Empty", {})),
            headers={
                "Content-Type": "application/grpc-web+proto",
                "X-Grpc-Web": "1",
                "Origin": ORIGIN,
            },
        )
        resp = conn.getresponse()
        self.addCleanup(conn.close)
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            self.header(resp.getheaders(), "content-type"),
            "application/grpc-web+proto",
        )
        self.assertEqual(self.header(resp.getheaders(), "transfer-encoding"), "chunked")

        def read_frame():
            head = resp.read(5)
            self.assertEqual(len(head), 5)
            flag = head[0]
            length = struct.unpack(">I", head[1:5])[0]
            payload = resp.read(length)
            self.assertEqual(len(payload), length)
            return flag, payload

        flag, payload = read_frame()
        self.assertEqual(flag, 0)
        initial = proto.decode("DeviceList", payload)
        self.assertEqual(initial.get("type", 0), 0)  # INIT omitted as proto3 default
        dongle0 = initial["devlistList"][0]["danglecommondev"]
        self.assertEqual(dongle0["keyboard"], {"empty": {}})
        self.assertEqual(dongle0["mouse"], {"empty": {}})

        self.assertTrue(self.bridge.poll_device(self.info.path) is None)
        flag, payload = read_frame()
        self.assertEqual(flag, 0)
        changed = proto.decode("DeviceList", payload)
        self.assertEqual(changed["type"], 3)
        dongle = changed["devlistList"][0]["danglecommondev"]
        self.assertEqual(dongle["mouseId"], 0x800008E8)
        self.assertEqual(
            dongle["mouse"]["status"], {"battery": 82, "isOnline": True}
        )

    def test_watch_dev_list_text_mode_stream_is_base64_per_frame(self):
        # Use an empty bridge so the initial DeviceList is the 5-byte empty
        # message; text-mode frames are independently base64 padded.
        empty_bridge = Bridge(
            discover_fn=lambda: [],
            transport_factory=lambda _info: None,
            data_dir=self.tmp.name,
            sleep=lambda _seconds: None,
            start=False,
        )
        self.addCleanup(empty_bridge.close)
        empty_service = Service(
            empty_bridge,
            system_info_fn=lambda: {"memTotal": 1000, "memUsed": 400},
            system_info_interval=0.02,
        )
        empty_server = GrpcWebServer(empty_service, host="127.0.0.1", port=0)
        empty_server.start()
        self.addCleanup(empty_server.stop)
        conn = http.client.HTTPConnection("127.0.0.1", empty_server.port, timeout=4)
        conn.request(
            "POST",
            "/driver.DriverGrpc/watchDevList",
            body=text_request_body(proto.encode("Empty", {})),
            headers={
                "Content-Type": "application/grpc-web-text",
                "Accept": "application/grpc-web-text",
                "X-Grpc-Web": "1",
                "Origin": ORIGIN,
            },
        )
        resp = conn.getresponse()
        self.addCleanup(conn.close)
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            self.header(resp.getheaders(), "content-type"),
            "application/grpc-web-text+proto",
        )
        # 5-byte frame -> 8 base64 chars (with one '=' pad).
        chunk = resp.read(8)
        self.assertEqual(chunk, b"AAAAAAA=")
        decoded = decode_text_body(chunk)
        flag, payload = parse_frames(decoded)[0][0]
        self.assertEqual(flag, 0)
        self.assertEqual(proto.decode("DeviceList", payload), {})

    def test_watch_system_info_stream(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        conn.request(
            "POST",
            "/driver.DriverGrpc/watchSystemInfo",
            body=frame(proto.encode("Empty", {})),
            headers={
                "Content-Type": "application/grpc-web+proto",
                "X-Grpc-Web": "1",
                "Origin": ORIGIN,
            },
        )
        resp = conn.getresponse()
        self.addCleanup(conn.close)
        self.assertEqual(resp.status, 200)
        head = resp.read(5)
        length = struct.unpack(">I", head[1:5])[0]
        payload = resp.read(length)
        info = proto.decode("SystemInfo", payload)
        self.assertEqual(info.get("memTotal"), 1000)
        self.assertEqual(info.get("memUsed"), 400)

    def test_unknown_method_and_get_health(self):
        status, hdrs, data = self.post("doesNotExist", b"")
        self.assertEqual(status, 200)
        self.assertEqual(self.header(hdrs, "grpc-status"), "12")
        self.assertEqual(data, b"")

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        conn.request("GET", "/health")
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertEqual(body, b"ok")


if __name__ == "__main__":
    unittest.main()

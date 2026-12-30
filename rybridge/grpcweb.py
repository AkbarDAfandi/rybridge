"""gRPC-Web HTTP/1.1 transport (binary and base64 text modes, server streams)."""

from __future__ import annotations

import base64
import logging
import select
import socket
import struct
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import proto
from .service import RpcError

log = logging.getLogger(__name__)

DATA_FLAG = 0x00
TRAILER_FLAG = 0x80


def frame(payload: bytes = b"", flag: int = DATA_FLAG) -> bytes:
    payload = bytes(payload)
    return struct.pack(">BI", flag, len(payload)) + payload


def parse_frames(data: bytes):
    """Split a gRPC-Web byte stream into ``(flag, payload)`` frames.

    Returns ``(frames, tail)`` where *tail* is any incomplete trailing bytes.
    """

    data = bytes(data)
    frames: list[tuple[int, bytes]] = []
    pos = 0
    while pos + 5 <= len(data):
        flag = data[pos]
        length = struct.unpack(">I", data[pos + 1 : pos + 5])[0]
        end = pos + 5 + length
        if end > len(data):
            break
        frames.append((flag, data[pos + 5 : end]))
        pos = end
    return frames, data[pos:]


def trailer_payload(status: int = 0, message: str | None = None) -> bytes:
    text = f"grpc-status:{int(status)}\r\n"
    if message:
        # gRPC's grpc-message header uses percent-encoding for non-ASCII and
        # whitespace characters.
        text += f"grpc-message:{urllib.parse.quote(message, safe='')}\r\n"
    return text.encode("utf-8")


def trailer_frame(status: int = 0, message: str | None = None) -> bytes:
    return frame(trailer_payload(status, message), TRAILER_FLAG)


class _BadRequest(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class GrpcWebHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "rybridge"
    sys_version = ""

    def log_message(self, fmt, *args):  # noqa: A003 - stdlib hook name
        log.debug("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------------
    # CORS helpers
    # ------------------------------------------------------------------
    def _send_cors_headers(self, preflight: bool = False) -> None:
        origin = self.headers.get("Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
        else:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Vary", "origin")
        self.send_header("Vary", "access-control-request-method")
        self.send_header("Vary", "access-control-request-headers")
        if not preflight:
            self.send_header(
                "Access-Control-Expose-Headers",
                "grpc-status,grpc-message,grpc-status-details-bin",
            )

    @staticmethod
    def _content_type(text: bool) -> str:
        return (
            "application/grpc-web-text+proto"
            if text
            else "application/grpc-web+proto"
        )

    def _is_text_request(self) -> bool:
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0]
        content_type = content_type.strip().lower()
        if content_type.startswith("application/grpc-web-text"):
            return True
        if not content_type:
            accept = (self.headers.get("Accept") or "").lower()
            return accept.startswith("application/grpc-web-text")
        return False

    # ------------------------------------------------------------------
    # HTTP methods
    # ------------------------------------------------------------------
    def do_OPTIONS(self) -> None:  # noqa: N802 - stdlib hook name
        self.send_response(200)
        self._send_cors_headers(preflight=True)
        requested_headers = self.headers.get("Access-Control-Request-Headers")
        if requested_headers:
            allowed_headers = requested_headers
        else:
            allowed_headers = "x-grpc-web,content-type,x-user-agent,grpc-timeout"
        self.send_header("Access-Control-Allow-Headers", allowed_headers)
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")
        if (
            self.headers.get("Access-Control-Request-Private-Network", "").lower()
            == "true"
        ):
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802 - stdlib hook name
        path = self.path.split("?", 1)[0]
        if path in ("/health", "/healthz", "/"):
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = b"not found"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    # ------------------------------------------------------------------
    # POST / RPC handling
    # ------------------------------------------------------------------
    def _read_request_body(self) -> bytes:
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            data = bytearray()
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    break
                size_part = line.split(b";", 1)[0].strip()
                try:
                    size = int(size_part, 16)
                except ValueError as exc:
                    raise _BadRequest(13, "Invalid chunked request body") from exc
                if size == 0:
                    while True:
                        trailer = self.rfile.readline(65536)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                chunk = self.rfile.read(size)
                if len(chunk) != size:
                    raise _BadRequest(13, "Truncated chunked request body")
                data.extend(chunk)
                terminator = self.rfile.read(2)
                if terminator not in (b"\r\n", b"\n\x00"):
                    # Some clients send only LF; not fatal for our framing.
                    pass
            return bytes(data)
        length_header = self.headers.get("Content-Length")
        if not length_header:
            return b""
        try:
            length = int(length_header)
        except ValueError as exc:
            raise _BadRequest(13, "Invalid Content-Length") from exc
        if length < 0:
            raise _BadRequest(13, "Invalid Content-Length")
        data = self.rfile.read(length)
        if len(data) != length:
            raise _BadRequest(13, "Truncated request body")
        return data

    def _extract_request_message(self, body: bytes, text: bool) -> bytes:
        if text:
            compact = b"".join(body.split())
            if not compact:
                return b""
            try:
                raw = base64.b64decode(compact, validate=True)
            except Exception as exc:
                raise _BadRequest(13, f"Invalid base64 request body: {exc}") from exc
        else:
            raw = body
        if not raw:
            return b""
        frames, tail = parse_frames(raw)
        if tail or not frames:
            raise _BadRequest(13, "Invalid gRPC-Web request frame")
        for flag, payload in frames:
            if flag == DATA_FLAG:
                return payload
        raise _BadRequest(13, "Missing gRPC-Web DATA frame")

    def _send_rpc_error(self, status: int, message: str, text: bool) -> None:
        self.send_response(200)
        self._send_cors_headers()
        self.send_header("Content-Type", self._content_type(text))
        self.send_header("grpc-status", str(int(status)))
        self.send_header(
            "grpc-message", urllib.parse.quote(message, safe="")
        )
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802 - stdlib hook name
        text = self._is_text_request()
        path = self.path.split("?", 1)[0]
        prefix = "/driver.DriverGrpc/"
        if not path.startswith(prefix) or len(path) <= len(prefix):
            body = b"not found"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        method = path[len(prefix) :]
        if "/" in method:
            self._send_rpc_error(12, f"Method not found: {method}", text)
            return
        service = self.server.service  # type: ignore[attr-defined]
        try:
            body = self._read_request_body()
            payload = self._extract_request_message(body, text)
        except _BadRequest as exc:
            self._send_rpc_error(exc.status, exc.message, text)
            return

        if not service.is_unary(method) and not service.is_stream(method):
            self._send_rpc_error(12, f"Method not found: {method}", text)
            return

        try:
            request_type = service.request_type(method)
            req = proto.decode(request_type, payload) if payload else {}
        except (proto.ProtoError, RpcError) as exc:
            message = getattr(exc, "message", str(exc))
            status = getattr(exc, "status", 13)
            self._send_rpc_error(status, message, text)
            return

        if service.is_unary(method):
            self._handle_unary(service, method, req, text)
        else:
            self._handle_stream(service, method, req, text)

    def _handle_unary(self, service, method: str, req: dict, text: bool) -> None:
        try:
            response = service.call_unary(method, req)
            response_type = service.response_type(method)
            encoded = proto.encode(response_type, response)
        except RpcError as exc:
            self._send_rpc_error(exc.status, exc.message, text)
            return
        except proto.ProtoError as exc:
            self._send_rpc_error(13, str(exc), text)
            return
        except Exception as exc:  # pragma: no cover - defensive boundary
            log.exception("unary RPC %s failed", method)
            self._send_rpc_error(2, str(exc), text)
            return
        frames = [frame(encoded, DATA_FLAG), trailer_frame(0)]
        if text:
            body = b"".join(base64.b64encode(part) for part in frames)
        else:
            body = b"".join(frames)
        try:
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", self._content_type(text))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _make_is_closed(self):
        connection = self.connection

        def is_closed() -> bool:
            if connection is None:
                return True
            try:
                readable, _, _ = select.select([connection], [], [], 0)
            except (OSError, ValueError):
                return True
            if readable:
                try:
                    data = connection.recv(1, socket.MSG_PEEK)
                except BlockingIOError:
                    return False
                except OSError:
                    return True
                if data == b"":
                    return True
            return False

        return is_closed

    def _write_http_chunk(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):X}\r\n".encode("ascii"))
        self.wfile.write(data)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def _handle_stream(self, service, method: str, req: dict, text: bool) -> None:
        is_closed = self._make_is_closed()
        generator = None
        try:
            generator = service.open_stream(method, req, is_closed)
            response_type = service.response_type(method)
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", self._content_type(text))
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.flush()

            ended_by_client = False
            while True:
                if is_closed():
                    ended_by_client = True
                    break
                try:
                    message = next(generator)
                except StopIteration:
                    break
                encoded = proto.encode(response_type, message)
                wire = frame(encoded, DATA_FLAG)
                if text:
                    wire = base64.b64encode(wire)
                self._write_http_chunk(wire)

            if not ended_by_client and not is_closed():
                trailer = trailer_frame(0)
                if text:
                    trailer = base64.b64encode(trailer)
                self._write_http_chunk(trailer)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except Exception as exc:  # pragma: no cover - defensive boundary
            log.exception("stream RPC %s failed", method)
        finally:
            if generator is not None:
                try:
                    generator.close()
                except Exception:
                    pass


class _GrpcHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False
    request_queue_size = 64

    def __init__(self, server_address, service):
        self.service = service
        super().__init__(server_address, GrpcWebHandler)


class GrpcWebServer:
    def __init__(self, service, host: str = "127.0.0.1", port: int = 3814):
        self.service = service
        self.httpd = _GrpcHttpServer((host, port), service)
        self.host = self.httpd.server_address[0]
        self.port = self.httpd.server_address[1]
        self._thread: threading.Thread | None = None
        self._stopped = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="rybridge-http",
            daemon=True,
        )
        self._thread.start()

    def serve_forever(self) -> None:
        self.httpd.serve_forever(poll_interval=0.05)

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        thread = self._thread
        if thread is not None and thread.is_alive():
            try:
                self.httpd.shutdown()
            except Exception:
                pass
        try:
            self.httpd.server_close()
        except Exception:
            pass
        if (
            thread is not None
            and thread is not threading.current_thread()
            and thread.is_alive()
        ):
            thread.join(timeout=2.0)

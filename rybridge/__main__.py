"""Command-line entry point for the Linux RongYuan mouse bridge."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from pathlib import Path

from .bridge import Bridge
from .devices import DeviceTable, discover_hidraw
from .fake import (
    FakeDongleTransport,
    FakePlainTransport,
    make_fake_dongle_info,
    make_fake_plain_info,
)
from .grpcweb import GrpcWebServer
from .service import Service

log = logging.getLogger("rybridge")


def default_data_dir() -> str:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return str(base / "rybridge")


def _build_fake(flavor: str):
    if flavor == "dongle":
        info = make_fake_dongle_info()
        fake = FakeDongleTransport(
            mouse={"id": 0x800008E8, "online": True, "ready": True, "battery": 82}
        )
    elif flavor == "mouse24":
        info = make_fake_plain_info(
            path="/dev/fake-mouse24", vid=0x3151, pid=0x4026
        )
        fake = FakePlainTransport(
            is24=True, model_id=2280, battery=55, online=True
        )
    elif flavor == "wired":
        info = make_fake_plain_info(
            path="/dev/fake-wired", vid=0x3151, pid=0x4017
        )
        fake = FakePlainTransport(
            is24=False, model_id=1936, battery=100, online=True
        )
    else:  # pragma: no cover - argparse restricts choices
        raise ValueError(flavor)
    return [info], lambda _info: fake


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rybridge",
        description=(
            "Linux HID bridge for the RongYuan/ROYUAN mouse web configurator "
            "(gRPC-Web on 127.0.0.1:3814)."
        ),
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="listen address (default: 127.0.0.1; keep local for safety)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=3814,
        help="listen port (default: 3814)",
    )
    parser.add_argument(
        "--data-dir",
        default=default_data_dir(),
        help="directory for the local key/value databases",
    )
    parser.add_argument(
        "--fake",
        nargs="?",
        const="dongle",
        choices=("dongle", "mouse24", "wired"),
        help="use a virtual device instead of /dev/hidraw (default: dongle)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=2.0,
        help="status polling interval in seconds (default: 2.0)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="enable debug logging",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.fake:
        infos, transport_factory = _build_fake(args.fake)
        discover_fn = lambda: infos
    else:
        table = DeviceTable()
        discover_fn = lambda: discover_hidraw(table=table)
        transport_factory = None

    bridge = Bridge(
        discover_fn=discover_fn,
        transport_factory=transport_factory,
        data_dir=args.data_dir,
        start=False,
        poll_interval=args.poll_interval,
    )
    try:
        bridge.scan_once()
    except Exception:
        log.exception("initial device scan failed")
    service = Service(bridge)
    try:
        server = GrpcWebServer(service, host=args.host, port=args.port)
    except OSError as exc:
        log.error("cannot listen on %s:%s: %s", args.host, args.port, exc)
        bridge.close()
        return 1

    stop_event = threading.Event()

    def _handle_signal(_signum, _frame):
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    server.start()
    bridge.start()
    origin = f"http://{args.host}:{args.port}"
    log.info(
        "rybridge listening on %s (devices: %d%s)",
        origin,
        len(bridge.snapshot()),
        f", fake={args.fake}" if args.fake else "",
    )
    if not args.fake:
        log.info(
            "open https://iotdriver.gearhub.top/ in a browser; if no devices "
            "appear check hidraw permissions (see udev/70-rybridge.rules)"
        )
    try:
        while not stop_event.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        bridge.close()
        server.stop()
        log.info("rybridge stopped")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

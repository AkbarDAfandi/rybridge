# rybridge — Linux bridge for https://iotdriver.gearhub.top/

`rybridge` is a from-scratch Python 3 (stdlib-only) Linux bridge for the
**https://iotdriver.gearhub.top/** web configurator (mirror
`https://iotdriver.qmk.top/`), replacing the Windows `iot_driver.exe` helper
installed by `iot_v222.exe` (RongYuan / ROYUAN driver platform). It exposes the
same local gRPC-Web service on `http://127.0.0.1:3814` so supported USB wired,
2.4G dongle, and Bluetooth mice/keyboards can be configured from Linux.

The supplied Windows installer is not modified; it was only analysed to recover
the protocol, protobuf schema, and embedded device table. No code from
MonkeyWrench is copied; only protocol facts documented publicly were used.

## Disclaimer

This project was created using reverse engineering (via Reverse Engineer
Anything) to unpack and inspect the original Windows driver purely because a
working Linux driver is not provided by the manufacturer. It is built and tested against a **MYNK Gozo E**; other devices listed in `rybridge/devices.toml` may work but have not all
been verified on real hardware. This project is unofficial and not affiliated
with or endorsed by MYNK, GearHub, or RongYuan/ROYUAN.

## Features

- gRPC-Web server on `127.0.0.1:3814` (binary `application/grpc-web+proto` and
  browser text mode `application/grpc-web-text`), CORS/preflight, chunked
  server streams.
- All 21 `driver.DriverGrpc` RPCs: device send/read, raw feature reports,
  device-list watch, vendor watch, system info watch, OTA progress stub, local
  persistent key/value databases, version, weather fallback, microphone mute
  state, lighting no-op, and wireless-polling lock.
- HID transport over `/dev/hidrawN`:
  - USB wired and 2.4G feature reports (`HIDIOCSFEATURE` / `HIDIOCGFEATURE`
    with the leading report-ID byte).
  - Bluetooth (BLE) report-6 input/output framing over BlueZ HOGP/UHID hidraw
    nodes (`0x55` command envelope and `0x77`/`0x88` battery/sleep queries).
- Device discovery driven by the tables extracted from the Windows driver
  (`rybridge/devices.toml`), matching USB report-descriptor/interface rows and
  multi-collection Bluetooth vendor rows (`0xff55:0x0202`, `0xff66:0x0202`).
- USB wired, 2.4G dongle (`dongle_common`), and Bluetooth devices, including
  status/battery polling, online state, and checksum framing.
- Fake-device demo mode for testing without hardware or hidraw permissions.

## Requirements

- Linux with `/dev/hidraw*` (kernel `hidraw`; `uhid` / BlueZ `input` plugin
  for Bluetooth devices).
- Python 3.11+ (tested on 3.14; only the standard library is used).

## Quick install (recommended)

Run one script as your normal desktop user (it uses `sudo` only for the udev
rule; no `pip`, virtualenvs, or internet access required):

```sh
sh install.sh
```

This:
1. Installs the stdlib-only package to `~/.local/lib/rybridge` and the launcher
   to `~/.local/bin/rybridge`.
2. Installs `/etc/udev/rules.d/70-rybridge.rules` via
   `tools/install-udev.sh` so your user can access supported USB and Bluetooth
   (UHID `HID_ID` bus `0005`) hidraw nodes without running the bridge as root.
3. Installs, enables, and starts the systemd user service
   `~/.config/systemd/user/rybridge.service`.

Then:
- For **Bluetooth**, pair and connect your device in BlueZ first.
- For **USB/2.4G**, reconnect the mouse/dongle if permissions do not update
  immediately.
- Open `https://iotdriver.gearhub.top/` (or `https://iotdriver.qmk.top/`) in
  your browser.

Useful flags:
- `sh install.sh --skip-udev` — skip installing the udev rule (no `sudo`).
- `sh install.sh --skip-service` — skip creating/starting the systemd user
  service.
- `sh install.sh --uninstall` — remove the installed files, user service, and
  udev rule (keeps saved device settings in `~/.local/share/rybridge`).

## Quick start (demo, no hardware)

```sh
python3 -m rybridge --fake
```

This starts the bridge on `http://127.0.0.1:3814` with one simulated
`dongle_common` mouse (battery 82, online). Open
`https://iotdriver.gearhub.top/` in a browser and the simulated device should
appear. `--fake mouse24` and `--fake wired` simulate plain 2.4G and wired
devices.

## Manual run & troubleshooting

To run directly from this repository instead of using the background service:

```sh
sh tools/install-udev.sh   # once, sudo required
python3 -m rybridge
```

Options: `--host` (default `127.0.0.1`), `--port` (`3814`),
`--data-dir` (default `$XDG_DATA_HOME/rybridge` or
`~/.local/share/rybridge`), `--poll-interval` (`2.0`), `-v` for debug logs.
Keep the default loopback address; the service has no authentication and is
meant only for the local machine. Browsers require the web page origin to be
allowed; CORS headers are echoed/configured as the Windows bridge does.

If no device appears:
- Check the service log with `journalctl --user -u rybridge -f`, or run
  `rybridge -v` after stopping the service (`systemctl --user stop rybridge`).
- Check hidraw permissions and descriptors:

  ```sh
  ls -l /dev/hidraw*
  cat /sys/class/hidraw/hidraw*/device/uevent
  ```

- Verify the device's vendor/interface is in `rybridge/devices.toml` and that
  the hidraw node is readable/writable by your user. Only the vendor
  interface is opened by the bridge.

## Architecture

| Module | Purpose |
| --- | --- |
| `rybridge/proto.py` | Schema-driven protobuf3 wire codec using `schema.json` (lower-camel field names matching the generated JS). |
| `rybridge/hid.py` | Frame builder/checksums (BIT7, BIT8, NONE), `HidrawTransport` (`fcntl.ioctl`), and `HidrawBleTransport` (report-6 input/output for BLE). |
| `rybridge/devices.py` | Report-descriptor parser, device-table classifier (USB + BLE), sysfs hidraw discovery. |
| `rybridge/bridge.py` | Device registry, polling thread, dongle/plain/BLE protocol state machines, RPC operations, snapshot + devlist subscriptions. |
| `rybridge/storage.py` | Per-`dbpath` persistent JSON key/value store with base64 keys/values and raw-byte ordering. |
| `rybridge/fake.py` | Virtual transports for tests and `--fake` demo. |
| `rybridge/systeminfo.py` | Linux `/proc` and `/sys` collectors for `watchSystemInfo`. |
| `rybridge/service.py` | `driver.DriverGrpc` RPC dispatch and stream generators. |
| `rybridge/grpcweb.py` | Threaded HTTP/1.1 gRPC-Web server, framing, base64 text mode, CORS, chunked streams. |
| `rybridge/__main__.py` | CLI entry point. |

Wire formats and protocol details are documented in the code and tests.

## Testing

```sh
python3 -m unittest discover -s tests -v
```

The suite uses only `unittest` and fake transports/HTTP clients; no hardware,
root permissions, or third-party Python packages are required.

## Known limitations

- **Bluetooth support scope:**
  - The bridge uses BlueZ's HOGP/UHID hidraw node and does not handle pairing,
    scanning, or connecting; pair and connect the device in BlueZ first.
  - All 45 BLE rows in `rybridge/devices.toml` are recognized (`40` using
    `0xff55:0x0202`, `5` using `0xff66:0x0202`). Only the GearHub report-6
    protocol is implemented; `0xff66:0x0202` rows remain unverified until
    tested on real hardware.
  - Battery percentage only (charging state is unknown).
  - The stored Bluetooth polling rate is not a guarantee of the physical BLE
    input report rate.
- **USB vendor interrupt streams are not implemented.**
- **Microphone mute** is tracked in-process for `toggleMicrophoneMute` /
  `muteMicrophone` / `getMicrophoneMute`; it does not call PipeWire/PulseAudio.
  The old UI mainly expects a successful boolean/empty response.
- **Weather** returns a local fallback JSON (valid shape and error code
  non-`100`/`SUCCESS`) instead of fetching a remote weather API. The UI falls
  back to its own display when the API is unavailable.
- **`setLightType`** is accepted as a no-op (matches observed Windows bridge
  behaviour when no screen/light is present). Lighting is otherwise driven
  through feature-report RPCs.
- **`upgradeOTAGATT`** reports an unsupported error on its progress stream.
- **Platform settings** are constants: `getVersion` reports version `225`,
  the minimum required by the current official single-port web UI (the
  supplied Windows bridge reports `222` and is blocked by that UI), plus the
  timestamp recorded from the verified Windows bridge. The version string is
  not read from the Windows installer at runtime.
- Supported device VIDs are matched across all hidraw interfaces of those
  vendors in the udev rule, since hidraw udev cannot filter by HID usage page.
  The bridge itself only classifies/opens the matching vendor usage interface.
- The old configurator predates the newer multi-port `gearhub.top` agent
  (ports 6015/3838/3839/3840/3850); this bridge intentionally implements the
  single-port `3814` API used by the old UI.

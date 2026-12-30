# rybridge — Linux bridge for https://iotdriver.gearhub.top/

`rybridge` is a from-scratch Python 3 (stdlib-only) Linux bridge for the
**https://iotdriver.gearhub.top/** web configurator (mirror
`https://iotdriver.qmk.top/`) — a Linux alternative to the Windows
`iot_driver.exe` / `iot_v222.exe` helper (GearHub / RongYuan / ROYUAN driver
platform). If the web driver says it cannot connect to the local driver on port
`3814`, run this bridge to expose the same local gRPC-Web service on
`http://127.0.0.1:3814` for supported USB wired, 2.4G dongle, and Bluetooth
mice/keyboards (including the **MYNK Gozo E**).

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

Clone and run the one-command installer as your normal desktop user (it uses
`sudo` only for the udev rule; no `pip`, virtualenvs, or internet access
required):

```sh
git clone https://github.com/AkbarDAfandi/rybridge.git && cd rybridge && sh install.sh
```

Or if you already cloned the repo:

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

## Supported devices (`VID:PID`)

Match your device with `lsusb` (USB/2.4G) or `cat /sys/class/hidraw/hidraw*/device/uevent` (`HID_ID` for Bluetooth). Currently verified on real hardware: **MYNK Gozo E** (`3151:4027` 2.4G dongle, `3151:4028` Bluetooth).

If you test another device (working or not), please open an issue with your device name, connection mode (USB / 2.4G / Bluetooth), and `lsusb` or `HID_ID` output.

<details>
<summary>All <code>VID:PID</code> pairs listed in <code>rybridge/devices.toml</code></summary>

**USB wired / 2.4G dongle (205):**
`006f:fd10`, `0461:4002`, `0461:4003`, `046a:0099`, `046a:012d`, `046a:012f`, `046a:0141`, `05ac:024f`, `0738:0a12`, `0738:bc11`, `0db0:197e`, `0db0:ebbe`, `117f:4002`, `117f:4003`, `145f:0376`, `145f:0379`, `25a7:2301`, `25a7:2302`, `25a7:2303`, `25a7:2420`, `25a7:2422`, `25aa:2005`, `25aa:2006`, `25aa:2007`, `25aa:2008`, `25aa:4005`, `25aa:4006`, `25aa:4007`, `25aa:4008`, `25aa:8002`, `2717:87b1`, `2ea8:2124`, `3151:4002`, `3151:4003`, `3151:4007`, `3151:4008`, `3151:400b`, `3151:4010`, `3151:4011`, `3151:4014`, `3151:4015`, `3151:4017`, `3151:4018`, `3151:401b`, `3151:401e`, `3151:4021`, `3151:4022`, `3151:4026`, `3151:4027`, `3151:402a`, `3151:402d`, `3151:402f`, `3151:4035`, `3151:4038`, `3151:403a`, `3151:403c`, `3151:5002`, `3151:5006`, `3151:5007`, `3151:5008`, `3151:5009`, `3151:500a`, `3151:5020`, `3151:5021`, `3151:5025`, `3151:5026`, `3151:5029`, `3151:502b`, `3151:502c`, `3151:502d`, `3151:502e`, `3151:502f`, `3151:5030`, `3151:5031`, `3151:5032`, `3151:5033`, `3151:5035`, `3151:5037`, `3151:5038`, `3151:503a`, `3151:503d`, `3151:503f`, `3151:5040`, `3151:5041`, `3151:5042`, `3151:5043`, `3151:5045`, `3151:504b`, `3151:504c`, `3151:504e`, `3151:504f`, `3151:5050`, `3151:5052`, `3151:5054`, `3151:5055`, `3151:5056`, `3151:5058`, `3151:505a`, `315f:502f`, `331a:3010`, `331a:5023`, `342d:e3d7`, `342d:e3d8`, `342d:e3d9`, `342d:e3da`, `342d:e3db`, `342d:e3dc`, `342d:e3dd`, `342d:e3de`, `342d:e3df`, `342d:e3e0`, `342d:e3e1`, `342d:e3e2`, `342d:e3e6`, `342d:e3e7`, `342d:e3e8`, `342d:e3ec`, `342d:e3ed`, `342d:e3ee`, `342d:e3ef`, `342d:e3f0`, `342d:e3f1`, `342d:e3f2`, `342d:e3f3`, `342d:e3f4`, `342d:e3f5`, `342d:e3f6`, `342d:e3f7`, `342d:e3fb`, `342d:e3fc`, `342d:e3fd`, `347a:a301`, `347a:a302`, `347a:a304`, `347a:a305`, `374a:a204`, `374a:a205`, `374a:a213`, `374a:a216`, `374a:a217`, `374a:a219`, `374a:a220`, `374a:a222`, `374a:a223`, `374a:a225`, `374a:a226`, `374a:a228`, `374a:a229`, `374a:a231`, `374a:a232`, `374a:a233`, `374a:a234`, `374a:a236`, `374a:a237`, `374a:a242`, `374a:a250`, `374a:a251`, `374a:a260`, `374a:a262`, `374a:a263`, `374a:a264`, `374a:a310`, `374a:a311`, `374a:a313`, `374a:a314`, `374a:a318`, `374a:a319`, `374a:a321`, `374a:a322`, `374a:a328`, `374a:a329`, `3794:b310`, `3794:b311`, `3794:b312`, `3794:b313`, `3794:b315`, `3794:b317`, `3794:b319`, `3794:b31a`, `3794:b31b`, `3794:b330`, `3794:b331`, `3794:b332`, `3794:b333`, `3794:b335`, `3794:b337`, `3794:b339`, `3794:b33a`, `3794:b33b`, `379a:1803`, `379a:1804`, `379a:1806`, `379a:1807`, `38a9:0000`, `38a9:0002`, `38a9:0006`, `38ee:0000`, `38ee:0001`, `38ee:0002`, `38ee:0003`, `38ee:0009`, `38ee:000a`, `391d:1004`, `391d:1a04`, `391d:2001`

**Bluetooth BLE — `0xff55:0x0202` (40):**
`0687:012d`, `145f:0376`, `3151:4013`, `3151:401c`, `3151:401f`, `3151:4023`, `3151:4028`, `3151:402c`, `3151:4037`, `3151:5004`, `3151:5027`, `3151:503c`, `3151:5051`, `342d:e3e3`, `342d:e3e4`, `342d:e3e5`, `342d:e3f8`, `342d:e3f9`, `342d:e3fa`, `347a:a303`, `347a:a306`, `374a:a207`, `374a:a218`, `374a:a221`, `374a:a224`, `374a:a227`, `374a:a230`, `374a:a235`, `374a:a238`, `374a:a252`, `374a:a261`, `374a:a312`, `374a:a315`, `374a:a320`, `374a:a323`, `374a:a330`, `379a:1805`, `379a:1808`, `38a9:0001`, `391d:1006`

**Bluetooth BLE — `0xff66:0x0202` (5, unverified):**
`3151:4012`, `3151:401d`, `3151:4020`, `3151:4024`, `374a:a206`

**Boot / bootloader mode (41):**
`0461:4001`, `046a:012e`, `046a:0130`, `0c45:7040`, `25a7:2300`, `25aa:2009`, `25aa:200a`, `25aa:200b`, `25aa:200c`, `25aa:4009`, `25aa:400a`, `25aa:400b`, `25aa:400c`, `25aa:8003`, `3151:4001`, `3151:400a`, `3151:400d`, `3151:4016`, `3151:4019`, `3151:401a`, `3151:4025`, `3151:4029`, `3151:402b`, `3151:402e`, `3151:4036`, `3151:4039`, `3151:403b`, `3151:5001`, `3151:5024`, `3151:5028`, `3151:502a`, `3151:5036`, `3151:5039`, `3151:503b`, `3151:503e`, `3151:5044`, `3151:5046`, `3151:504d`, `3151:5057`, `3151:5059`, `3151:505b`

</details>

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

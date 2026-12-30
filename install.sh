#!/bin/sh
# One-command setup for rybridge (Linux bridge for https://iotdriver.gearhub.top/).
#
# Installs the stdlib-only Python package into ~/.local/lib/rybridge, creates
# ~/.local/bin/rybridge, installs the USB + Bluetooth hidraw udev rule (using
# sudo), and enables/starts the systemd user service.
#
# Run as your normal desktop user (not sudo):
#   sh install.sh
#
# Options:
#   --skip-udev     Do not install /etc/udev/rules.d/70-rybridge.rules
#   --skip-service  Do not install or enable the systemd user service
#   --uninstall     Remove rybridge files, user service, and udev rule
#   -h, --help      Show this help message
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SKIP_UDEV=0
SKIP_SERVICE=0
UNINSTALL=0

for arg in "$@"; do
    case "$arg" in
        --skip-udev) SKIP_UDEV=1 ;;
        --skip-service) SKIP_SERVICE=1 ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help)
            sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            echo "Run with --help for usage." >&2
            exit 2
            ;;
    esac
done

INSTALL_DIR=${RYBRIDGE_INSTALL_DIR:-"$HOME/.local/lib/rybridge"}
BIN_DIR=${RYBRIDGE_BIN_DIR:-"$HOME/.local/bin"}
BIN_PATH="$BIN_DIR/rybridge"
CONFIG_HOME=${XDG_CONFIG_HOME:-"$HOME/.config"}
UNIT_DIR="$CONFIG_HOME/systemd/user"
UNIT_PATH="$UNIT_DIR/rybridge.service"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/rybridge"

if [ "$UNINSTALL" -eq 1 ]; then
    if command -v systemctl >/dev/null 2>&1 && [ -f "$UNIT_PATH" ]; then
        systemctl --user disable --now rybridge.service >/dev/null 2>&1 || true
    fi
    rm -f "$UNIT_PATH" "$BIN_PATH"
    rm -rf "$INSTALL_DIR"
    if command -v systemctl >/dev/null 2>&1; then
        systemctl --user daemon-reload >/dev/null 2>&1 || true
    fi
    if [ "$SKIP_UDEV" -eq 0 ] && [ -f /etc/udev/rules.d/70-rybridge.rules ]; then
        if [ "$(id -u)" -eq 0 ]; then
            rm -f /etc/udev/rules.d/70-rybridge.rules
            command -v udevadm >/dev/null 2>&1 && udevadm control --reload-rules || true
        else
            sudo rm -f /etc/udev/rules.d/70-rybridge.rules
            command -v udevadm >/dev/null 2>&1 && sudo udevadm control --reload-rules || true
        fi
    fi
    echo "Uninstalled rybridge (saved device settings kept in $DATA_DIR)."
    exit 0
fi

# 1. Verify Python 3.11+
if ! command -v python3 >/dev/null 2>&1; then
    echo "Error: python3 not found. Please install Python 3.11 or newer." >&2
    exit 1
fi
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
    echo "Error: Python 3.11 or newer is required (found $(python3 --version))." >&2
    exit 1
fi
PYTHON_BIN=$(command -v python3)

# 2. Check repo files exist
if [ ! -d "$HERE/rybridge" ] || [ ! -f "$HERE/rybridge/__main__.py" ]; then
    echo "Error: could not find rybridge package next to $0." >&2
    exit 1
fi

# 3. Copy package files (stdlib-only, no pip/setuptools/network needed)
STAGE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/rybridge-install.XXXXXX")
trap 'rm -rf "$STAGE_DIR"' EXIT
mkdir -p "$STAGE_DIR/rybridge"
cp "$HERE"/rybridge/*.py "$HERE/rybridge/schema.json" "$HERE/rybridge/devices.toml" "$STAGE_DIR/rybridge/"

mkdir -p "$INSTALL_DIR" "$BIN_DIR"
rm -rf "$INSTALL_DIR/rybridge"
mv "$STAGE_DIR/rybridge" "$INSTALL_DIR/rybridge"

# Escape single quotes for safe embedding in the generated launcher script.
esc_install_dir=$(printf '%s' "$INSTALL_DIR" | sed "s/'/'\\\\''/g")
esc_python_bin=$(printf '%s' "$PYTHON_BIN" | sed "s/'/'\\\\''/g")

cat > "$BIN_PATH" <<EOF
#!/bin/sh
PYTHONPATH='$esc_install_dir' exec '$esc_python_bin' -m rybridge "\$@"
EOF
chmod 0755 "$BIN_PATH"
echo "Installed rybridge to $INSTALL_DIR and launcher to $BIN_PATH"

# 4. Install USB + Bluetooth hidraw udev rule
if [ "$SKIP_UDEV" -eq 0 ]; then
    if [ ! -f "$HERE/tools/install-udev.sh" ]; then
        echo "Error: missing $HERE/tools/install-udev.sh" >&2
        exit 1
    fi
    sh "$HERE/tools/install-udev.sh"
else
    echo "Skipped udev rule installation (--skip-udev)."
fi

# 5. Install and enable systemd user service
if [ "$SKIP_SERVICE" -eq 0 ]; then
    if command -v systemctl >/dev/null 2>&1; then
        mkdir -p "$UNIT_DIR"
        # Quote ExecStart path so spaces in HOME/RYBRIDGE_BIN_DIR work cleanly.
        esc_bin_path=$(printf '%s' "$BIN_PATH" | sed 's/\\/\\\\/g; s/"/\\"/g')
        cat > "$UNIT_PATH" <<EOF
[Unit]
Description=Linux bridge for https://iotdriver.gearhub.top/ (gRPC-Web)
After=graphical-session.target

[Service]
ExecStart="$esc_bin_path"
Restart=on-failure

[Install]
WantedBy=default.target
EOF
        if systemctl --user daemon-reload >/dev/null 2>&1 \
            && systemctl --user enable rybridge.service >/dev/null 2>&1 \
            && systemctl --user restart rybridge.service >/dev/null 2>&1; then
            echo "Enabled and started systemd user service: $UNIT_PATH"
        else
            echo "Wrote systemd user service to $UNIT_PATH, but could not start it automatically."
            echo "Start it manually with: systemctl --user enable --now rybridge.service"
        fi
    else
        echo "systemctl not found; skipping user service setup."
        echo "Start manually with: $BIN_PATH"
    fi
else
    echo "Skipped systemd user service setup (--skip-service)."
fi

case ":${PATH:-}:" in
    *":$BIN_DIR:"*) ;;
    *)
        echo "Note: $BIN_DIR is not in your PATH. Run \"$BIN_PATH\" or add $BIN_DIR to PATH."
        ;;
esac

echo
echo "Setup complete!"
echo "1. If using Bluetooth, pair and connect your device in BlueZ first."
echo "2. If using USB/2.4G, reconnect your mouse/dongle if permissions do not apply immediately."
echo "3. Open https://iotdriver.gearhub.top/ in your browser."


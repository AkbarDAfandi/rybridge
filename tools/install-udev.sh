#!/bin/sh
# Install the hidraw udev rule so the logged-in desktop user can access the
# supported mouse/dongle vendor feature-report interfaces without running the
# bridge as root.
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
RULE_DIR=${1:-/etc/udev/rules.d}
# Must sort before 73-seat-late.rules, which applies TAG+="uaccess" ACLs.
# A 99-* rule adds the tag too late and leaves hidraw nodes root-only.
RULE_FILE="$RULE_DIR/70-rybridge.rules"
LEGACY_RULE="$RULE_DIR/99-rybridge.rules"

if [ "$(id -u)" -eq 0 ]; then
    SUDO=
else
    SUDO=sudo
fi

$SUDO install -m 0644 "$HERE/udev/70-rybridge.rules" "$RULE_FILE"
if [ -f "$LEGACY_RULE" ]; then
    $SUDO rm -f "$LEGACY_RULE"
fi
if command -v udevadm >/dev/null 2>&1; then
    $SUDO udevadm control --reload-rules
    # Re-run add events so existing hidraw nodes get the session ACL.
    $SUDO udevadm trigger --action=add --subsystem-match=hidraw
fi
echo "Installed $RULE_FILE"
echo "Reconnect the mouse/dongle if the /dev/hidraw* permissions do not change immediately."

#!/usr/bin/env bash
# Give an RTL-SDR dongle a fixed serial so the hub knows which is which.
# Plug in ONLY the dongle you want to label, then run:
#   sudo tools/set-serial.sh 00000101    # road dongle
#   sudo tools/set-serial.sh 00000102    # party dongle
# Unplug and replug it afterwards. Serials must match channels.yaml.
set -euo pipefail
SERIAL=${1:?usage: set-serial.sh SERIAL (8 digits)}
[[ "$SERIAL" =~ ^[0-9]{8}$ ]] || { echo "serial must be 8 digits"; exit 1; }
n=$(rtl_test -t 2>&1 | grep -c "^  [0-9]*:" || true)
[ "$n" = "1" ] || { echo "plug in exactly one dongle (found $n)"; exit 1; }
systemctl stop camphub-recorder 2>/dev/null || true
rtl_eeprom -d 0 -s "$SERIAL" <<< "y"
echo "Done. Unplug and replug the dongle, then: sudo systemctl start camphub-recorder"

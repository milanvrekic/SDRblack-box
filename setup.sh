#!/usr/bin/env bash
# Camp radio hub installer for Raspberry Pi OS Lite 64-bit (Bookworm) on a Pi 5.
#
#   git clone https://github.com/milanvrekic/SDRblack-box && cd SDRblack-box
#   sudo ./setup.sh                     # everything except the hotspot
#   sudo ./setup.sh --hotspot "pass"    # also make the Pi a Wi-Fi hotspot (CampHub)
#   sudo ./setup.sh --rtc-charge        # only with the official RECHARGEABLE RTC battery
#
# Safe to run again after a git pull: it updates code and keeps /etc/camphub.
set -euo pipefail

HOTSPOT_PASS=""
RTC_CHARGE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --hotspot) HOTSPOT_PASS="${2:?--hotspot needs a password of 8+ characters}"; shift 2 ;;
    --rtc-charge) RTC_CHARGE=1; shift ;;
    *) echo "unknown option $1"; exit 1 ;;
  esac
done

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
REPO="$(cd "$(dirname "$0")" && pwd)"
APP=/opt/camphub
DATA=/var/lib/camphub
ETC=/etc/camphub
SRC=/opt/src
JOBS=$(nproc)
step() { echo; echo "==> $*"; }

step "System packages"
apt-get update
apt-get install -y git cmake build-essential pkg-config ffmpeg sqlite3 rsync \
  python3-venv python3-dev libusb-1.0-0-dev libconfig++-dev libmp3lame-dev \
  libshout3-dev libfftw3-dev i2c-tools gpsd gpsd-clients chrony avahi-daemon curl
# The packaged librtlsdr does not support the RTL-SDR Blog V4; we build the Blog fork.
apt-get remove -y librtlsdr-dev librtlsdr0 rtl-sdr 2>/dev/null || true

step "RTL-SDR Blog drivers"
mkdir -p "$SRC"
if [ ! -d "$SRC/rtl-sdr-blog" ]; then git clone --depth 1 https://github.com/rtlsdrblog/rtl-sdr-blog "$SRC/rtl-sdr-blog"; fi
cmake -S "$SRC/rtl-sdr-blog" -B "$SRC/rtl-sdr-blog/build" -DINSTALL_UDEV_RULES=ON -DDETACH_KERNEL_DRIVER=ON
make -C "$SRC/rtl-sdr-blog/build" -j"$JOBS" install
ldconfig
echo "blacklist dvb_usb_rtl28xxu" > /etc/modprobe.d/blacklist-rtlsdr.conf

step "RTLSDR-Airband"
if [ ! -d "$SRC/RTLSDR-Airband" ]; then git clone --depth 1 https://github.com/rtl-airband/RTLSDR-Airband "$SRC/RTLSDR-Airband"; fi
cmake -S "$SRC/RTLSDR-Airband" -B "$SRC/RTLSDR-Airband/build" -DNFM=ON -DRTLSDR=ON -DSOAPYSDR=OFF -DPULSEAUDIO=OFF
make -C "$SRC/RTLSDR-Airband/build" -j"$JOBS" install

step "whisper.cpp and models"
if [ ! -d /opt/whisper.cpp ]; then git clone --depth 1 https://github.com/ggml-org/whisper.cpp /opt/whisper.cpp; fi
cmake -S /opt/whisper.cpp -B /opt/whisper.cpp/build -DCMAKE_BUILD_TYPE=Release
cmake --build /opt/whisper.cpp/build -j"$JOBS" --config Release
for m in base.en small.en; do
  [ -f "/opt/whisper.cpp/models/ggml-$m.bin" ] || bash /opt/whisper.cpp/models/download-ggml-model.sh "$m"
done
[ -f /opt/whisper.cpp/models/ggml-silero-v5.1.2.bin ] || bash /opt/whisper.cpp/models/download-vad-model.sh silero-v5.1.2

step "User, folders and code"
id camphub &>/dev/null || useradd --system --home "$DATA" --shell /usr/sbin/nologin camphub
usermod -aG plugdev,dialout,i2c,audio camphub
mkdir -p "$DATA/rec" "$DATA/audio" "$ETC" "$APP"
rsync -a --delete --exclude .git --exclude venv --exclude tests "$REPO/" "$APP/"
[ -f "$ETC/hub.yaml" ] || cp "$REPO/config/hub.yaml" "$ETC/hub.yaml"
[ -f "$ETC/channels.yaml" ] || cp "$REPO/config/channels.yaml" "$ETC/channels.yaml"
chown -R camphub:camphub "$DATA"
python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install --upgrade pip
"$APP/venv/bin/pip" install -r "$APP/requirements.txt"

step "Check the channel plan"
( cd "$APP" && CAMPHUB_CONFIG="$ETC/hub.yaml" "$APP/venv/bin/python" -m hub.gen_airband -o /tmp/camphub-check.conf ) \
  || echo "!! Fix $ETC/channels.yaml; the recorder picks up the fix within a minute"

step "ntfy push server (local, works without internet)"
if ! command -v ntfy >/dev/null; then
  mkdir -p /etc/apt/keyrings
  curl -fsSL -o /etc/apt/keyrings/ntfy.gpg https://archive.ntfy.sh/apt/keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/ntfy.gpg] https://archive.ntfy.sh/apt stable main" \
    > /etc/apt/sources.list.d/ntfy.list
  apt-get update && apt-get install -y ntfy || echo "!! ntfy install failed; see https://docs.ntfy.sh/install/"
fi
if [ -d /etc/ntfy ]; then
  cat > /etc/ntfy/server.yml <<'YML'
base-url: "http://camphub.local:2586"
listen-http: ":2586"
cache-file: "/var/cache/ntfy/cache.db"
cache-duration: "72h"
behind-proxy: false
YML
  mkdir -p /var/cache/ntfy && chown -R ntfy:ntfy /var/cache/ntfy 2>/dev/null || true
  systemctl enable --now ntfy || true
fi

step "Clock: RTC + GPS time (no internet needed)"
CFG=/boot/firmware/config.txt
grep -q "^dtparam=i2c_arm=on" "$CFG" || echo "dtparam=i2c_arm=on" >> "$CFG"
if [ "$RTC_CHARGE" = 1 ] && ! grep -q "rtc_bbat_vchg" "$CFG"; then
  echo "dtparam=rtc_bbat_vchg=3000000" >> "$CFG"   # charges the official ML-2020 cell
fi
cat > /etc/default/gpsd <<'GPS'
START_DAEMON="true"
USBAUTO="true"
DEVICES=""
GPSD_OPTIONS="-n"
GPS
grep -q "refid GPS" /etc/chrony/chrony.conf || cat >> /etc/chrony/chrony.conf <<'CHR'
# USB GPS via gpsd: ~0.1 s accurate, plenty for a log. Used when there is no internet.
refclock SHM 0 refid GPS offset 0.2 delay 0.2
CHR
# Allow a clock jump at any time (first GPS fix after a cold start in camp).
sed -i 's/^makestep .*/makestep 1 -1/' /etc/chrony/chrony.conf
grep -q "^makestep" /etc/chrony/chrony.conf || echo "makestep 1 -1" >> /etc/chrony/chrony.conf
systemctl enable --now gpsd chrony || true

step "Power-off permission for the battery monitor"
cat > /etc/polkit-1/rules.d/50-camphub-poweroff.rules <<'POL'
polkit.addRule(function(action, subject) {
  if ((action.id == "org.freedesktop.login1.power-off" ||
       action.id == "org.freedesktop.login1.power-off-multiple-sessions") &&
      subject.user == "camphub") { return polkit.Result.YES; }
});
POL

step "Power savings"
# Bluetooth off; LEDs off (tiny saving, but no glow in the tent). If the LED
# lines do nothing on your board revision they are harmless.
BT_OVERLAY=disable-bt
grep -q "Raspberry Pi 5" /proc/device-tree/model 2>/dev/null && BT_OVERLAY=disable-bt-pi5
for line in "dtoverlay=$BT_OVERLAY" "dtparam=act_led_trigger=none" "dtparam=act_led_activelow=off" \
            "dtparam=pwr_led_trigger=default-on" "dtparam=pwr_led_activelow=off"; do
  grep -qx "$line" "$CFG" || echo "$line" >> "$CFG"
done
for s in bluetooth hciuart ModemManager triggerhappy cups; do
  systemctl disable --now "$s" 2>/dev/null || true
done
# Schedules in channels.yaml and hub.yaml use Pi local time. Only set the
# zone if asked (CAMPHUB_TZ=...) or if it is still the image default (UTC).
CUR_TZ=$(timedatectl show -p Timezone --value 2>/dev/null || echo "")
if [ -n "${CAMPHUB_TZ:-}" ]; then
  timedatectl set-timezone "$CAMPHUB_TZ" || true
elif [ -z "$CUR_TZ" ] || [ "$CUR_TZ" = "UTC" ] || [ "$CUR_TZ" = "Etc/UTC" ]; then
  timedatectl set-timezone America/Vancouver || true
fi

step "Hostname and hotspot"
OLD_HOST=$(hostname)
hostnamectl set-hostname camphub
sed -i "s/\b$OLD_HOST\b/camphub/g" /etc/hosts
if [ -n "$HOTSPOT_PASS" ]; then
  nmcli con delete camphub-hotspot 2>/dev/null || true
  nmcli con add type wifi ifname wlan0 con-name camphub-hotspot autoconnect yes ssid CampHub \
    mode ap ipv4.method shared ipv4.addresses 10.42.0.1/24 \
    wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$HOTSPOT_PASS" connection.autoconnect-priority -10
  echo "Hotspot CampHub ready. Known Wi-Fi (home, Starlink) still wins when in range."
fi

step "Services"
# v1 ran rtl_airband directly; the recorder service now runs it on a schedule.
systemctl disable --now camphub-airband 2>/dev/null || true
rm -f /etc/systemd/system/camphub-airband.service
cp "$APP"/systemd/*.service "$APP"/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
for s in recorder whisper pipeline web mesh weather power; do systemctl enable "camphub-$s"; systemctl restart "camphub-$s" || true; done
systemctl enable --now camphub-backup.timer

echo
echo "Done. Reboot once (sudo reboot) so the driver blacklist and I2C take effect."
echo "Then open http://camphub.local (or http://10.42.0.1 on the CampHub hotspot)."
echo "Phone alerts: install the ntfy app, add server http://10.42.0.1:2586, subscribe to 'camphub'."

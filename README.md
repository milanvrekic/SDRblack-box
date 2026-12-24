# SDRblack-box

A campsite black box on a Raspberry Pi 5. Two RTL-SDR dongles record every
transmission on your party's channels, the BC resource road (RR/LD) channels,
and the province-wide SAR channels. Each call is transcribed on the Pi with
whisper.cpp, stored with a timestamp, and shown on a phone page served over
the camp Wi-Fi. The bear alarm's Meshtastic base node and Environment Canada
weather warnings (when Starlink is up) go into the same log and alert feed.

Everything runs offline. Nothing is transmitted, and nothing leaves the Pi
unless you export it.

Design doc: https://claude.ai/artifact/8heLW2W3JYB6KKZ8WX9t3x

```
antenna ─ splitter ─┬─ dongle "road"  (RR-1..35, LD-1..6) ─┐
                    └─ dongle "party" (your channels + SAR) ┴─ RTLSDR-Airband ─ one file per call
                                                                    │
   bear alarm node (USB) ─┐                                         ▼
   weather (Starlink) ────┼──────────────► SQLite log ◄── whisper.cpp (base.en, kept loaded)
   battery (INA219) ──────┘                    │
                                   web page + ntfy push alerts on the camp Wi-Fi
```

## Hardware

Raspberry Pi 5 (8 GB) with active cooler, 2× RTL-SDR (Blog V4 recommended),
VHF antenna in a tree with coax and a 2-way splitter, NVMe SSD or a
high-endurance microSD card, and 12 V to 5 V **5 A** power. Optional parts:
an INA219 battery sensor, the Pi 5 RTC battery, a USB GPS, and a USB stick
labelled `CAMPBACKUP`. The design doc has the full list with costs.

On a supply below 5 A, the Pi 5 limits its USB ports to 600 mA in total.
Two dongles plus a GPS can go over that. Use a 5 A converter, or add
`usb_max_current_enable=1` to `/boot/firmware/config.txt` once you're sure
the supply can deliver it.

## Install

On Raspberry Pi OS Lite 64-bit (Bookworm):

```bash
git clone https://github.com/milanvrekic/SDRblack-box && cd SDRblack-box
sudo ./setup.sh --hotspot "choose-a-wifi-password"
# add --rtc-charge only if you fitted the official rechargeable RTC battery
sudo reboot
```

Then label the dongles so the Pi always knows which one is which. Plug in
one dongle at a time:

```bash
sudo tools/set-serial.sh 00000101   # road dongle
sudo tools/set-serial.sh 00000102   # party dongle
```

Setup takes about 20 to 30 minutes on a Pi 5, mostly compiling and
downloading models. You can run it again at any time after a `git pull`. It
updates the code and leaves your settings in `/etc/camphub` alone.

## Set your channels

Edit `/etc/camphub/channels.yaml` and add your party's frequencies under the
`party` dongle. The recorder and the log pick up the change within a minute,
and only the dongle you edited restarts. To check
the plan first:

```bash
cd /opt/camphub && venv/bin/python -m hub.gen_airband -o /tmp/check.conf
```

The check confirms that each dongle's channels fit in one window, which is
at most about 2.1 MHz. It also picks the lowest sample rate that holds them.
If your 2 m frequencies are too far from the SAR channels, it says so. In
that case, copy the dongle block and move SAR to a third dongle.

Other settings are in `/etc/camphub/hub.yaml`: alert keywords, the km range
near camp for road calls, the weather area, and battery limits. Restart the
services after changing it: `sudo systemctl restart 'camphub-*'`.

## Use it in camp

- Connect your phone to the **CampHub** Wi-Fi and open **http://10.42.0.1**.
  If the Pi and your phone are both on Starlink Wi-Fi, use
  **http://camphub.local** instead.
- **Feed** shows every call, newest first: play the audio, star it, fix the
  text, or press **Better** to re-run it with the larger `small.en` model.
- **Alerts** lists bear alarm triggers, keyword hits, SAR traffic, weather
  warnings and battery events.
- **Search** covers every transcript, for example `loaded 23` or a person's
  name.
- **Phone alerts:** install the ntfy app, add server `http://10.42.0.1:2586`,
  and subscribe to `camphub`. Android receives pushes with no internet.
  iPhone push needs Apple's servers, so offline the iOS app only updates when
  you open it.
- **Export:** `http://10.42.0.1/api/export/2026-12-10.zip` downloads that
  day's audio and a CSV (dates are UTC).

## Services

| Service | What it does |
| --- | --- |
| `camphub-recorder` | runs one RTLSDR-Airband process per dongle scheduled on now; each transmission becomes its own file |
| `camphub-whisper` | whisper.cpp server with base.en and Silero VAD, kept in memory |
| `camphub-pipeline` | files clips, transcribes them (party/SAR first), runs alerts |
| `camphub-web` | phone page on port 80 |
| `camphub-mesh` | logs bear alarm triggers from the Meshtastic node on USB |
| `camphub-weather` | Environment Canada alerts every 15 min when online |
| `camphub-power` | battery voltage, warnings, clean shutdown at 12.0 V |
| `camphub-backup.timer` | nightly copy to a `CAMPBACKUP` USB stick |

Logs: `journalctl -u camphub-pipeline -f`.

## What happens when...

- **The power is cut:** every call is committed to the log before it is
  moved, and the database runs in WAL mode with full sync. At most, the call
  being processed when power dropped is lost.
- **A dongle comes unplugged:** each dongle has its own recorder process, so
  the other one keeps recording. The page shows the dongle as down, an alert
  is logged and pushed, and it is retried every 2 minutes.
- **The battery runs low:** below 12.3 V, only party and SAR calls are
  transcribed and road calls wait in the queue. At 12.0 V for 2 minutes, the
  Pi shuts down cleanly.
- **There's no internet:** everything still works except weather warnings.
  The clock runs from the RTC battery and is corrected from GPS.
- **The disk fills up:** audio older than 60 days is deleted
  (`recorder.keep_days`), but the transcripts are kept.

## Battery savings

These are on by default and bring the average draw from about 6.5 W down to
roughly 4.5 W. The figures are estimates, so measure your own build with a
USB power meter.

| Saving | Setting | Approx. |
| --- | --- | --- |
| Road dongle off at night (trucks mostly run by day) | `hours: "05:00-21:00"` on the dongle in `channels.yaml` | 0.7 W average |
| Lowest sample rate each window allows (road 2.048, SAR 1.024 MS/s instead of 2.4) | automatic in `hub.gen_airband` | 0.3 to 0.5 W |
| Road calls held for transcription overnight (same 21:00 to 05:00 window, so normally none are waiting) | `transcribe.defer_hours` in `hub.yaml` | small; matters if you keep the road dongle on 24 h |
| Bluetooth and unused services off, LEDs off | `setup.sh` | about 0.3 W |
| An efficient 12 V to 5 V converter (around 95%, not a cheap PD trigger at around 85%) | parts choice | about 0.5 W |

Party and SAR channels are never scheduled off or deferred. Deferred road calls
are recorded and listed straight away, marked "transcribing...", and get
their text in the morning. Their keyword alerts (for example "mayday") fire
only once they are transcribed, so keep `defer_hours` inside the road
dongle's off hours.

## Tuning on first use

Do this at home or near a busy road before your first trip:

1. Watch `journalctl -u camphub-recorder -f` and the feed while a truck calls.
2. If static is being recorded, raise `squelch_snr` for that dongle. If weak
   calls are missed, lower it.
3. If audio distorts when trucks are close, lower `gain` (try 25 to 30).
4. Add road names, lake names and party names to `transcribe.prompt`.
   Whisper spells words it has been given much better.

## Development

```bash
pip install -r requirements.txt pytest httpx
python -m pytest -q
```

The tests cover everything except the radio, whisper accuracy and the I2C
sensor. The weather API field names are read defensively. On the Pi, run
`python -m hub.weather -v` once with internet to check them against a live
alert.

## Legal

Receiving is legal in Canada. Under section 9(2) of the Radiocommunication
Act, you may not pass on or make use of what you hear. Keep recordings and
transcripts private, and do not stream or post them. This build never
transmits.

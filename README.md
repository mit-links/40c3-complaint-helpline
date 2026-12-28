# 40C3 Complaint Helpline

Headless VoIP complaint helpline for EventPhone (extension `94163`, which spells `WH1NE`) running on a Raspberry Pi 5 using **`baresip`** and a tiny stdlib-only Python controller (`helpline.py`), isolated under a dedicated unprivileged `helpline` system user with systemd sandboxing.

When someone calls in, it plays a 5-second intro jingle (`audio/jingle.wav`) and `"Welcome to the complaint helpline."` (`audio/welcome.wav`), then randomly picks one of two paths (50/50) and hangs up afterwards:

1. **Instant rejection (`path=reject`):** plays a random clip from `audio/reject/` (`no-operator-available` or `mailbox-full`).
2. **Fake voicemail (`path=voicemail`):** plays `"Please state your complaint after the beep."` (`audio/prompt-beep.wav`), a 1000 Hz beep (`audio/beep.wav`), **5 seconds of silence** (nothing is recorded!), then a random clip from `audio/ack/` (`sorry-to-hear-that` or `duly-noted`).

## Repo Layout

```text
.
├── helpline.py                    # ctrl_tcp controller (two-path WAV assembly, auto-answer, hangup)
├── config/
│   ├── baresip.config             # Headless baresip config (aufile, aubridge, ctrl_tcp, RTP 50000-50050)
│   └── accounts.example           # EventPhone SIP account template (no secrets)
├── scripts/
│   ├── convert_audio.sh           # Convert audio -> 16-bit 8 kHz mono PCM WAV
│   ├── generate_beep.py           # Synthesize the 1000 Hz voicemail beep (audio/beep.wav)
│   ├── generate_jingle.py         # Synthesize the 5s intro jingle (audio/jingle.wav)
│   └── stats.py                   # On-demand call statistics from helpline.log*
├── systemd/
│   ├── baresip-helpline.service   # Runs baresip -6 as unprivileged user `helpline`
│   └── complaint-helpline.service # Runs helpline.py as unprivileged user `helpline`
├── audio/
│   ├── jingle.wav                 # 5s intro jingle
│   ├── welcome.wav                # "Welcome to the complaint helpline."
│   ├── prompt-beep.wav            # "Please state your complaint after the beep."
│   ├── beep.wav                   # Classic 1000 Hz voicemail beep
│   ├── reject/                    # Path 1 clips (randomly picked)
│   └── ack/                       # Path 2 clips after beep + 5s pause (randomly picked)
└── tests/
    ├── test_helpline.py
    └── test_stats.py
```

## One-time Setup on the Raspberry Pi

1. **Install packages:**
   ```bash
   sudo apt update && sudo apt install -y git baresip ffmpeg
   ```

2. **Create dedicated unprivileged system user:**
   ```bash
   sudo useradd --system --no-create-home --shell /usr/sbin/nologin helpline
   ```

3. **Clone the repo into `/opt/40c3-complaint-helpline`:**
   ```bash
   sudo git clone https://github.com/mit-links/40c3-complaint-helpline.git /opt/40c3-complaint-helpline
   sudo chown -R "$USER:helpline" /opt/40c3-complaint-helpline
   sudo find /opt/40c3-complaint-helpline -type d -exec chmod 2750 {} +
   cd /opt/40c3-complaint-helpline
   ```

4. **Configure EventPhone credentials (kept outside git):**
   ```bash
   sudo mkdir -p /etc/complaint-helpline
   sudo ln -sf /opt/40c3-complaint-helpline/config/baresip.config /etc/complaint-helpline/config
   sudo cp config/accounts.example /etc/complaint-helpline/accounts
   sudo nano -w /etc/complaint-helpline/accounts   # replace CHANGE_ME_GURU3_PASSWORD on one single line
   # Generate uuid once so /etc/complaint-helpline can remain read-only to baresip:
   cat /proc/sys/kernel/random/uuid | sudo tee /etc/complaint-helpline/uuid >/dev/null
   sudo chown -R helpline:helpline /etc/complaint-helpline
   sudo chmod 700 /etc/complaint-helpline
   sudo chmod 600 /etc/complaint-helpline/accounts
   ```
   Get your 40C3 SIP password from **GURU3 → My Extensions → key icon next to `94163`**.

5. **Allow EventPhone IPv6 SIP & RTP in `ufw`:**
   ```bash
   sudo ufw allow from 2001:67c:20a1:2243:c70:6fff:fe63:1012 to any port 5060 proto udp comment 'EventPhone SIP v6'
   sudo ufw allow from 2001:67c:20a1:2243:c70:6fff:fe63:1012 to any port 50000:50050 proto udp comment 'EventPhone RTP v6'
   ```

6. **Install and start systemd services:**
   ```bash
   sudo cp systemd/baresip-helpline.service systemd/complaint-helpline.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now baresip-helpline.service complaint-helpline.service
   ```

## Verify Registration & Logs

Check that both services are running:

```bash
sudo systemctl status baresip-helpline.service complaint-helpline.service
```

**Persistent call & status logs** are appended to `/var/log/complaint-helpline/helpline.log` with log rotation (5 MB × 3 backups: `helpline.log.1`..`helpline.log.3`). The file is readable without `sudo`.

Common commands on the Pi:

```bash
# Follow live logs (across rotations):
tail -F /var/log/complaint-helpline/helpline.log

# Show all logged calls (including rotated backups):
grep "received ->" /var/log/complaint-helpline/helpline.log*

# On-demand call statistics (no extra service or overhead):
python3 scripts/stats.py
python3 scripts/stats.py --since "2026-12-28 19:40"
python3 scripts/stats.py --json

# Service stderr / volatile RAM journal (cleared on reboot):
journalctl -u complaint-helpline -n 50 --no-pager
journalctl -u baresip-helpline -n 50 --no-pager
```

Copy logs to another machine via `scp`:

```bash
scp -6 '<user>@[<pi-ipv6>]:/var/log/complaint-helpline/helpline.log*' .
```

Privacy note: `complaint-helpline.service` only logs sequential call numbers, timestamps, chosen paths, clip names, durations, and registration status. No caller numbers, SIP URIs, or SIP Call-IDs are logged, and `baresip`'s stdout is suppressed (`StandardOutput=null`) so caller URIs are not written to `journald` either.

Look for `Registration event: REGISTER_OK (200 OK)` in the log, then test by calling `94163` from another EventPhone client or DECT phone.

## Adding / Updating Audio

Convert any `.mp3`, `.wav`, `.ogg`, or `.m4a` file into baresip-ready 16-bit 8 kHz mono PCM WAV (with 0.3 s leading and 0.5 s trailing silence):

```bash
./scripts/convert_audio.sh -o audio/jingle.wav path/to/my-jingle.mp3
./scripts/convert_audio.sh -o audio/reject/03-custom.wav path/to/custom.mp3
./scripts/convert_audio.sh -o audio/ack/03-custom.wav path/to/custom.mp3
```

`helpline.py` rescans `audio/reject/` and `audio/ack/` on every incoming call, so replacing or adding `.wav` files takes effect immediately after `git pull` on the Pi with no restart required.

## Updating Code on the Pi

```bash
cd /opt/40c3-complaint-helpline && git pull
# Only needed if helpline.py or config/baresip.config changed:
sudo systemctl restart baresip-helpline.service complaint-helpline.service
```

## Running Unit Tests

```bash
python3 -m unittest discover -s tests -v
```

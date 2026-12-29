# 40C3 Complaint Helpline

Headless EventPhone VoIP complaint helpline (extension `94163` / `WH1NE`) running on a Raspberry Pi 5 with **`baresip`** and a stdlib-only Python controller (`helpline.py`), sandboxed under an unprivileged `helpline` system user.

## Call Flow

Every incoming call plays a 5-second intro jingle (`audio/jingle.wav`) and `"Welcome to the complaint helpline."` (`audio/welcome.wav`), then randomly picks one of two paths (50/50) and hangs up:

- **Instant rejection (`path=reject`):** random clip from `audio/reject/` (e.g. `no-operator-available`, `mailbox-full`, `infinite-queue`, ...).
- **Fake voicemail (`path=voicemail`):** `"Please state your complaint after the beep."` (`audio/prompt-beep.wav`), 1000 Hz beep (`audio/beep.wav`), **5 s of silence** (nothing is recorded), then a random clip from `audio/ack/` (e.g. `sorry-to-hear-that`, `duly-noted`, `routed-to-dev-null`, ...).

**Concurrent callers:**
- **10:00–01:00 (`Europe/Berlin`):** a 2nd concurrent call is rejected with `486 Rejected` so EventPhone forwards it to the configured busy target (e.g. escalation call group).
- **01:00–10:00 (`Europe/Berlin`, quiet hours):** up to 3 extra callers are answered into a local FIFO hold queue playing `hold-prompt.wav` + 10 s of `hold-music.wav` on repeat, then automatically switched into the normal flow as the active call finishes.

## Logs & Stats

Logs are written to `/var/log/complaint-helpline/helpline.log` (readable without `sudo`, rotated at 5 MB × 3 backups: `.1`..`.3`).

```bash
# Follow live logs (across rotations):
tail -F /var/log/complaint-helpline/helpline.log

# On-demand call statistics (reads helpline.log*):
python3 scripts/stats.py
python3 scripts/stats.py --since "2026-12-28 19:40"
python3 scripts/stats.py --json

# Download logs to another machine:
scp -6 '<user>@[<pi-ipv6>]:/var/log/complaint-helpline/helpline.log*' .

# Service status and volatile stderr journal (cleared on reboot):
sudo systemctl status baresip-helpline.service complaint-helpline.service
journalctl -u complaint-helpline -n 50 --no-pager
journalctl -u baresip-helpline -n 50 --no-pager
```

## Updating Audio or Code

```bash
cd /opt/40c3-complaint-helpline && git pull
# Only needed if helpline.py or config/baresip.config changed:
sudo systemctl restart baresip-helpline.service complaint-helpline.service
```

To replace or add clips (16-bit 8 kHz mono PCM WAV with 0.3 s lead / 0.5 s tail silence):

```bash
./scripts/convert_audio.sh -o audio/jingle.wav path/to/jingle.mp3
./scripts/convert_audio.sh -o audio/reject/03-custom.wav path/to/custom.mp3
./scripts/convert_audio.sh -o audio/ack/03-custom.wav path/to/custom.mp3
```

`helpline.py` rescans `audio/reject/` and `audio/ack/` on every call, so clip updates apply immediately without a restart.

## Privacy

Only sequential call numbers, timestamps, chosen paths, clip names, durations, and registration status are logged. No audio is recorded, no caller numbers/URIs/Call-IDs are logged, and `baresip`'s stdout is suppressed (`StandardOutput=null`).

---

## One-time Raspberry Pi Setup

1. **Install packages:**
   ```bash
   sudo apt update && sudo apt install -y git baresip ffmpeg
   ```

2. **Create dedicated system user:**
   ```bash
   sudo useradd --system --no-create-home --shell /usr/sbin/nologin helpline
   ```

3. **Clone into `/opt/40c3-complaint-helpline`:**
   ```bash
   sudo git clone https://github.com/mit-links/40c3-complaint-helpline.git /opt/40c3-complaint-helpline
   sudo chown -R "$USER:helpline" /opt/40c3-complaint-helpline
   sudo find /opt/40c3-complaint-helpline -type d -exec chmod 2750 {} +
   cd /opt/40c3-complaint-helpline
   ```

4. **Configure EventPhone credentials (outside git):**
   Get your 40C3 SIP password from **GURU3 → My Extensions → key icon next to `94163`**.
   ```bash
   sudo mkdir -p /etc/complaint-helpline
   sudo ln -sf /opt/40c3-complaint-helpline/config/baresip.config /etc/complaint-helpline/config
   sudo cp config/accounts.example /etc/complaint-helpline/accounts
   sudo nano -w /etc/complaint-helpline/accounts   # replace CHANGE_ME_GURU3_PASSWORD on one single line
   cat /proc/sys/kernel/random/uuid | sudo tee /etc/complaint-helpline/uuid >/dev/null
   sudo chown -R helpline:helpline /etc/complaint-helpline
   sudo chmod 700 /etc/complaint-helpline
   sudo chmod 600 /etc/complaint-helpline/accounts
   ```

5. **Allow EventPhone IPv6 SIP & RTP in `ufw`:**
   ```bash
   sudo ufw allow from 2001:67c:20a1:2243:c70:6fff:fe63:1012 to any port 5060 proto udp comment 'EventPhone SIP v6'
   sudo ufw allow from 2001:67c:20a1:2243:c70:6fff:fe63:1012 to any port 50000:50050 proto udp comment 'EventPhone RTP v6'
   ```

6. **Enable services and verify registration:**
   ```bash
   sudo cp systemd/baresip-helpline.service systemd/complaint-helpline.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now baresip-helpline.service complaint-helpline.service
   ```
   Look for `Registration event: REGISTER_OK (200 OK)` in `/var/log/complaint-helpline/helpline.log`, then test by calling `94163`.

## Repo Layout & Tests

```text
.
├── helpline.py                    # ctrl_tcp controller (two-path WAV assembly, auto-answer, hangup)
├── config/
│   ├── baresip.config             # Headless baresip config (aufile, aubridge, ctrl_tcp, RTP 50000-50050)
│   └── accounts.example           # EventPhone SIP account template (no secrets)
├── scripts/
│   ├── convert_audio.sh           # Convert audio -> 16-bit 8 kHz mono PCM WAV
│   ├── generate_beep.py           # Synthesize the 1000 Hz voicemail beep (audio/beep.wav)
│   ├── generate_hold_music.py     # Synthesize 10s elevator music loop (audio/hold-music.wav)
│   ├── generate_jingle.py         # Synthesize the 5s intro jingle (audio/jingle.wav)
│   └── stats.py                   # On-demand call statistics from helpline.log*
├── systemd/
│   ├── baresip-helpline.service   # Runs baresip -6 as unprivileged user `helpline`
│   └── complaint-helpline.service # Runs helpline.py as unprivileged user `helpline`
├── audio/
│   ├── jingle.wav                 # 5s intro jingle
│   ├── welcome.wav                # "Welcome to the complaint helpline."
│   ├── prompt-beep.wav            # "Please state your complaint after the beep."
│   ├── beep.wav                   # 1000 Hz voicemail beep
│   ├── hold-prompt.wav            # Quiet-hours hold announcement
│   ├── hold-music.wav             # 10s elevator music loop for hold queue
│   ├── reject/                    # Path 1 clips (randomly picked)
│   └── ack/                       # Path 2 clips after beep + 5s pause (randomly picked)
└── tests/
    ├── test_helpline.py
    └── test_stats.py
```

```bash
python3 -m unittest discover -s tests -v
```

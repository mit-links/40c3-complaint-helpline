# 40C3 Complaint Helpline

Headless EventPhone VoIP complaint helpline (extension `94163` / `WH1NE` at 40C3) running on a Raspberry Pi 5 with **`baresip`** and a stdlib-only Python controller (`helpline.py`), sandboxed under an unprivileged `helpline` system user.

## Call Flow

Every incoming call plays a 5-second intro jingle (`audio/jingle.wav`) and `"Welcome to the complaint helpline."` (`audio/welcome.wav`), then randomly picks one of two paths (50/50) and hangs up:

- **Instant rejection (`path=reject`):** random clip from `audio/reject/` (e.g. `no-operator-available`, `mailbox-full`, `infinite-queue`, ...).
- **Fake voicemail (`path=voicemail`):** `"Please state your complaint after the beep."` (`audio/prompt-beep.wav`), 1000 Hz beep (`audio/beep.wav`), **5 s of silence** (nothing is recorded), then a random clip from `audio/ack/` (e.g. `sorry-to-hear-that`, `duly-noted`, `routed-to-dev-null`, ...).

**Concurrent callers — optional 3-tier system** (via `--hold-extension` and `--max-hold-queue`):
1. **Tier 1 (primary extension):** If idle, the Pi answers immediately and plays the normal helpline.
2. **Tier 2 (escalation call group):** If busy, EventPhone forwards to your escalation call group. For the 3-tier setup, set **`Forward on busy` → `<callgroup>`** on the primary extension for immediate (`0 s`) escalation while busy (note: GURU3's `Forward on busy` suppresses call waiting on the primary extension, which is why Tier 3 uses a separate hold extension). Alternatively, use **Forward mode: `Active`** (e.g. `2 s` delay) with **Activate call waiting** ON if you want call waiting on the primary extension.
3. **Tier 3 (optional 2nd hold extension on the Pi):** Add a second SIP account to `/etc/complaint-helpline/accounts` (with **Call Waiting ON** and **No forward**), invite it into the escalation call group with a ring delay (e.g. `5 s`), and pass `--hold-extension <ext>` via a local systemd drop-in (`/etc/systemd/system/complaint-helpline.service.d/hold-extension.conf`). When the primary call is still active, callers landing on the hold extension hear `hold-prompt.wav` + 10 s of `hold-music.wav` on repeat (up to `--max-hold-queue`, default `3`), then switch automatically into the normal helpline once the active call ends. If the line is already idle when Tier 3 answers, it plays the normal helpline immediately. Overflow beyond the queue limit is rejected with `486 Rejected`. See Step 8 below for complete setup commands.

## Logs & Stats

Logs are written to `/var/log/complaint-helpline/helpline.log` (readable without `sudo`, rotated at 5 MB × 3 backups: `.1`..`.3`). Ephemeral playback WAVs live in `tmpfs` (`/run/complaint-helpline/`) to avoid SD-card wear and are read-only to `baresip`.

`scripts/stats.py` prints total/busy/held counts, Pi-observed concurrency and hold-extension breakdowns (held/immediate/queue-full, wait times, peak concurrency), path and clip breakdowns, daily totals, and a 24-hour ASCII hourly histogram with an extrapolated ongoing-hour projection (`:` / `(~N)`). Timestamps are converted from the host's local timezone and displayed in `Europe/Berlin` by default (override with `--tz`).

```bash
# Follow live logs (across rotations):
tail -F /var/log/complaint-helpline/helpline.log

# On-demand call statistics (reads helpline.log*, works from any directory):
python3 /opt/40c3-complaint-helpline/scripts/stats.py
python3 /opt/40c3-complaint-helpline/scripts/stats.py --since "2026-12-28 19:40"
python3 /opt/40c3-complaint-helpline/scripts/stats.py --json

# Download logs to another machine (pass --log-tz UTC if the Pi logs in UTC and your laptop does not):
scp -6 '<user>@[<pi-ipv6>]:/var/log/complaint-helpline/helpline.log*' .
python3 /opt/40c3-complaint-helpline/scripts/stats.py --log-tz UTC helpline.log*

# Live private web dashboard over an SSH tunnel (binds strictly to 127.0.0.1 on the Pi, no open ports;
# omit -6 so local -L binds both 127.0.0.1 and ::1):
ssh -t -o ExitOnForwardFailure=yes -L 8080:127.0.0.1:8080 '<user>@<pi-ipv6>' 'python3 /opt/40c3-complaint-helpline/scripts/dashboard.py'
# Then open http://localhost:8080 (or http://127.0.0.1:8080) in your browser (Ctrl-C stops cleanly).

# Export a standalone static HTML snapshot from downloaded logs:
python3 /opt/40c3-complaint-helpline/scripts/dashboard.py --log-tz UTC --output dashboard.html helpline.log*

# Service status and journal logs:
sudo systemctl status baresip-helpline.service complaint-helpline.service
journalctl -u complaint-helpline -n 50 --no-pager
journalctl -u baresip-helpline -n 50 --no-pager
```

## Updating Audio or Code

```bash
cd /opt/40c3-complaint-helpline && git pull
# Needed when hold-prompt.wav, hold-music.wav, helpline.py, or config/baresip.config change:
sudo systemctl restart baresip-helpline.service complaint-helpline.service
# If systemd/*.service changed:
sudo cp systemd/baresip-helpline.service systemd/complaint-helpline.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart baresip-helpline.service complaint-helpline.service
```

To replace or add clips (16-bit 8 kHz mono PCM WAV with 0.3 s lead / 0.5 s tail silence):

```bash
./scripts/convert_audio.sh -o audio/jingle.wav path/to/jingle.mp3
./scripts/convert_audio.sh -o audio/reject/03-custom.wav path/to/custom.mp3
./scripts/convert_audio.sh -o audio/ack/03-custom.wav path/to/custom.mp3
```

`helpline.py` rescans `audio/reject/` and `audio/ack/` on every call, so changes there apply immediately without a restart. Updating `audio/hold-prompt.wav`, `audio/hold-music.wav`, `helpline.py`, or `config/baresip.config` requires restarting the systemd services. The synthesized assets (`jingle.wav`, `beep.wav`, `hold-music.wav`) can be regenerated anytime with the stdlib-only `scripts/generate_*.py` scripts.

## Privacy & Security Notes

- `complaint-helpline.service` only logs sequential call numbers, timestamps, chosen paths, clip names, durations, and sanitized registration status. No audio is recorded, no caller numbers/URIs/Call-IDs are logged, and `--verbose` redacts `ctrl_tcp` response bodies.
- `baresip-helpline.service` suppresses both stdout and stderr (`StandardOutput=null`, `StandardError=null`) so `baresip` bitrate-meter output and SIP errors are never persisted to `journald`.
- `complaint-helpline.service` has no access to `/etc/complaint-helpline` (`InaccessiblePaths=`) and is restricted to localhost IPv4 only (`IPAddressDeny=any`, `IPAddressAllow=localhost`).
- `baresip`'s `ctrl_tcp` socket (`127.0.0.1:4444`) is unauthenticated; this setup assumes a **single-owner Pi**. On a multi-user host, block non-`helpline` loopback access to port `4444` with `nftables` (e.g. `oifname "lo" tcp dport 4444 meta skuid != "helpline" reject` and the matching `sport 4444` rule).

---

## Re-installing on a Raspberry Pi (Next Congress / One-time Setup)

1. **Prepare Raspberry Pi OS, Congress Wi-Fi & baseline hardening:**
   - Flash Raspberry Pi OS Lite with SSH key-only login. In `/etc/ssh/sshd_config.d/99-hardening.conf`, set `PasswordAuthentication no`, `KbdInteractiveAuthentication no`, `PermitRootLogin no`, and `AllowUsers <your-user>`.
   - Connect to Congress 802.1X WPA-Enterprise Wi-Fi (check that year's CCC Network Info page; if Wi-Fi is soft-blocked on a fresh image, set regulatory domain `DE` and run `sudo rfkill unblock wifi`).
   - Enable `ufw`, verify IPv6 filtering is enabled, and prefer IPv6 (stable SLAAC address):
     ```bash
     grep '^IPV6=yes' /etc/default/ufw
     sudo ufw default deny incoming
     sudo ufw limit 22/tcp
     sudo ufw enable
     ```

2. **Install packages:**
   *(Only install `ffmpeg` if you plan to run `scripts/convert_audio.sh` directly on the Pi.)*
   ```bash
   sudo apt update && sudo apt install -y git baresip ffmpeg
   ```

3. **Create dedicated unprivileged system user:**
   ```bash
   sudo useradd --system --no-create-home --shell /usr/sbin/nologin helpline
   ```

4. **Clone into `/opt/40c3-complaint-helpline` & lock down permissions:**
   *(If you rename the install directory for a future Congress, update the paths in `systemd/*.service` and step 5 below to match.)*
   ```bash
   sudo install -d -o "$USER" -g helpline -m 0750 /opt/40c3-complaint-helpline
   git clone https://github.com/mit-links/40c3-complaint-helpline.git /opt/40c3-complaint-helpline
   chmod -R u=rwX,g=rX,o= /opt/40c3-complaint-helpline
   chmod -R go= /opt/40c3-complaint-helpline/.git
   cd /opt/40c3-complaint-helpline
   ```

5. **Register SIP extension in GURU3 & configure credentials (outside git):**
   Claim a SIP extension at [GURU3](https://guru3.eventphone.de/) and use a **high-entropy SIP password** (**My Extensions → key icon**), since SIP registration uses UDP. Create the directory and files with restrictive permissions **before** writing secrets, keeping ownership `root:helpline` (read-only to `baresip`):
   ```bash
   sudo install -d -o root -g helpline -m 0750 /etc/complaint-helpline
   sudo ln -sf /opt/40c3-complaint-helpline/config/baresip.config /etc/complaint-helpline/config
   sudo install -o root -g helpline -m 0640 config/accounts.example /etc/complaint-helpline/accounts
   # Replace CHANGE_ME_EXTENSION (twice) and CHANGE_ME_GURU3_PASSWORD on ONE single line:
   sudo nano -w /etc/complaint-helpline/accounts
   # Generate uuid once so /etc/complaint-helpline stays read-only to baresip:
   sudo install -o root -g helpline -m 0640 /dev/null /etc/complaint-helpline/uuid
   cat /proc/sys/kernel/random/uuid | sudo tee /etc/complaint-helpline/uuid >/dev/null
   ```

6. **Allow EventPhone IPv6 SIP & RTP in `ufw`:**
   Resolve all AAAA records for that year's EventPhone SIP server (at 40C3 it was `2001:67c:20a1:2243:c70:6fff:fe63:1012`):
   ```bash
   for ip in $(getent aaaa voip6.eventphone.de | awk '{print $1}' | sort -u); do
     sudo ufw allow from "$ip" to any port 5060 proto udp comment 'EventPhone SIP v6'
     sudo ufw allow from "$ip" to any port 50000:50020 proto udp comment 'EventPhone RTP v6'
   done
   sudo ufw status verbose
   ```

7. **Install & start systemd services, then verify registration:**
   ```bash
   sudo cp systemd/baresip-helpline.service systemd/complaint-helpline.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now baresip-helpline.service complaint-helpline.service
   ```
   Confirm `Registration event: REGISTER_OK (200 OK)` appears in `/var/log/complaint-helpline/helpline.log`, then test-call your extension. Optionally inspect service sandboxing with:
   ```bash
   systemd-analyze security baresip-helpline.service complaint-helpline.service
   ```

8. **Optional — 3-tier escalation & hold queue:**
   Keep private hold extensions and call group details out of git.
   1. In [GURU3](https://guru3.eventphone.de/), create an escalation **Call Group** containing your human phones with `Delay [s]` set to `0`.
   2. On the primary helpline extension, set **Forward mode: `Forward on busy`** and **To extension** to your call group number.
   3. Create a second SIP extension for Tier-3 hold:
      - Uncheck **Show in public phonebook**
      - Enable **Activate call waiting**
      - Keep **Forward mode: `No forward`**
      - Generate a high-entropy SIP password (**My Extensions → key icon**)
      - Invite this hold extension into the escalation call group with a ring delay (e.g. `5 s`).
   4. Append the second SIP account line to `/etc/complaint-helpline/accounts` (uncommenting the Tier-3 template from `config/accounts.example`):
      ```bash
      sudo nano -w /etc/complaint-helpline/accounts
      ```
   5. Create a local systemd drop-in so the hold extension stays out of git (replace `<HOLD_EXTENSION>` with your private hold extension):
      ```bash
      sudo install -d -m 0755 /etc/systemd/system/complaint-helpline.service.d
      sudo tee /etc/systemd/system/complaint-helpline.service.d/hold-extension.conf >/dev/null <<'EOF'
      [Service]
      ExecStart=
      ExecStart=/usr/bin/python3 /opt/40c3-complaint-helpline/helpline.py --audio-dir /opt/40c3-complaint-helpline/audio --output-wav /run/complaint-helpline/current.wav --log-file /var/log/complaint-helpline/helpline.log --pause-seconds 5.0 --max-hold-queue 3 --hold-extension <HOLD_EXTENSION>
      EOF
      sudo chmod 0644 /etc/systemd/system/complaint-helpline.service.d/hold-extension.conf
      sudo systemctl daemon-reload
      sudo systemctl restart baresip-helpline.service complaint-helpline.service
      ```
   6. Confirm two `Registration event: REGISTER_OK (200 OK)` entries appear in `/var/log/complaint-helpline/helpline.log`, then test with two concurrent calls (the second caller should hit the escalation phones first, then hear hold music after the configured delay and transition into the normal helpline once the first call finishes).

## Repo Layout & Tests

```text
.
├── helpline.py                    # ctrl_tcp controller (two-path WAV assembly, hold queue, hangup)
├── config/
│   ├── baresip.config             # Headless baresip config (aufile, aubridge, ctrl_tcp, RTP 50000-50020)
│   └── accounts.example           # EventPhone SIP account template (no secrets)
├── scripts/
│   ├── convert_audio.sh           # Convert audio -> 16-bit 8 kHz mono PCM WAV
│   ├── dashboard.py               # Localhost-only web dashboard & static HTML exporter
│   ├── generate_beep.py           # Synthesize the 1000 Hz voicemail beep (audio/beep.wav)
│   ├── generate_hold_music.py     # Synthesize 10s elevator music loop (audio/hold-music.wav)
│   ├── generate_jingle.py         # Synthesize the 5s intro jingle (audio/jingle.wav)
│   └── stats.py                   # On-demand call statistics & 24h ASCII histogram
├── systemd/
│   ├── baresip-helpline.service   # Runs baresip -6 as unprivileged user `helpline`
│   └── complaint-helpline.service # Runs helpline.py as unprivileged user `helpline`
├── audio/
│   ├── jingle.wav                 # 5s intro jingle
│   ├── welcome.wav                # "Welcome to the complaint helpline."
│   ├── prompt-beep.wav            # "Please state your complaint after the beep."
│   ├── beep.wav                   # 1000 Hz voicemail beep
│   ├── hold-prompt.wav            # Tier-3 hold announcement
│   ├── hold-music.wav             # 10s elevator music loop for hold queue
│   ├── reject/                    # 7 instant-rejection WAV clips (randomly picked)
│   └── ack/                       # 5 post-beep WAV clips (randomly picked)
└── tests/
    ├── test_dashboard.py
    ├── test_helpline.py
    └── test_stats.py
```

```bash
python3 -m unittest discover -s tests -v
```

## Technical Documentation & References

- **CCC Congress Network Info** (40C3; update year for future events): https://events.ccc.de/congress/2026/infos/network/
- **EventPhone GURU3 Portal** (extensions, SIP passwords, call groups): https://guru3.eventphone.de/
- **EventPhone Documentation:**
  - Overview: https://eventphone.de/doku/
  - SIP Configuration Hints: https://eventphone.de/doku/sip_configuration_hints
  - SIP with `baresip`: https://eventphone.de/doku/sip_with_baresip
  - Call Groups: https://eventphone.de/doku/call_groups
- **`baresip` Documentation:**
  - Wiki & Overview: https://github.com/baresip/baresip/wiki
  - Configuration (`call_max_calls`, `call_hold_other_calls`, `audio_source`, `rtp_ports`): https://github.com/baresip/baresip/wiki/Configuration
  - Modules (`aufile`, `aubridge`, `ctrl_tcp`, `g711`, `menu`): https://github.com/baresip/baresip/wiki/Modules
- **systemd Service Sandboxing (`systemd.exec`):** https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html

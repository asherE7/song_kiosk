# Song Kiosk Setup Guide

This guide deploys the Song Kiosk to Raspberry Pi OS. The kiosk web server binds only to `127.0.0.1:8080` for Chromium running on the Pi. A separate DJ interface listens on `0.0.0.0:8081` (`DJ_HOST`/`DJ_PORT`) so a laptop on the same LAN can open `http://<pi-ip>:8081/` and sign in with the admin PIN. Both the kiosk Pi and FPP rely on a trusted local network; do not expose the DJ port to the public internet.

It combines the former `DEPLOYMENT_GUIDE.md`, `WINSCP_GUIDE.md`, `STARTUP_SPLASH.md`, and `POWER_SETUP.md` into a single walkthrough, in setup order. On a fresh Pi, the fastest path is [Quick install with setup.sh](#quick-install-with-setupsh); the manual walkthrough follows.

## Contents

1. [Before you begin](#before-you-begin)
2. [Configure the Pi service environment](#1-configure-the-pi-service-environment)
3. [Connect to the Pi with WinSCP](#2-connect-to-the-pi-with-winscp)
4. [Transfer the runtime files](#3-transfer-the-runtime-files)
5. [Start and verify the server](#4-start-and-verify-the-server)
6. [Configure the desktop kiosk (startup splash)](#5-configure-the-desktop-kiosk-startup-splash)
7. [Set up the power controls](#6-set-up-the-kiosk-pi-power-controls-optional)
8. [Smoke-test the kiosk](#7-smoke-test-the-kiosk)
9. [Updating an existing installation](#updating-an-existing-installation)

## Quick install with setup.sh

On a fresh Raspberry Pi OS Trixie Desktop installation, download only `setup.sh` and run the menu-driven installer. The GitHub repository must be public so the Pi can fetch the runtime files. It installs packages, the service, credentials, power/clock permissions, desktop autologin, the Chromium kiosk launcher, and the wallpaper:

```sh
curl -fsSL https://raw.githubusercontent.com/asherE7/song_kiosk/main/setup.sh -o setup.sh
chmod +x setup.sh
sudo ./setup.sh
```

If `curl` is unavailable, or you copied the file from Windows, transfer just `setup.sh` to the Pi and run `sudo bash setup.sh`.

Choose **Install / Update**. Each run downloads the current runtime files and, when the repository contains one, the latest `setup.sh` from `asherE7/song_kiosk` branch `main`, verifies them, and preserves `/etc/songkiosk.env`, `playlist_config.json`, `lights_config.json`, `settings.json`, `admin_pin.json`, and `dj_data.json`. The downloaded `setup.sh` is installed in the kiosk directory and linked to `/usr/local/bin/kioskconfig`, so `sudo kioskconfig` works from any directory and reflects the newest downloaded version; if the archive has no `setup.sh`, the running copy is installed instead. Use `--ref` to install a different branch, tag, or commit, and `--repo` to use a fork. Use **Setup / Reconfigure** to change credentials, repair an installation, or reapply desktop settings, and **Uninstall** to remove everything kiosk-specific; those commands use the installed copy and work without a download. For automation, `setup.sh` also accepts `install`, `setup credentials`, `setup repair`, `setup desktop`, and `uninstall` as direct commands. Run `./setup.sh --help` for the full directions.

The manual steps below describe the same deployment if you prefer to do it by hand or need to troubleshoot.

## Before you begin

You need:

- Raspberry Pi OS Trixie Desktop (or a compatible Pi desktop with Chromium and labwc).
- A Pi account with a desktop session. The manual steps use an account named `kiosk`; `setup.sh` installs for the desktop account that runs it and adds a systemd drop-in, so a separate `kiosk` account is optional.
- SSH/SFTP enabled on the Pi and a Windows transfer tool such as WinSCP.
- The FPP controller's LAN address and FPP login.
- A private six-digit kiosk PIN that is not `100713`, `123456`, or `000000`.
- Optionally, a laptop on the same LAN to use DJ Mode at `http://<pi-ip>:8081/`.

Set `FPP_URL` in `/etc/songkiosk.env` (see below). Do not put the FPP username/password or the admin PIN into source code. Run the project tests on the development machine before deployment:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The tests mock FPP and Tuya calls and do not reboot, shut down, or switch either device.

## 1. Configure the Pi service environment

On the Pi, create the environment file used by `songkiosk.service`:

```sh
sudo nano /etc/songkiosk.env
```

Add your actual FPP credentials and a private PIN (replace every example value):

```ini
FPP_URL=http://192.168.50.141
FPP_USERNAME=your_fpp_username
FPP_PASSWORD=your_fpp_password
ADMIN_PIN=573924
TUYA_API_URL=https://openapi.tuyaus.com
TUYA_ACCESS_ID=your_tuya_access_id
TUYA_ACCESS_SECRET=your_tuya_access_secret
TUYA_DEVICE_ID=your_smart_plug_device_id
# Optional: set this if the outlet reports multiple switch data points.
TUYA_SWITCH_CODE=switch_1
# Optional DJ interface overrides (defaults shown).
# DJ_HOST=0.0.0.0
# DJ_PORT=8081
# DJ_MAX_AUDIO_MB=200
```

Use your own six-digit PIN. Avoid extra spaces around `=`. The DJ interface is enabled by default on `0.0.0.0:8081`. Set `DJ_HOST=127.0.0.1` to keep it local to the Pi, `DJ_PORT=0` to disable it, or another port if 8081 is already used. `DJ_MAX_AUDIO_MB` limits DJ audio uploads (1–2048 MB). Allowing port 8081 through any firewall on the Pi is only necessary if your network filters LAN traffic; keep this port restricted to your trusted LAN. Save, then restrict access:

```sh
sudo chown root:root /etc/songkiosk.env
sudo chmod 600 /etc/songkiosk.env
```

Systemd reads this file (via `EnvironmentFile=/etc/songkiosk.env`) before starting the unprivileged `kiosk` service. Keep it off the Windows project folder, out of source control, and do not send its contents in chat or screenshots. If FPP or Tuya credentials contain characters special to systemd environment-file syntax, quote and escape them according to systemd's `EnvironmentFile` rules.

The Tuya values are required only for the FPP smart-outlet controls. For the click-by-click instructions to pair the plug, create the cloud project, authorize APIs, link the app account, and find the required IDs and keys, see the [beginner FPP and Tuya setup guide](FPP_REMOTE_POWER_IMPLEMENTATION_GUIDE.md). Keep the Access Secret private. The kiosk uses Tuya cloud at runtime; its internet path must remain available when the bridge router is powered off.

The PIN protects the startup gate, the admin menu, and DJ Mode. DJ Mode uses the same PIN with a separate 12-hour DJ session and shared wrong-PIN lockout; the kiosk admin API remains loopback-only, and FPP credentials are never sent to the DJ browser. The PIN is not a substitute for keeping the Pi and FPP controller on a trusted network, because the DJ interface and FPP use unencrypted HTTP.

## 2. Connect to the Pi with WinSCP

This guide uses **SFTP**, a secure file-transfer protocol carried over SSH, to copy files from the Windows project folder to the Pi over your local network.

### Enable SSH on the Pi

If SSH is not already enabled, open Raspberry Pi Configuration or run `sudo raspi-config` on the Pi, enable SSH in the interface options, and apply the change. Keep SSH available only on your trusted local network. Do not expose port 22 to the public internet.

### Find the Pi's network address

On the Pi, open a terminal and run:

```sh
hostname -I
```

Use the Pi's local address (for example, `192.168.1.42`) in WinSCP. You can also try `raspberrypi.local` if the hostname has not been changed and your network supports local hostname discovery. If neither works, find the Pi's address in your router's connected-device list.

### Connect

1. Install WinSCP from its official website: [winscp.net](https://winscp.net/).
2. Open WinSCP and choose **New Site**.
3. Set **File protocol** to **SFTP** and **Port number** to **22**.
4. Enter the Pi's address as **Host name**.
5. Enter the Pi account's **User name** and its password, or select the private key if your SSH login uses a key.
6. Select **Login**.
7. On a first connection, WinSCP may ask you to trust the Pi's SSH host key. Accept it only if you intended to connect to your Pi. If WinSCP later reports that the saved host key has changed unexpectedly, stop and verify the Pi rather than accepting the new key automatically.

The account used for SFTP must be able to write to `/home/kiosk/songkiosk/` for the direct-upload method below. If you do not have a `kiosk` login, or WinSCP reports **Permission denied**, use the [staging-folder method](#if-direct-upload-is-denied-use-a-staging-folder).

## 3. Transfer the runtime files

The kiosk files belong in `/home/kiosk/songkiosk/`. Upload or overwrite these runtime files:

- `server.py` — kiosk server, including the splash readiness image route and DJ listener
- `index.html` — main kiosk page, including the “Kiosk Disabled” recovery overlay
- `dj.html` — LAN DJ interface page (audio playlists, uploads, light shows)
- `songkiosk_time_control.py` — source for the optional kiosk clock helper
- `startup.html` — local full-screen Falcon Christmas splash page
- `kiosk-start.sh` — Chromium kiosk launcher
- `Site Logo Transparent 4.png` — logo used by the splash and desktop background
- `songkiosk.service` — needed only for first-time service installation or when updating the unit

Do **not** transfer `.venv`, `__pycache__`, `/etc/songkiosk.env`, or the whole project directory. The Pi uses its system Python and its own protected environment file. Keep the existing protected `/etc/songkiosk.env`; it is separate from `/home/kiosk/songkiosk/`.

### Upload directly to the kiosk folder

After login, WinSCP shows the Windows files in one pane and the Pi files in the other.

1. In WinSCP's **local** pane, browse to the project folder containing `server.py` and the logo.
2. In the **remote** pane, open `/home/kiosk/songkiosk/`.
3. Select the files listed above in the local pane and drag them to the remote pane, or select **Upload**.
4. If asked whether to overwrite existing files, choose **Overwrite**. Leave other existing kiosk files in place.
5. Wait for the transfer queue to finish and check that all files appear in the remote pane.

WinSCP's automatic transfer mode is fine; it transfers the PNG as binary and preserves the text files correctly.

### If direct upload is denied: use a staging folder

Use your normal Raspberry Pi desktop/SSH login and upload the files to a folder inside that account's home directory, such as `songkiosk-upload`. Create the folder in the remote pane if needed. Then open a terminal on the Pi and copy the files into the service's kiosk directory with administrator permission:

```sh
sudo cp ~/songkiosk-upload/server.py \
  ~/songkiosk-upload/index.html \
  ~/songkiosk-upload/dj.html \
  ~/songkiosk-upload/songkiosk_time_control.py \
  ~/songkiosk-upload/startup.html \
  ~/songkiosk-upload/kiosk-start.sh \
  ~/songkiosk-upload/'Site Logo Transparent 4.png' \
  /home/kiosk/songkiosk/
```

If you chose a different staging folder, adjust the source paths. Add `songkiosk.service` to the command on a first install or when the unit changed.

### Fix ownership and launcher permissions

Run these on the Pi after either upload method:

```sh
sudo chown kiosk:kiosk /home/kiosk/songkiosk
sudo chmod u+rwx /home/kiosk/songkiosk
sudo chown kiosk:kiosk /home/kiosk/songkiosk/server.py \
  /home/kiosk/songkiosk/index.html \
  /home/kiosk/songkiosk/dj.html \
  /home/kiosk/songkiosk/songkiosk_time_control.py \
  /home/kiosk/songkiosk/startup.html \
  /home/kiosk/songkiosk/kiosk-start.sh \
  '/home/kiosk/songkiosk/Site Logo Transparent 4.png'
sudo chmod +x /home/kiosk/songkiosk/kiosk-start.sh
```

The server creates `/home/kiosk/songkiosk/playlist_config.json` on first start with an empty playlist grid. Add playlist tiles from the kiosk's Settings playlist manager. The `kiosk` service account needs write permission to the project directory so it can save playlist changes. If this file already exists, preserve it during updates and ensure it is owned by `kiosk`:

```sh
if [ -f /home/kiosk/songkiosk/playlist_config.json ]; then
  sudo chown kiosk:kiosk /home/kiosk/songkiosk/playlist_config.json
fi
```

The server also creates `lights_config.json` on first start to remember the idle lights playlist selected from **Menu → Manage Lights**. The idle playlist loops only when FPP is idle and the song queue is empty; queued songs take priority, and the idle lights resume when the queue drains. During DJ Mode the idle lights keep running when nothing else is playing, and they stay in sync with audio-only playlists started from the DJ **Audio** tab; light sequences and shows temporarily replace them. Preserve this file during updates and ensure it is writable by the service account:

```sh
if [ -f /home/kiosk/songkiosk/lights_config.json ]; then
  sudo chown kiosk:kiosk /home/kiosk/songkiosk/lights_config.json
fi
```

The server also creates `settings.json` with the current queue, volume, admin-modal inactivity timeout, and FPP outlet shutdown-delay defaults. Existing settings files are migrated to include the new delay. After an admin changes the shared startup/admin PIN, it stores only a salted hash in `admin_pin.json` with owner-only permissions. Preserve these files during updates. If `admin_pin.json` is missing, the server falls back to `ADMIN_PIN` from `/etc/songkiosk.env`.

DJ Mode stores its active flag, saved audio playlists, saved light shows, and current DJ playback in `dj_data.json`. Existing files are validated and rewritten atomically on every change; preserve this file during updates and keep it owned by the service account. If it is missing, the server creates a fresh one on start. Generated FPP playlists use the reserved `__songkiosk_dj_` prefix, are hidden from kiosk playlist selectors, and are cleaned up when no longer in use.

Open **Menu > Settings** after entering the admin PIN to adjust queue capacity, volume limits and step, the admin inactivity timeout, or the delay before the FPP outlet turns off. The same screen changes the shared startup/admin PIN after verifying the current PIN. Settings and the changed PIN persist across restarts.

### Install the service unit (first install only)

If this is the first installation, make sure `songkiosk.service` is in `/home/kiosk/songkiosk/`, then install and enable it:

```sh
sudo install -o root -g root -m 644 \
  /home/kiosk/songkiosk/songkiosk.service \
  /etc/systemd/system/songkiosk.service
sudo systemctl daemon-reload
sudo systemctl enable songkiosk.service
```

If you update `songkiosk.service` later, install the new unit and run `sudo systemctl daemon-reload` again. The current unit runs Python as the unprivileged `kiosk` user and loads `/etc/songkiosk.env`.

## 4. Start and verify the server

Restart the service after copying the files and configuring the environment:

```sh
sudo systemctl restart songkiosk.service
sudo systemctl --no-pager --full status songkiosk.service
```

The status should show `active (running)`. Confirm the startup image is served locally:

```sh
curl -sS -o /dev/null -w '%{http_code}\n' \
  http://127.0.0.1:8080/startup-logo.png
```

It should print `200`. Confirm the server is listening on loopback, not all interfaces:

```sh
ss -ltn | grep ':8080'
```

The local address should be `127.0.0.1:8080`. Confirm the DJ interface is listening on its LAN port (8081 by default; skip this check if you set `DJ_PORT=0`):

```sh
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8081/
ss -ltn | grep ':8081'
```

The curl command should print `200` and the listen address should include `0.0.0.0:8081` (or `127.0.0.1:8081` if you chose `DJ_HOST=127.0.0.1`). From another computer on the same LAN, open `http://<pi-ip>:8081/`. If the service fails, inspect its logs:

```sh
sudo journalctl -u songkiosk.service -n 80 --no-pager
```

Common startup errors include missing `FPP_USERNAME`, `FPP_PASSWORD`, or `ADMIN_PIN`; a PIN with other than six ASCII digits; a known default PIN; an incorrect `FPP_URL` in `/etc/songkiosk.env`; or an invalid or already-used `DJ_PORT`.

## 5. Configure the desktop kiosk (startup splash)

File transfer alone does not change the desktop wallpaper or Chromium autostart. This section adds two layers to startup:

- The desktop background is set to the Falcon Christmas logo. This covers the desktop during the delay before the graphical session starts Chromium.
- Chromium launches directly into a local full-screen splash page. The splash remains visible while the kiosk server starts, then automatically opens the existing PIN page.

The splash is local and does not need network access; it checks the server through the Pi's loopback interface and remains visible for at least five seconds, even if the server responds immediately. Once the server is ready and the minimum display time has elapsed, the splash slides away before opening the PIN page; reduced-motion preferences skip that exit animation. Failed playlist starts remain in the queue and are retried instead of being silently discarded.

The Chromium launcher uses `--password-store=basic` to avoid an interactive desktop keyring-unlock prompt during unattended startup. Do not save passwords in Chromium on this kiosk; the basic store does not encrypt saved browser passwords.

The desktop session must be logged in as the account that owns the graphical session. The steps below assume that account is `kiosk`; if it is another account, use that account's home directory and make sure it can read the kiosk files.

### Use the logo as the desktop background

In the Trixie desktop's background/appearance settings, choose:

`/home/kiosk/songkiosk/Site Logo Transparent 4.png`

This is what hides the normal desktop background before Chromium has opened. If desired, disable desktop icons and set the panel to auto-hide in the desktop's appearance/panel settings.

### Add the Chromium launcher to labwc

Raspberry Pi OS Trixie Desktop uses labwc. Work as the same Linux account that logs into the desktop (check with `whoami`; the home folder is shown by `echo "$HOME"`). Open a terminal on the Pi or connect to it over SSH. First inspect the existing autostart file and locate its Chromium command:

```sh
ls -la ~/.config/labwc
grep -nEi 'chromium|index\.html|kiosk' ~/.config/labwc/autostart
nano ~/.config/labwc/autostart
```

In the file, replace the existing line that launches Chromium with this launcher line:

```sh
/home/kiosk/songkiosk/kiosk-start.sh &
```

Keep unrelated autostart lines unchanged. Ensure only one Chromium kiosk launcher is enabled: do not leave the old Chromium command in place or add a second launcher, or two browser windows may open. If `~/.config/labwc/autostart` does not exist, create the directory with `mkdir -p ~/.config/labwc` and then open the file in nano. If it exists but has no Chromium line, inspect other autostart files before adding the launcher. Do not remove `songkiosk.service`; it runs the web server and is separate from the desktop browser.

Log out and back in, or reboot, to test. Chromium should show the Falcon logo while waiting for the local server, then switch to the Startup PIN screen. Enter the configured PIN to reveal the song screen. Opening the admin menu still requires a separate PIN entry.

If the PIN screen does not appear, check that `songkiosk.service` is running and that `startup.html`, `server.py`, and the logo are all in `/home/kiosk/songkiosk/`.

## 6. Set up the kiosk-Pi power controls (optional)

The Kiosk Pi reboot and shutdown buttons only work after this step. The kiosk web server must remain unprivileged (`User=kiosk`). These actions use `sudo -n /usr/bin/systemctl ...`, so the Pi needs a sudoers rule that permits only those two exact commands. This setup is separate from the FPP and smart-outlet controls below. Make sure `/etc/songkiosk.env` is already configured as described in [step 1](#1-configure-the-pi-service-environment).

1. Confirm the systemctl path:

   ```bash
   command -v systemctl
   ```

   The commands in `server.py` expect `/usr/bin/systemctl`. If the path differs on the Pi, update the two fixed command paths in `start_power_action()` and use the same path below.

2. Create a sudoers drop-in using `visudo`:

   ```bash
   sudo visudo -f /etc/sudoers.d/songkiosk-power
   ```

   Add this line:

   ```sudoers
   kiosk ALL=(root) NOPASSWD: /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff
   ```

3. Validate sudoers syntax and the installed permission without running either power action:

   ```bash
   sudo chmod 0440 /etc/sudoers.d/songkiosk-power
   sudo visudo -c
   sudo -l -U kiosk
   sudo -u kiosk sudo -n -l /usr/bin/systemctl reboot
   sudo -u kiosk sudo -n -l /usr/bin/systemctl poweroff
   ```

   The `kiosk` account should be allowed to run only the listed systemctl operations without a password. These commands list permissions; they do not execute the power operations. Do not test by running `sudo -n /usr/bin/systemctl reboot` or `sudo -n /usr/bin/systemctl poweroff` unless you intend to trigger them.

4. Make sure the current `server.py` and `index.html` are deployed to `/home/kiosk/songkiosk` (see [step 3](#3-transfer-the-runtime-files)), then restart and inspect the service:

   ```bash
   sudo systemctl restart songkiosk.service
   sudo systemctl status songkiosk.service
   ```

Kiosk-Pi reboot, shutdown, and sleep are guarded by the shared admin PIN session and a slide-to-confirm control. Sleep displays an animated Falcon Christmas screensaver in the browser; it does not power down the display hardware, and audio plus the server continue running. Tap the screen and enter the admin PIN to wake.

### FPP Pi and Tuya smart outlet

1. Follow the [beginner FPP and Tuya setup guide](FPP_REMOTE_POWER_IMPLEMENTATION_GUIDE.md) to pair the XH-TW1P, create the cloud project, authorize APIs, link the app account, and obtain the credentials. Add the four required `TUYA_*` values to `/etc/songkiosk.env`; restart the service after changing them.
2. Open **Menu → Power** and tap **Check Smart Outlet**. The kiosk confirms the Tuya cloud can see the outlet and discovers its switch data point. If the check reports multiple or no switch data points, set `TUYA_SWITCH_CODE` to the switch code returned for that outlet in Tuya and restart the service. FPP outlet actions stay unavailable until this diagnostic succeeds.
3. Use **Settings** to adjust **Delay before FPP outlet turns off** (5–300 seconds; default 30). On shutdown, the kiosk first sends FPP its documented graceful OS shutdown command, then waits this delay before turning the outlet off. The bridge router also loses power. **Turn FPP Outlet On** restores power later; shutdown does not automatically turn it back on.
4. **Reboot FPP** opens a choice: **Software Reboot** leaves the outlet on, or **Graceful Shutdown + Outlet Cycle** waits the configured delay, turns the outlet off for five seconds, and turns it back on to boot FPP and the bridge router. FPP shutdown/reboot, outlet power-on, and outlet-cycle actions require sliding the confirmation control all the way to the end; releasing early cancels the action.

The kiosk's normal tests mock FPP and Tuya requests and never actuate either device. Confirm outlet reachability with **Check Smart Outlet** on the installed kiosk before using power actions. If the diagnostic fails, verify the Tuya project region, enabled APIs, linked app account, device ID, and the kiosk's home-network internet connection. Never expose the Tuya secret or FPP password to the browser or source control.

### Enable kiosk clock settings (optional)

The Settings screen changes the kiosk Pi clock through a fixed, root-owned helper. Install it outside the project directory so the `kiosk` service account cannot modify a program it can run as root:

```sh
sudo install -o root -g root -m 755 \
  /home/kiosk/songkiosk/songkiosk_time_control.py \
  /usr/local/sbin/songkiosk_time_control.py
```

Allow the service account to run only that helper with no command-line arguments:

```sh
sudo visudo -f /etc/sudoers.d/songkiosk-time
```

Add:

```sudoers
kiosk ALL=(root) NOPASSWD: /usr/local/sbin/songkiosk_time_control.py ""
```

Then validate the sudoers file and permission without changing the clock:

```sh
sudo chmod 0440 /etc/sudoers.d/songkiosk-time
sudo visudo -c
sudo -u kiosk sudo -n -l /usr/local/sbin/songkiosk_time_control.py
```

The helper validates every setting and invokes only fixed `timedatectl` and `systemctl` operations without a shell. NTP synchronization uses `systemd-timesyncd`; ensure that service is installed on the kiosk Pi. If the helper is not installed or permitted, kiosk clock controls report an error and do not claim success.

The Settings screen also updates FPP through its documented settings API. FPP always keeps NTP synchronization enabled; the screen sets its time zone and shared NTP server, but does not offer a manual FPP clock or an NTP-off switch because those settings are not supported by FPP. If FPP's **Use NTP Server from DHCP** setting is enabled, the DHCP-provided server may override the shared server; the kiosk reports this condition but does not change FPP's network configuration.

## 7. Smoke-test the kiosk

On the Pi's touchscreen, verify:

1. The splash transitions to the startup PIN gate and then to the song screen.
2. Tapping a playlist opens the playback-mode screen. Back returns without queueing; Play normally, Repeat playlist, and Shuffle playlist add the selected mode to the queue. Repeat song is accepted only when the FPP playlist contains exactly one sequence.
3. A queued playlist starts with its selected mode when FPP is idle. Duplicate songs and a full queue are rejected with a message.
4. If FPP is temporarily unavailable, the status banner appears. If a playlist start fails, the song and its selected mode stay queued and the server retries after a delay.
5. Admin unlock, volume, and queue controls work as expected. Sleep shows the animated Falcon Christmas screensaver and waking requires the admin PIN.
6. Open Playlist Manager by tapping the Now playing panel, then Up next twice, then Now playing again, all within five seconds. Confirm a keypad digit updates its dot and Cancel closes the keypad; repeat the sequence, enter the admin PIN, then add/remove/reorder playlists and save. Confirm the home-screen buttons update and the arrangement remains after restarting the service.
7. Kiosk-Pi reboot/shutdown controls require the sudoers setup in [step 6](#6-set-up-the-kiosk-pi-power-controls-optional). FPP outlet controls require Tuya setup and a successful outlet check. Do not test any power action unless you intend to perform it; outlet actions also affect the bridge router.
8. Open **Menu → Manage Lights**, choose an FPP playlist, and save. Confirm it starts looping when FPP is idle and the queue is empty. Queue a song and confirm the idle lights stop so the song can play; when the queue empties, confirm the idle lights return. **Clear** removes the idle selection.

### DJ Mode from a laptop

1. While the kiosk is running, open `http://<pi-ip>:8081/` on a laptop on the same LAN and enter the admin PIN. The PIN unlocks a 12-hour DJ session stored only in that browser tab/session.
2. On the **Audio** tab, browse the FPP audio library, build and save playlists, or upload one or more audio files or a whole folder at once (MP3, M4A, AAC, FLAC, WAV, OGG, or OPUS). Unsupported files are skipped, existing filenames are rejected rather than overwritten, and successful uploads are added to the playlist builder. Play, pause, resume, skip, stop, and change FPP volume from the bottom transport bar. Pausing keeps the current playlist, track, and position; Prev and Next are disabled until playback resumes or stops. When an idle lights playlist is configured, audio-only playback runs as background audio while the idle lights keep playing; tracks still advance, repeat, and stop through the DJ transport controls, and the idle lights continue when the audio ends.
3. On the **Lights** tab, play an FPP sequence immediately or build a saved show from sequences with repeat counts, then play it from the saved list. If a sequence has linked audio (the media filename in the sequence header, or an audio file with the same base name), FPP plays the lights and that audio together. Sequences without linked audio play lights only.
4. Choose **Enable DJ Mode**. DJ controls are locked until DJ Mode is active; while it is active, the Pi touchscreen shows the Christmas-themed **Kiosk Disabled** overlay, the guest queue is paused, and kiosk request/admin mutations return HTTP 423.
5. To end DJ Mode from the DJ page, choose **Exit DJ Mode** and pick **Resume guest queue** or **Clear guest queue**. To end it from the Pi touchscreen, tap **Kiosk Disabled**, enter the admin PIN, and make the same queue choice. Both paths stop DJ playback, revoke DJ sessions when exiting from the kiosk, and return the kiosk to normal operation. If the kiosk browser had not reached the normal screen yet, it returns to the startup PIN gate.

DJ Mode state, saved playlists, and saved shows survive service restarts in `dj_data.json`. The kiosk's own API remains reachable only on `127.0.0.1:8080`; the separate DJ listener serves only `/dj.html` and `/dj/*` routes, and FPP credentials are never exposed to the browser. The DJ page is plain HTTP, so use it only on a trusted local network. FPP authentication also uses HTTP Basic Auth over HTTP.

The playlist button selection and order are stored in `playlist_config.json`; do not overwrite this file when updating the kiosk. The idle lights playlist is stored in `lights_config.json`; DJ playlists, shows, and DJ state are stored in `dj_data.json`; preserve these too. The queue, DJ runtime, and PIN lockout/session state are in memory. A service restart clears queued songs and active admin/DJ tokens, but restores DJ Mode if it was active. FPP authentication currently uses HTTP Basic Auth over HTTP, so only use it on a trusted/isolated local network.

## Updating an existing installation

The simplest update is to run the installer again. It downloads and verifies the current runtime files and `setup.sh`, then preserves `/etc/songkiosk.env` and the saved kiosk JSON files:

```sh
sudo kioskconfig
# choose Setup / Reconfigure -> Repair installation, or Install / Update
```

You can also download a fresh `setup.sh` and run `sudo ./setup.sh install`; add `--ref v1.6-stable` to pin a release instead of following `main`.

If you update by hand instead:

1. Keep the existing protected `/etc/songkiosk.env`; do not overwrite it with a project copy.
2. Run the tests on the development machine.
3. Transfer and overwrite `server.py`, `index.html`, `dj.html`, `startup.html`, `kiosk-start.sh`, `songkiosk_time_control.py`, and the logo. Preserve `playlist_config.json`, `lights_config.json`, `settings.json`, `admin_pin.json`, and `dj_data.json`; they contain the selected playlists, idle lights playlist, admin settings, hashed shared PIN (if changed), and DJ state. If the time helper changed, reinstall its root-owned copy as described in [clock settings](#enable-kiosk-clock-settings-optional).
4. Reapply executable permission to `kiosk-start.sh` if necessary.
5. Restart `songkiosk.service`, check its status and logs, then complete the smoke test above.
6. Install the service unit and run `daemon-reload` only if `songkiosk.service` itself changed.

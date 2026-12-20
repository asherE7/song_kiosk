# Song Kiosk Deployment Guide

This guide deploys the Song Kiosk to Raspberry Pi OS. The kiosk web server binds only to `127.0.0.1:8080` for Chromium running on the Pi. A separate LAN DJ interface listens on `0.0.0.0:8081` by default (`DJ_HOST`/`DJ_PORT`) and requires the admin PIN; open `http://<pi-ip>:8081/` from a laptop on the same network. Both the Pi and FPP rely on a trusted local network; do not expose the DJ port to the public internet.

For screenshots and WinSCP connection details, see [WINSCP_GUIDE.md](WINSCP_GUIDE.md). For desktop wallpaper and labwc autostart details, see [STARTUP_SPLASH.md](STARTUP_SPLASH.md). For the narrowly scoped sudo permission for reboot/shutdown controls, see [POWER_SETUP.md](POWER_SETUP.md).

## Quick install with setup.sh

On a fresh Raspberry Pi OS Trixie Desktop installation, download only `setup.sh` and run the menu-driven installer. The GitHub repository must be public so the Pi can fetch the runtime files:

```sh
curl -fsSL https://raw.githubusercontent.com/asherE7/song_kiosk/main/setup.sh -o setup.sh
chmod +x setup.sh
sudo ./setup.sh
```

If `curl` is unavailable, or you copied the file from Windows, transfer just `setup.sh` to the Pi and run `sudo bash setup.sh`.

Choose **Install / Update** for a first-time install or update. The script downloads the current runtime files and, when the repository contains one, the latest copy of `setup.sh` from `asherE7/song_kiosk` branch `main`, verifies them, and installs them while preserving `/etc/songkiosk.env` (including optional `DJ_HOST`, `DJ_PORT`, and `DJ_MAX_AUDIO_MB` overrides) and the saved kiosk JSON files, including `dj_data.json`, on re-runs. It handles packages, the service, credentials, power/clock permissions, desktop autologin, the Chromium launcher, and the wallpaper. The downloaded `setup.sh` is installed in the kiosk directory and linked to `/usr/local/bin/kioskconfig`, so later you can run `sudo kioskconfig` from any directory and it reflects the newest downloaded version; if the archive has no `setup.sh`, the running copy is installed instead. Use `--ref` to install a different branch, tag, or commit (for example `sudo ./setup.sh --ref v1.6-stable install`) and `--repo` to use a fork. Commands that do not download (credentials, desktop, uninstall) work offline from the installed copy. The same script provides **Setup / Reconfigure** and **Uninstall** options, and accepts `install`, `setup credentials`, `setup repair`, `setup desktop`, and `uninstall` as direct commands. Run `./setup.sh --help` for all directions.

The manual steps below remain available for troubleshooting or a hand-built deployment.

## Before you begin

You need:

- Raspberry Pi OS Trixie Desktop (or a compatible Pi desktop with Chromium and labwc).
- A Pi account with a desktop session. The manual steps use an account named `kiosk`; `setup.sh` installs for the desktop account that runs it and adds a systemd drop-in, so a separate `kiosk` account is optional.
- SSH/SFTP enabled on the Pi and a Windows transfer tool such as WinSCP.
- The FPP controller's LAN address and FPP login.
- A private six-digit kiosk PIN that is not `100713`, `123456`, or `000000`.

Set `FPP_URL` in `/etc/songkiosk.env` (see below). Do not put the FPP username/password or the admin PIN into source code. Run the project tests on the development machine before deployment:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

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
# Optional if the outlet reports multiple switch data points.
TUYA_SWITCH_CODE=switch_1
# Optional DJ interface overrides (defaults shown).
# DJ_HOST=0.0.0.0
# DJ_PORT=8081
# DJ_MAX_AUDIO_MB=200
```

Use your own six-digit PIN and the Tuya endpoint matching your cloud-project region. Tuya values are required for FPP smart-outlet controls; see [SONGKIOSK_GUIDE.md](SONGKIOSK_GUIDE.md#fpp-pi-and-tuya-smart-outlet) for Tuya cloud setup. Avoid extra spaces around `=`. The DJ interface is enabled on `0.0.0.0:8081` by default; set `DJ_HOST=127.0.0.1` to keep it local, `DJ_PORT=0` to disable it, or another port if 8081 is taken (it cannot use the kiosk's 8080). If a firewall on the Pi filters LAN traffic, allow your DJ laptop to reach the DJ port, and never forward it from the internet. Save, then restrict access:

```sh
sudo chown root:root /etc/songkiosk.env
sudo chmod 600 /etc/songkiosk.env
```

Systemd reads this file before starting the unprivileged `kiosk` service. Keep it off the Windows project folder, out of source control, and do not send its contents in chat or screenshots. If FPP or Tuya credentials contain characters special to systemd environment-file syntax, quote and escape them according to systemd's `EnvironmentFile` rules.

## 2. Transfer the runtime files

The kiosk files belong in `/home/kiosk/songkiosk/`. Upload or overwrite the runtime files directly in that directory with WinSCP:

- `server.py`
- `index.html`
- `dj.html`
- `startup.html`
- `kiosk-start.sh`
- `Site Logo Transparent 4.png`
- `songkiosk.service` (needed only for first-time service installation or when updating the unit)

Do **not** transfer `.venv`, `__pycache__`, `/etc/songkiosk.env`, or the whole project directory. The Pi uses its system Python and its own protected environment file. Keep the existing protected `/etc/songkiosk.env`; it is separate from `/home/kiosk/songkiosk/`.

See [WINSCP_GUIDE.md](WINSCP_GUIDE.md) for connecting to the Pi. After direct upload, fix ownership and launcher permissions:

```sh
sudo chown kiosk:kiosk /home/kiosk/songkiosk
sudo chmod u+rwx /home/kiosk/songkiosk
sudo chown kiosk:kiosk /home/kiosk/songkiosk/server.py \
  /home/kiosk/songkiosk/index.html \
  /home/kiosk/songkiosk/dj.html \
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

If WinSCP cannot write to `/home/kiosk/songkiosk/`, upload the files to a staging folder such as `~/songkiosk-upload`, then copy them into `/home/kiosk/songkiosk/` with `sudo cp` before applying the ownership and permission commands above.

If this is the first installation, upload `songkiosk.service` into `/home/kiosk/songkiosk/` as well, then install and enable the provided service unit:

```sh
sudo install -o root -g root -m 644 \
  /home/kiosk/songkiosk/songkiosk.service \
  /etc/systemd/system/songkiosk.service
sudo systemctl daemon-reload
sudo systemctl enable songkiosk.service
```

If you update `songkiosk.service` later, install the new unit and run `sudo systemctl daemon-reload` again. The current unit runs Python as the unprivileged `kiosk` user and loads `/etc/songkiosk.env`.

## 3. Start and verify the server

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

The local address should be `127.0.0.1:8080`. Confirm the LAN DJ interface is also listening (default port 8081; skip if `DJ_PORT=0`):

```sh
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8081/
ss -ltn | grep ':8081'
```

The curl command should print `200`. The DJ listener is served by `DJHandler` and only exposes the DJ page and `/dj/*` API; the kiosk API stays loopback-only. If another device cannot reach `http://<pi-ip>:8081/`, check `DJ_HOST`, the Pi firewall, and that the laptop is on the same trusted LAN. If the service fails, inspect its logs:

```sh
sudo journalctl -u songkiosk.service -n 80 --no-pager
```

Common startup errors include missing `FPP_USERNAME`, `FPP_PASSWORD`, or `ADMIN_PIN`; a PIN with other than six ASCII digits; a known default PIN; an incorrect `FPP_URL` in `/etc/songkiosk.env`; or an invalid `DJ_PORT` (including one that collides with 8080). FPP outlet controls remain unavailable until the Tuya settings are correct and **Check Smart Outlet** succeeds.

## 4. Configure the desktop kiosk

Follow the wallpaper and labwc autostart instructions in [STARTUP_SPLASH.md](STARTUP_SPLASH.md). Ensure only one Chromium kiosk launcher is enabled. The launcher should execute:

```sh
/home/kiosk/songkiosk/kiosk-start.sh &
```

Log out and back in, or reboot. Chromium should show the startup splash, then open the PIN gate. Enter the configured PIN to reveal the song screen. Opening the admin menu still requires a PIN entry.

## 5. Smoke-test the kiosk

On the Pi's touchscreen, verify:

1. The splash transitions to the startup PIN gate and then to the song screen.
2. A song request appears in the queue and starts when FPP is idle.
3. Duplicate songs and a full queue are rejected with a message.
4. If FPP is temporarily unavailable, the status banner appears. If a playlist start fails, the song stays queued and the server retries after a delay.
5. Admin unlock, volume, and queue controls work as expected. Sleep shows the animated Falcon Christmas screensaver and waking requires the admin PIN.
6. Open Playlist Manager by tapping the Now playing panel, then Up next twice, then Now playing again, all within five seconds. Confirm a keypad digit updates its dot and Cancel closes the keypad; repeat the sequence, enter the admin PIN, then add/remove/reorder playlists and save. Confirm the home-screen buttons update and the arrangement remains after restarting the service.
7. Kiosk-Pi reboot/shutdown controls require the sudoers setup in [POWER_SETUP.md](POWER_SETUP.md). FPP outlet controls require Tuya setup and a successful outlet check. Do not test any power action unless you intend to perform it; outlet actions also affect the bridge router.
8. From a laptop on the LAN, open `http://<pi-ip>:8081/`, sign in with the admin PIN, and enable DJ Mode. Confirm the touchscreen shows **Kiosk Disabled** and guest requests are rejected while DJ Mode is active. Build/save an audio playlist (and optionally upload multiple audio files or a folder) and a light show, play them, and verify Prev/Next/Stop/volume. Confirm a sequence with linked audio plays its audio along with the lights, and with an idle lights playlist configured confirm audio-only playback from the Audio tab keeps the idle lights running. Exit DJ Mode from the laptop and verify the queue choice; repeat from the touchscreen by tapping **Kiosk Disabled**, entering the PIN, and choosing Resume or Clear. See [SONGKIOSK_GUIDE.md](SONGKIOSK_GUIDE.md#dj-mode-from-a-laptop) for the full DJ workflow.

The playlist button selection and order are stored in `playlist_config.json`; the idle lights playlist is stored in `lights_config.json`; DJ playlists, shows, and state are stored in `dj_data.json`. Do not overwrite these files when updating the kiosk. The queue, DJ runtime, and PIN lockout/session state are in memory. A service restart clears queued songs and active admin/DJ tokens, and restores DJ Mode if it was active. The kiosk API is not accessible from phones or other LAN computers; only the separate DJ listener is, and it requires the admin PIN. FPP authentication and the DJ interface currently use unencrypted HTTP, so only use them on a trusted/isolated local network.

## Updating an existing installation

The simplest update is to run the installer again. It downloads and verifies the current runtime files and `setup.sh`, then preserves the saved kiosk JSON files:

```sh
sudo kioskconfig
# choose Setup / Reconfigure -> Repair installation, or Install / Update
```

You can also download a fresh `setup.sh` and run `sudo ./setup.sh install`; add `--ref v1.6-stable` to pin a release instead of following `main`.

If you update by hand instead:

1. Keep the existing protected `/etc/songkiosk.env`; do not overwrite it with a project copy.
2. Run the tests on the development machine.
3. Transfer and overwrite `server.py`, `index.html`, `dj.html`, `startup.html`, `kiosk-start.sh`, and the logo. Preserve the existing `playlist_config.json`, `lights_config.json`, `settings.json`, `admin_pin.json`, and `dj_data.json`; they contain the selected home-screen playlists, idle lights selection, admin settings, hashed PIN, and DJ playlists/shows/state.
4. Reapply executable permission to `kiosk-start.sh` if necessary.
5. Restart `songkiosk.service`, check its status and logs, then complete the smoke test above.
6. Install the service unit and run `daemon-reload` only if `songkiosk.service` itself changed.

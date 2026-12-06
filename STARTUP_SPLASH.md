# Startup splash for Raspberry Pi OS Trixie

For a complete deployment walkthrough, including credentials, server verification, and smoke tests, see [DEPLOYMENT_GUIDE.md](DEPLOYMENT_GUIDE.md).

This adds two layers to startup:

- Set the desktop background to the Falcon Christmas logo. This covers the desktop during the delay before the graphical session starts Chromium.
- Launch Chromium directly into a local full-screen splash page. The splash remains visible while the kiosk server starts, then automatically opens the existing PIN page.

The splash is local and does not need network access; it checks the server through the Pi's loopback interface and remains visible for at least five seconds, even if the server responds immediately. Once the server is ready and the minimum display time has elapsed, the splash slides away before opening the PIN page; reduced-motion preferences skip that exit animation. The startup and admin PIN gates remain, but the PIN must now be configured in `/etc/songkiosk.env`. Failed playlist starts remain in the queue and are retried instead of being silently discarded.

The Chromium launcher uses `--password-store=basic` to avoid an interactive desktop keyring-unlock prompt during unattended startup. Do not save passwords in Chromium on this kiosk; the basic store does not encrypt saved browser passwords.

The kiosk HTTP server listens on `127.0.0.1` only. This is intended for the Chromium kiosk on the Pi; other computers and phones on the LAN cannot open the kiosk page or call its API.

## Configure service credentials and PIN

Before starting the service, create `/etc/songkiosk.env` on the Pi:

```sh
sudo nano /etc/songkiosk.env
```

Add the FPP login and a private six-digit admin PIN. Do not use `100713`, `123456`, or `000000`, and do not commit this file to the project:

```ini
FPP_URL=http://192.168.50.141
FPP_USERNAME=your_fpp_username
FPP_PASSWORD=your_fpp_password
ADMIN_PIN=choose_a_private_six_digit_pin
```

Replace every example value. Save the file, then restrict access because it contains the FPP password and admin PIN:

```sh
sudo chown root:root /etc/songkiosk.env
sudo chmod 600 /etc/songkiosk.env
```

The service already loads this file through `EnvironmentFile=/etc/songkiosk.env`. The PIN protects the startup gate and admin menu; it is not a substitute for keeping the Pi and FPP controller on a trusted network.

## Deploy the files

For detailed Windows-to-Pi transfer steps, see [WINSCP_GUIDE.md](WINSCP_GUIDE.md).

Copy these files into `/home/kiosk/songkiosk/` on the Pi, alongside `server.py` and `index.html`:

- `startup.html`
- `kiosk-start.sh`
- `Site Logo Transparent 4.png`
- the updated `server.py`

Then, on the Pi, make the launcher executable:

```sh
sudo chmod +x /home/kiosk/songkiosk/kiosk-start.sh
```

For a quick local test run from the project directory, use `python -m unittest discover -s tests`. The tests use mocked FPP calls and do not reboot or shut down the machine.

The desktop session must be logged in as the account that owns the graphical session. The commands below assume that account is `kiosk`; if it is another account, use that account's home directory and make sure it can read the kiosk files.

## Use the logo as the desktop background

In the Trixie desktop's background/appearance settings, choose:

`/home/kiosk/songkiosk/Site Logo Transparent 4.png`

This is what hides the normal desktop background before Chromium has opened. If desired, disable desktop icons and set the panel to auto-hide in the desktop's appearance/panel settings.

## Add the Chromium launcher to labwc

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

Keep unrelated autostart lines unchanged. Do not leave the old Chromium command enabled or add a second Chromium launcher, or two browser windows may open. If `~/.config/labwc/autostart` does not exist, create the directory with `mkdir -p ~/.config/labwc` and then open the file in nano. If it exists but has no Chromium line, inspect other autostart files before adding the launcher. Do not remove the `songkiosk.service`; it runs the web server and is separate from the desktop browser.

Log out and back in, or reboot, to test. Chromium should show the Falcon logo while waiting for the local server and then switch to the Startup PIN screen. If the PIN screen does not appear, check that `songkiosk.service` is running and that `startup.html`, `server.py`, and the logo are all in `/home/kiosk/songkiosk/`.

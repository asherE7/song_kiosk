# Copy the Song Kiosk files to the Raspberry Pi with WinSCP

This guide uses **SFTP**, a secure file-transfer protocol carried over SSH. It copies the startup-splash updates from the Windows project folder to the Raspberry Pi over your local network.

For normal installs and updates, use the single-file `setup.sh` installer described in [DEPLOYMENT_GUIDE.md](DEPLOYMENT_GUIDE.md) instead; it downloads the runtime files on the Pi. The manual transfer steps below remain useful for troubleshooting or offline deployment.

For the complete deployment procedure for the current local-only implementation, including environment setup, service installation, verification, and smoke tests, see [DEPLOYMENT_GUIDE.md](DEPLOYMENT_GUIDE.md).

## Files to transfer

Copy only these four files from the project folder:

- `server.py` — updated kiosk server, including the splash readiness image route
- `startup.html` — local full-screen Falcon Christmas splash page
- `kiosk-start.sh` — Chromium kiosk launcher
- `Site Logo Transparent 4.png` — logo used by the splash and desktop background

Do **not** copy `.venv`, `__pycache__`, or the whole project folder. The Pi runs its own Python environment.

## 1. Enable SSH on the Pi

SFTP needs SSH enabled on the Pi. If it is not already enabled, open Raspberry Pi Configuration or run `sudo raspi-config` on the Pi, enable SSH in the interface options, and apply the change.

Keep SSH available only on your trusted local network. Do not expose port 22 to the public internet for this file transfer.

## 2. Find the Pi's network address

On the Pi, open a terminal and run:

```sh
hostname -I
```

Use the Pi's local address (for example, `192.168.1.42`) in WinSCP. You can also try `raspberrypi.local` if the hostname has not been changed and your network supports local hostname discovery. If neither works, find the Pi's address in your router's connected-device list.

## 3. Connect with WinSCP

1. Install WinSCP from its official website: [winscp.net](https://winscp.net/).
2. Open WinSCP and choose **New Site**.
3. Set **File protocol** to **SFTP** and **Port number** to **22**.
4. Enter the Pi's address as **Host name**.
5. Enter the Pi account's **User name** and its password, or select the private key if your SSH login uses a key.
6. Select **Login**.
7. On a first connection, WinSCP may ask you to trust the Pi's SSH host key. Accept it only if you intended to connect to your Pi. If WinSCP later reports that the saved host key has changed unexpectedly, stop and verify the Pi rather than accepting the new key automatically.

The account used for SFTP must be able to write to `/home/kiosk/songkiosk/` for the direct-upload method below. If you do not have a `kiosk` login, or WinSCP reports **Permission denied**, use the staging-folder method in the next section.

## 4. Upload directly to the kiosk folder

After login, WinSCP shows the Windows files in one pane and the Pi files in the other.

1. In WinSCP's **local** pane, browse to the project folder containing `server.py` and the logo. In this workspace, it is the `New folder` directory under your OneDrive Documents folder.
2. In the **remote** pane, open `/home/kiosk/songkiosk/`.
3. Select the four files listed above in the local pane and drag them to the remote pane, or select **Upload**.
4. If asked whether to overwrite `server.py`, choose **Overwrite**. Leave other existing kiosk files in place.
5. Wait for the transfer queue to finish and check that all four files appear in the remote pane.

WinSCP's automatic transfer mode is fine; it transfers the PNG as binary and preserves the text files correctly.

## If direct upload is denied: use a staging folder

Use your normal Raspberry Pi desktop/SSH login and upload the four files to a folder inside that account's home directory, such as `songkiosk-upload`. Create the folder in the remote pane if needed. Then open a terminal on the Pi and copy the files into the service's kiosk directory with administrator permission:

```sh
sudo cp ~/songkiosk-upload/server.py \
  ~/songkiosk-upload/startup.html \
  ~/songkiosk-upload/kiosk-start.sh \
  ~/songkiosk-upload/'Site Logo Transparent 4.png' \
  /home/kiosk/songkiosk/

sudo chown kiosk:kiosk \
  /home/kiosk/songkiosk/server.py \
  /home/kiosk/songkiosk/startup.html \
  /home/kiosk/songkiosk/kiosk-start.sh \
  '/home/kiosk/songkiosk/Site Logo Transparent 4.png'
```

The staging folder and kiosk folder must match those shown above. If you chose a different staging folder, adjust the source paths in the `cp` command.

## 5. Finish on the Pi

The launcher needs its executable bit set. Run these commands in the Pi terminal after either upload method:

```sh
sudo chmod +x /home/kiosk/songkiosk/kiosk-start.sh
sudo systemctl restart songkiosk.service
sudo systemctl --no-pager --full status songkiosk.service
```

The service status should show **active (running)**. Confirm the splash image route returns HTTP status `200`:

```sh
curl -sS -o /dev/null -w '%{http_code}\n' \
  http://127.0.0.1:8080/startup-logo.png
```

If the service does not start, inspect its recent log messages:

```sh
sudo journalctl -u songkiosk.service -n 50 --no-pager
```

## 6. Complete the splash setup

File transfer alone does not change the desktop wallpaper or Chromium autostart. Follow [STARTUP_SPLASH.md](STARTUP_SPLASH.md) to set the Falcon logo as the desktop background, add the launcher to the Trixie labwc autostart file, and test the splash-to-PIN transition after reboot.

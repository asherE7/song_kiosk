# Kiosk-Pi power-button setup

This setup applies only to the Kiosk Pi buttons. FPP Pi controls and Tuya smart-outlet setup are separate; see the [Song Kiosk setup guide](SONGKIOSK_GUIDE.md#fpp-pi-and-tuya-smart-outlet).

The kiosk web server must remain unprivileged (`User=kiosk` in the manual unit, or the desktop account used by `setup.sh`). Reboot and shutdown use `sudo -n /usr/bin/systemctl ...`, so the Pi needs a sudoers rule that permits only those two exact commands. The `setup.sh` installer creates the same rules for the account it installs under.

Before starting the updated service, make sure `/etc/songkiosk.env` contains the FPP username/password and a private six-digit `ADMIN_PIN`; see [STARTUP_SPLASH.md](STARTUP_SPLASH.md#configure-service-credentials-and-pin). The server now binds only to `127.0.0.1`, so the kiosk page is available on the Pi itself, not other LAN devices.

1. On the Pi, confirm the systemctl path:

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

   The `kiosk` account should be allowed to run only the listed systemctl operations without a password. These list permissions; they do not execute the power operations. Do not test by running `sudo -n /usr/bin/systemctl reboot` or `sudo -n /usr/bin/systemctl poweroff` unless you intend to trigger them.

4. Deploy the updated `server.py` and `index.html` to `/home/kiosk/songkiosk`, then restart and inspect the service:

   ```bash
   sudo systemctl restart songkiosk.service
   sudo systemctl status songkiosk.service
   ```

Reboot and shutdown are guarded by the shared admin PIN session and require a second tap in the UI. Sleep displays an animated Falcon Christmas screensaver in the browser; it does not power down the display hardware, and audio plus the server continue running. Tap the screen and enter the admin PIN to wake.

Each Chromium page load also shows a startup PIN gate using the same six-digit PIN. Passing it reveals the song screen but does not unlock the admin menu; opening that menu still requires a separate PIN entry.

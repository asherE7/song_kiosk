# Beginner Setup Guide: FPP and Tuya Smart Outlet

Follow these steps in order. This guide assumes you are new to the kiosk setup. It explains how to connect the smart outlet to Tuya's cloud service, give the kiosk the required credentials, and check that everything works.

## What this setup does

- The kiosk talks to FPP at `http://192.168.50.141`.
- The kiosk talks to Tuya's cloud service to check and control the smart outlet.
- The kiosk sends outlet on/off commands through Tuya's documented v2 **Send Property** API.
- The outlet powers both FPP and the bridge router. Turning it off interrupts power to both.
- Tuya device checks and outlet commands use Tuya's v2 Cloud/Thing API, matching the `/v2.0/cloud/thing/{device_id}` endpoint that succeeded in your API Explorer test.

The kiosk's normal automated tests do not operate real devices. Live power tests are optional and can interrupt your show/network. Do not do them until you are ready for that interruption.

## Important: this Tuya setup needs a phone or tablet

The standard Tuya cloud setup used by this kiosk requires linking the Tuya Smart/Smart Life app account to the cloud project. Tuya's normal linking process displays a QR code in the developer portal and requires the Tuya/Smart Life app to scan it and approve the link.

You said you do not have your own phone or tablet. Borrowing one temporarily is enough to complete Steps 2 and 5. If you cannot borrow one at all, you cannot complete the standard setup: creating the developer project and copying its Access ID/Secret is not enough. Until the app account is linked, the project will not have the outlet available to the kiosk, and you will not have a usable device ID.

Do not enter made-up IDs, install an unofficial QR-scanning tool, or try the kiosk's live power buttons as a workaround. There is no phone-free linking method verified by this guide.

Your practical choices are:

1. **Borrow a phone or tablet once.** Use the steps below to sign in to your own Tuya app account, pair/link the outlet, and approve the cloud-project QR code. Do not use the lender's Tuya account. You can sign out and return the device afterward; the app account remains linked to the cloud project.
2. **If no phone or tablet can be used, change the integration.** Use a smart outlet with an official desktop/browser setup or documented local/API control that does not require Tuya app-account linking, or arrange for Tuya to confirm a supported browser-only linking method for your account. The kiosk's current Tuya integration will need to be adapted to that alternative before it can control the outlet.

Until one of these is resolved, you can still check the FPP address and run the automated tests, but Tuya outlet setup and live outlet controls cannot be completed.

## Before you start

You need:

- Temporary access to a phone/tablet that can run the app named in the outlet's manual, usually **Tuya Smart** or **Smart Life**. Borrowing one for the setup is enough; the kiosk does not need a phone afterward.
- A Tuya developer account. This can be a separate login from your phone app account.
- Access to the kiosk Raspberry Pi, either with its screen/keyboard or your normal SSH login.
- The FPP login username and password.
- Your existing six-digit kiosk admin PIN.
- A way to copy files to the kiosk Pi, such as WinSCP.

**Important:** Because FPP and the bridge router are plugged into this outlet, switching the outlet off will turn both off. The kiosk must keep internet access through a different network path if you expect it to send the cloud command that turns the outlet back on. If the bridge router is the only network path, plan to restore power at the outlet itself.

## Step 1: Check that the FPP address is correct

1. On a computer or phone connected to your home network, open `http://192.168.50.141`.
2. Sign in to FPP. Make sure this is the FPP Pi you want the kiosk to control.
3. If the page does not load, stop here and find FPP's current network address before continuing. The address configured in the kiosk is `FPP_URL` in `/etc/songkiosk.env`. It is currently `http://192.168.50.141` with no slash at the end.

The kiosk Pi also needs to be able to reach this address on your local network.

## Step 2: Add the outlet to its phone app (requires a phone or tablet)

Skip this step if the outlet is already in the app and you can see it there.

1. On the borrowed phone/tablet, install/open the app named in the outlet manual. Common apps are **Tuya Smart** and **Smart Life**.
2. Sign in to **your own** Tuya/Smart Life account, the account that should own the plug. Type the password yourself; do not send it to the person lending the phone. Do not use the lender's account.
3. Select the home where you want the outlet to appear.
4. Put the outlet into pairing mode using the instructions for the XH-TW1P. In the app, choose **Add Device** and follow its prompts to connect the outlet to your home Wi-Fi.
5. If asked which Wi-Fi band to use, follow the outlet manual; many Tuya Wi-Fi plugs require 2.4 GHz.
6. Give the outlet an easy-to-recognize name, such as `FPP and Bridge Router`.

Before trying the app's on/off button, check that it is safe to interrupt FPP and the bridge router. If you are not ready for that, do not switch the outlet off yet.

## Step 3: Create a Tuya cloud project

The phone app and the cloud project are two separate things. The phone app pairs the plug. The cloud project gives the kiosk permission to control it.

1. On a computer, open the [Tuya IoT Platform](https://iot.tuya.com/).
2. Sign in or create a developer account.
3. Open **Cloud** or **Cloud Development**, then choose **Development** or **Create Cloud Project**.
4. Fill out the project form:
   - **Project name:** anything you will recognize, for example `Song Kiosk FPP Power`.
   - **Development method:** choose `Smart Home`.
   - **Industry:** choose `Smart Home` if the form asks.
   - **Data center:** choose the same region as the Tuya/Smart Life app account that owns the outlet.
5. Create the project.

The region is important: if you choose a different data center from the app account, the project may not find the outlet. Do not choose a region just because the kiosk is physically located there; match the app account's region.

## Step 4: Allow the project to use the Tuya APIs

An API is how the kiosk asks Tuya for the outlet's status and tells it to switch on or off.

1. Open the cloud project you just created.
2. Find **Service API**, **API Services**, or a similarly named section.
3. Add/authorize these two services:
   - **Authorization Token Management** (some portal versions label this **Authorization**)
   - **IoT Core**
4. If Tuya displays subscription, trial, or pricing terms, review them before accepting. The kiosk needs permission to read device status and send device commands.

Tuya may rename or rearrange these menus. If the portal does not offer these API services, do not guess at another paid product; check Tuya's current portal help.

## Step 5: Connect your phone app account to the cloud project (requires a phone or tablet)

This step lets the cloud project see devices already paired in the phone app.

1. In the project, open **Devices**.
2. Choose **Link Tuya App Account** or **Link App Account**.
3. Choose **Add App Account**. A QR code should appear on the computer screen.
4. On the borrowed phone/tablet, open the same Tuya Smart/Smart Life app and account that contains the outlet. Use the app's built-in QR scanner (often under **Me/Profile** or the **+** button) to scan the code. Confirm the login/link request in the app.
5. Go back to the computer. Confirm the app account is listed as linked, then open its device list.
6. Find the outlet by the name you gave it in Step 2.

If you do not see the outlet, check that you linked the correct app account, confirmed the request on the phone, and chose the matching data center when you created the project.

After the portal shows the account and outlet, the one-time phone setup is finished. Do not remove the outlet from your Tuya account or unlink the app account from the cloud project. Sign out of the borrowed phone and do not save your password on it. The kiosk talks to Tuya's cloud directly; it does not need the phone to stay available.

## Step 6: Copy the three values the kiosk needs

You need two project credentials and one device identifier:

1. In the cloud project's **Overview** page, copy **Access ID** and **Access Secret**. Some portal versions call these **Client ID** and **Client Secret**.
2. In **Devices**, open the outlet's details and copy its **Device ID**.

The kiosk needs the outlet's **Device ID**, not a product ID and not the app account's UID. Keep the **Access Secret** private. Do not put it in `server.py`, screenshots, chat messages, or source control. If Tuya will not show the secret again, use the portal's reset/rotation option and then use the new secret in the kiosk configuration.

## Step 7: Choose the correct Tuya server address

Set `TUYA_API_URL` according to the cloud project's data center:

| Project data center | Value for `TUYA_API_URL` |
| --- | --- |
| Western America / US | `https://openapi.tuyaus.com` |
| Central Europe / Europe | `https://openapi.tuyaeu.com` |
| China | `https://openapi.tuyacn.com` |
| India | `https://openapi.tuyain.com` |

Use the region shown in your Tuya project if the portal uses a different name. The API URL must be an HTTPS Tuya regional address.

## Step 8: Put the Tuya values on the kiosk Pi

Do this on the **kiosk Pi**, not on the FPP Pi.

1. Open a terminal on the kiosk Pi, or connect using the SSH login you normally use for that Pi.
2. Open the protected environment file:

   ```sh
   sudo nano /etc/songkiosk.env
   ```

3. Keep any existing lines in the file. Add the Tuya lines below, replacing each example with the values you copied. Keep your existing FPP username, FPP password, and admin PIN:

   ```ini
   TUYA_API_URL=https://openapi.tuyaus.com
   TUYA_ACCESS_ID=paste_your_access_id_here
   TUYA_ACCESS_SECRET=paste_your_access_secret_here
   TUYA_DEVICE_ID=paste_your_device_id_here
   ```

   Change the URL if your Tuya project is not in the US region. Do not add `TUYA_SWITCH_CODE` yet; it is usually not needed.

4. Save the file in Nano by pressing **Ctrl+O**, then **Enter**. Exit by pressing **Ctrl+X**.
5. Restrict access to the file:

   ```sh
   sudo chown root:root /etc/songkiosk.env
   sudo chmod 600 /etc/songkiosk.env
   ```

The file contains passwords and API secrets. Do not post or send its contents to anyone. If a value contains special characters, follow systemd's `EnvironmentFile` quoting rules.

## Step 9: Copy the updated kiosk files to the kiosk Pi

The project files on your Windows computer do not change the running kiosk until you copy them to the Pi.

1. Open WinSCP and connect to the **kiosk Pi** using its network address and your usual SSH username/password. Do not use the FPP address `192.168.50.141` here; that address is for FPP.
2. In WinSCP's Windows/local side, open the Song Kiosk project folder:

   ```text
   C:\Users\aaron\OneDrive\Documents\Song Kiosk
   ```

3. In WinSCP's Pi/remote side, open:

   ```text
   /home/kiosk/songkiosk/
   ```

4. Copy `server.py` and `index.html` from the Windows folder to that Pi folder. If asked, choose **Overwrite**.
5. If WinSCP says permission denied, upload the two files to a folder in your Pi user's home directory, such as `songkiosk-upload`, then run this in the Pi terminal:

   ```sh
   sudo cp ~/songkiosk-upload/server.py ~/songkiosk-upload/index.html /home/kiosk/songkiosk/
   sudo chown kiosk:kiosk /home/kiosk/songkiosk/server.py /home/kiosk/songkiosk/index.html
   ```

## Step 10: Restart the kiosk service

In the kiosk Pi terminal, run:

```sh
sudo systemctl restart songkiosk.service
sudo systemctl --no-pager --full status songkiosk.service
```

The status should say **active (running)**. If it does not, check the service log:

```sh
sudo journalctl -u songkiosk.service -n 80 --no-pager
```

## Step 11: Check the connection without switching anything off

1. Open the kiosk screen and unlock the admin menu with your PIN.
2. Open **Menu → Power**.
3. Tap **Check Smart Outlet**.
4. A successful result says the smart outlet is reachable and shows whether it is on or off, plus the switch code.

This check reads status; it does not switch the outlet off. Do not continue to a shutdown or outlet-cycle test if the check fails.

## Step 12: Run the automated tests (optional)

On your Windows computer, open PowerShell in the Song Kiosk project folder and run:

```powershell
python -m unittest discover -s tests -v
```

These tests use fake FPP and Tuya responses. They do not need your API secret and they do not control real hardware.

## Step 13: Test power actions only when you are ready

The following actions affect real equipment:

- **Software Reboot** restarts FPP. The outlet and bridge router stay on, but FPP is briefly unavailable.
- **Shut Down FPP** shuts FPP down, waits the configured delay (30 seconds by default), then turns the outlet off. The bridge router also loses power. The outlet stays off until it is turned on again.
- **Graceful Shutdown + Outlet Cycle** shuts FPP down, waits the configured delay, turns the outlet off for five seconds, then turns it back on. The bridge router loses power during the cycle.
- **Turn FPP Outlet On** sends the Tuya command to restore outlet power.

Kiosk Pi shutdown/reboot/sleep, FPP shutdown/reboot, outlet power-on, and outlet-cycle actions use a slide-to-confirm control. Drag the slider handle all the way to the end; releasing early resets it and cancels the action.

Only test these during a time when FPP and the bridge router can be offline. If the kiosk loses its internet/network connection when the bridge router is off, the remote power-on command may not reach Tuya; be ready to restore the outlet using its physical button or a working Tuya app/network path.

The FPP shutdown delay is changed in the kiosk's Settings screen. It can be set from 5 to 300 seconds; the default is 30 seconds. The outlet is powered off only after FPP accepts its graceful shutdown request and this delay finishes.

## If something does not work

| What you see | What to check |
| --- | --- |
| `Configure TUYA_...` | Reopen `/etc/songkiosk.env`; check spelling and that values are on the kiosk Pi. Restart `songkiosk.service` after editing. |
| Tuya API rejects the request, code `1106` | In the same project used for the keys, confirm **IoT Core** and **Authorization Token Management** both show as authorized. Then confirm the app account is linked, the outlet is listed under that project, all three values (Access ID, Access Secret, Device ID) came from that project, and `TUYA_API_URL` matches its data center. The latest `server.py` names which request failed: token, device details, device properties/status, or outlet command. First deploy the updated `server.py`, restart the service, then use **Check Smart Outlet** to test details and status without switching anything off. |
| Outlet command fails with code `1110` (`illegal param`) | Install the latest `server.py` and restart the service. It sends switch changes using Tuya's v2 **Send Property** endpoint and its required JSON-string `properties` value. Since **Check Smart Outlet** succeeded, do not change the device ID or switch code just for this error. |
| The kiosk says Tuya did not return the outlet's online status | Make sure the updated `server.py` is installed on the kiosk Pi and restart `songkiosk.service`. The v2 device-details response uses `is_online`; older responses may use `online`. |
| Tuya API rejects another request | Check Access ID, Access Secret, API authorization, and that `TUYA_API_URL` matches the project's data center. |
| The outlet is missing from the cloud project | Check that the correct app account was linked, the QR link was confirmed, and project/app regions match. |
| Tuya says the outlet is offline | Check the outlet in the phone app and confirm the kiosk has internet access to Tuya. |
| It says it cannot identify one switch | Open the outlet's status in Tuya's device details/API Explorer. Copy the switch's exact `code` value into `TUYA_SWITCH_CODE` in `/etc/songkiosk.env`, then restart the kiosk service. Do not guess this value. |
| FPP commands fail | Check that `http://192.168.50.141` opens from the kiosk Pi and that `FPP_USERNAME` and `FPP_PASSWORD` are current. |

For general kiosk deployment instructions, see `DEPLOYMENT_GUIDE.md`. For Tuya's current portal instructions, see [Tuya Developer documentation](https://developer.tuya.com/en/docs/iot).

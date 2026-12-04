# OMV Home Lab HDMI Kiosk Dashboard

*Setup guide: Home Assistant + Glances + Mosquitto on OpenMediaVault, with a hands-free Chromium kiosk on the attached HDMI monitor.*

## 0. Before you start

Placeholders used throughout (replace them everywhere):

| Placeholder | Meaning |
|---|---|
| `OMV_IP` | LAN IP of the OMV server (give it a DHCP reservation) |
| `FPP_IP` | LAN IP of the Falcon Player Pi |
| `PRINTER_IP` | LAN IP of the Bambu A1 |
| `APPDATA` | Folder on your data drive, e.g. `/srv/dev-disk-by-uuid-XXXXXXXX/appdata` (run `ls /srv` over SSH to find yours) |

On the Chromebook, SSH in with the Secure Shell app or the Linux (Crostini) terminal: `ssh youruser@OMV_IP`.

Create the folders once:

```bash
sudo mkdir -p APPDATA/homeassistant APPDATA/glances APPDATA/mosquitto/config APPDATA/mosquitto/data
```

**Important design note:** because Home Assistant runs with `network_mode: host`, Chromium on the OMV box reaches it at `localhost:8123`, and HA sees that traffic as coming from `127.0.0.1`. That is what makes the zero-login kiosk work in section 6.

## 1. Deploy backend services (Docker)

1. OMV web UI → **System → Plugins** → install `openmediavault-omvextrasorg`.
2. **System → omv-extras → Docker** tab → install Docker.
3. **System → Plugins** → install `openmediavault-compose`.
4. **Services → Compose → Files → Add**, name it `homelab`, and paste the file below.

I've added Mosquitto (an MQTT broker) because the Pico will use MQTT.

```yaml
services:
  homeassistant:
    image: ghcr.io/home-assistant/home-assistant:stable
    container_name: homeassistant
    network_mode: host
    restart: unless-stopped
    environment:
      - TZ=America/New_York
    volumes:
      - APPDATA/homeassistant:/config
      - /etc/localtime:/etc/localtime:ro

  glances:
    image: nicolargo/glances:latest-full
    container_name: glances
    network_mode: host
    pid: host
    restart: unless-stopped
    environment:
      - TZ=America/New_York
      # web/API server, bound to localhost only (HA is on the same host)
      - GLANCES_OPT=-w -B 127.0.0.1
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
      - /etc/os-release:/etc/os-release:ro
      # Mount each data drive you want to see, read-only:
      - /srv:/srv:ro

  mosquitto:
    image: eclipse-mosquitto:2
    container_name: mosquitto
    network_mode: host
    restart: unless-stopped
    volumes:
      - APPDATA/mosquitto/config:/mosquitto/config
      - APPDATA/mosquitto/data:/mosquitto/data
```

Replace `APPDATA` with your real path **before** saving. Don't start the stack yet; Mosquitto needs its config first.

### Mosquitto config and users

```bash
sudo tee /srv/dev-disk-by-uuid-5df64eeb-59b9-4869-8500-14b847f2061b/APPDATA/mosquitto/config/mosquitto.conf >/dev/null <<'EOF'
persistence true
persistence_location /mosquitto/data/
listener 1883
allow_anonymous false
password_file /mosquitto/config/passwd
EOF

# create two users (you'll be prompted for passwords): one for HA, one for the Pico
sudo docker run --rm -it -v /srv/dev-disk-by-uuid-5df64eeb-59b9-4869-8500-14b847f2061b/APPDATA/mosquitto/config/:/mosquitto/config eclipse-mosquitto:2 mosquitto_passwd -c /mosquitto/config/passwd ha
sudo docker run --rm -it -v /srv/dev-disk-by-uuid-5df64eeb-59b9-4869-8500-14b847f2061b/APPDATA/mosquitto/config/:/mosquitto/config eclipse-mosquitto:2 mosquitto_passwd /mosquitto/config/passwd pico

sudo chown -R 1883:1883 /srv/dev-disk-by-uuid-5df64eeb-59b9-4869-8500-14b847f2061b/APPDATA/mosquitto/
```

Now in OMV: **Services → Compose → Files →** select `homelab` → **Up**. Verify:

```bash
sudo docker ps
curl -s http://127.0.0.1:61208/api/4/cpu | head -c 200   # Glances API responds
```

Home Assistant's first boot takes a few minutes.

## 2. Initial onboarding from the Chromebook

1. Open `http://OMV_IP:8123`.
2. ChromeOS Chrome may show a "connection not private / HTTPS-First" interstitial because this is plain HTTP on a LAN IP. Click **Continue to site** (or **Advanced → Continue**). If it keeps blocking, go to `chrome://settings/security` and turn off **Always use secure connections** (or add an exception for the IP).
3. Create the owner account, then set the location. **Set it to Rehoboth, MA** (about 41.84, -71.25), the time zone to `America/New_York`, and the unit system to US customary.
4. Decline the analytics prompts if you like.
5. **Create a second user for the kiosk:** Settings → People → Users → Add user. Name it `kiosk`, tick **Local access only**, and leave **Administrator off**. Turn on Advanced mode in your profile (bottom-left, your name) so user IDs are visible. Open the `kiosk` user and **copy its ID**; you need it in section 6.

All YAML below goes into `/srv/dev-disk-by-uuid-5df64eeb-59b9-4869-8500-14b847f2061b/APPDATA/homeassistant/configuration.yaml` (edit with `sudo nano`). After any YAML change, check it with **Developer tools → YAML → Check configuration** before restarting.

## 3. Connect devices and sensors

### 3.1 OMV telemetry (Glances)

Settings → Devices & services → **Add integration → Glances**:

- Host: `127.0.0.1`
- Port: `61208`
- SSL / verify: off
- API version: 4

You'll get sensors for CPU, RAM, disk use per mount, temperatures, uptime, and Docker containers (active count and per-container stats). Disk **SMART health** isn't exposed this way; keep OMV's own SMART monitoring plus email notifications on (OMV → Storage → S.M.A.R.T.) for failure alerts.

### 3.2 Weather for Rehoboth

Add integration → **National Weather Service (NWS)**. The "API key" is just your email address. It uses the HA home location (Rehoboth), and you get a `weather.*` entity for current conditions and the forecast. If NWS is flaky, the built-in **Meteorologisk institutt (Met.no)** integration is a good fallback.

### 3.3 HACS + Bambu Lab A1

Install HACS from the OMV shell:

```bash
sudo docker exec -it homeassistant bash -c 'wget -O - https://get.hacs.xyz | bash -'
sudo docker restart homeassistant
```

Then Settings → Devices & services → **Add integration → HACS**, and complete the GitHub device-code login. In HACS, search for and install:

1. **Bambu Lab** (`greghesp/ha-bambulab`)
2. **Kiosk Mode** (`NemesisRed02/kiosk-mode`), used in section 4 to hide the header and sidebar

Restart HA, then Add integration → **Bambu Lab**. You need:

- Printer IP and **serial number**
- The **access code** (printer screen → Settings → WLAN/Network)
- For local-only operation, enable **LAN Mode** on the printer. The camera on the A1 may also require "LAN Mode Liveview" to be enabled there. Check the integration's README for the current requirement on your firmware.

After setup you get entities for print progress, stage, nozzle/bed temperature, remaining time, AMS trays, and a camera. Note their exact entity IDs in Developer tools → States (search `bambu` or your printer name).

### 3.4 Falcon Player (FPP) Pixel Tree

FPP has a simple REST API, so this needs no custom integration. Add to `configuration.yaml`:

```yaml
rest:
  - resource: http://FPP_IP/api/fppd/status
    scan_interval: 5
    timeout: 5
    sensor:
      - name: FPP State
        unique_id: fpp_state
        value_template: "{{ value_json.status_name | default('unknown') }}"
      - name: FPP Playlist
        unique_id: fpp_playlist
        value_template: >-
          {{ (value_json.current_playlist.playlist | default('')) or 'None' }}
      - name: FPP Sequence
        unique_id: fpp_sequence
        value_template: >-
          {{ (value_json.current_sequence | default('')) or 'None' }}
      - name: FPP Time Remaining
        unique_id: fpp_time_remaining
        value_template: "{{ value_json.time_remaining | default('--') }}"

# Optional controls (confirm paths at http://FPP_IP/apihelp.php)
rest_command:
  fpp_start_playlist:
    url: http://FPP_IP/api/playlist/YOUR_PLAYLIST_NAME/start
    method: get
  fpp_stop:
    url: http://FPP_IP/api/playlists/stop
    method: get
```

Open `http://FPP_IP/api/fppd/status` in a browser once to confirm the field names match your FPP version, and adjust the templates if they differ. A community "Falcon Player" integration also exists in HACS if you prefer one; the REST route is the most dependable.

### 3.5 Pico 2 W + DHT22 (MicroPython + MQTT)

I recommend MicroPython + MQTT here. ESPHome's support for RP2040/RP2350 boards is limited, so check its supported-boards list for the Pico 2 W before choosing that route. MicroPython works well and HA auto-discovers the sensors.

**Wiring (Pico 2 W):**

| DHT22 pin | Pico 2 W pin |
|---|---|
| VCC (+) | 3V3(OUT), pin 36 |
| DATA | GP15, pin 20 |
| GND (-) | GND, pin 38 |

If you have the bare 4-pin sensor (not the 3-pin module), add a 10 kΩ resistor between DATA and VCC.

**Flash MicroPython:** download the **Pico 2 W** `.uf2` from micropython.org/download, hold **BOOTSEL** while plugging the Pico into the Chromebook, and drag the file onto the drive that appears in the Files app. It reboots by itself.

**Load the code.** Easiest is to plug the Pico into the OMV box and use `mpremote` over SSH:

```bash
sudo apt install -y pipx && pipx install mpremote && pipx ensurepath
sudo usermod -aG dialout $USER   # log out/in afterwards
mpremote mip install umqtt.simple
```

Create `main.py` (edit the first block of settings):

```python
import network, time, machine, dht
import ujson as json
from umqtt.simple import MQTTClient

WIFI_SSID = 'YOUR_SSID'
WIFI_PASS = 'YOUR_WIFI_PASSWORD'
MQTT_HOST = 'OMV_IP'
MQTT_USER = 'pico'
MQTT_PASS = 'YOUR_PICO_MQTT_PASSWORD'
DEV = 'drybox_pico'
PIN = 15
INTERVAL = 30  # seconds

BASE = 'drybox/' + DEV
AVAIL = BASE + '/status'
STATE = BASE + '/state'

sensor = dht.DHT22(machine.Pin(PIN))
wlan = network.WLAN(network.STA_IF)

def wifi():
    wlan.active(True)
    if not wlan.isconnected():
        wlan.connect(WIFI_SSID, WIFI_PASS)
        for _ in range(30):
            if wlan.isconnected():
                return
            time.sleep(1)
        machine.reset()

def mqtt_connect():
    c = MQTTClient(DEV, MQTT_HOST, user=MQTT_USER, password=MQTT_PASS, keepalive=60)
    c.set_last_will(AVAIL, b'offline', retain=True)
    c.connect()
    c.publish(AVAIL, b'online', retain=True)
    device = {'identifiers': [DEV], 'name': 'Filament Dry Box',
              'manufacturer': 'Raspberry Pi', 'model': 'Pico 2 W + DHT22'}
    for key, name, cls, unit in (
        ('temperature', 'Temperature', 'temperature', '°C'),
        ('humidity', 'Humidity', 'humidity', '%')):
        cfg = {'name': name, 'unique_id': DEV + '_' + key,
               'device_class': cls, 'unit_of_measurement': unit,
               'state_topic': STATE, 'availability_topic': AVAIL,
               'value_template': '{{ value_json.%s }}' % key,
               'device': device}
        c.publish('homeassistant/sensor/%s_%s/config' % (DEV, key),
                  json.dumps(cfg), retain=True)
    return c

wifi()
client = mqtt_connect()

while True:
    try:
        sensor.measure()
        payload = json.dumps({'temperature': round(sensor.temperature(), 1),
                              'humidity': round(sensor.humidity(), 1)})
    except OSError:
        payload = None  # bad read, skip this cycle
    try:
        if not wlan.isconnected():
            wifi()
        if payload:
            client.publish(STATE, payload)
    except Exception:
        machine.reset()  # lost Wi-Fi/broker: reboot and reconnect
    time.sleep(INTERVAL)
```

Copy it over and reboot the Pico:

```bash
mpremote cp main.py :main.py
mpremote reset
```

In HA: Add integration → **MQTT** → broker `127.0.0.1`, port `1883`, user `ha` and its password. A **Filament Dry Box** device with temperature and humidity entities appears automatically. A bin that stays under roughly 20% humidity is good for most filament; you can use that as a threshold in the dashboard.

## 4. Build the kiosk dashboard

### Dark theme

```bash
mkdir -p /srv/dev-disk-by-uuid-5df64eeb-59b9-4869-8500-14b847f2061b/APPDATA/homeassistant/themes
```

In `configuration.yaml`:

```yaml
frontend:
  themes: !include_dir_merge_named themes
```

Create `/srv/dev-disk-by-uuid-5df64eeb-59b9-4869-8500-14b847f2061b/APPDATA/homeassistant/themes/kiosk.yaml`:

```yaml
kiosk-dark:
  primary-background-color: "#0b0f14"
  secondary-background-color: "#0b0f14"
  card-background-color: "#141b24"
  primary-text-color: "#e6edf3"
  secondary-text-color: "#8b98a5"
  primary-color: "#4fc3f7"
  accent-color: "#ffb74d"
  divider-color: "#222c38"
  ha-card-border-radius: 14px
  ha-card-box-shadow: none
```

Restart HA (or Developer tools → YAML → Reload themes).

### The dashboard

Settings → Dashboards → **Add dashboard → New from scratch**. Title: `Kiosk`, URL: `dashboard-kiosk`, and make sure it is visible to your users. Open it, then ⋮ → **Edit dashboard → ⋮ → Raw configuration editor** and paste the YAML below.

This uses a **panel** view (a single card that fills the screen, so no scrolling), a 3x2 grid of tiles, and only core cards plus Kiosk Mode to hide the header and sidebar.

**Entity IDs below are examples.** Look up your real ones in Developer tools → States and find/replace. Likely patterns: `sensor.a1_*` and `camera.a1_*` (Bambu), `sensor.omv_*` (Glances, based on your hostname), and `sensor.drybox_*` or `sensor.filament_dry_box_*` (Pico).

```yaml
kiosk_mode:
  non_admin_settings:
    hide_header: true
    hide_sidebar: true
title: Kiosk
views:
  - title: Kiosk
    path: kiosk
    type: panel
    theme: kiosk-dark
    cards:
      - type: grid
        columns: 3
        square: false
        cards:
          # 1. 3D printer
          - type: entities
            title: Bambu A1
            show_header_toggle: false
            entities:
              - entity: sensor.a1_print_status
                name: Status
              - entity: sensor.a1_print_progress
                name: Progress
              - entity: sensor.a1_remaining_time
                name: Time left
              - entity: sensor.a1_nozzle_temperature
                name: Nozzle
              - entity: sensor.a1_bed_temperature
                name: Bed
              - entity: sensor.a1_active_tray
                name: AMS tray

          # 2. Printer camera
          - type: picture-entity
            entity: camera.a1_camera
            camera_view: live
            show_name: false
            show_state: false

          # 3. Weather
          - type: weather-forecast
            entity: weather.kbox
            show_current: true
            show_forecast: true
            forecast_type: daily

          # 4. Pixel tree
          - type: entities
            title: Pixel Tree (FPP)
            show_header_toggle: false
            entities:
              - entity: sensor.fpp_state
                name: State
              - entity: sensor.fpp_playlist
                name: Playlist
              - entity: sensor.fpp_sequence
                name: Sequence
              - entity: sensor.fpp_time_remaining
                name: Remaining

          # 5. Filament dry box
          - type: vertical-stack
            cards:
              - type: markdown
                content: "**Filament Dry Box**"
              - type: horizontal-stack
                cards:
                  - type: gauge
                    entity: sensor.filament_dry_box_temperature
                    name: Temp
                    min: 10
                    max: 60
                  - type: gauge
                    entity: sensor.filament_dry_box_humidity
                    name: Humidity
                    min: 0
                    max: 100
                    severity:
                      green: 0
                      yellow: 25
                      red: 40

          # 6. OMV server
          - type: vertical-stack
            cards:
              - type: horizontal-stack
                cards:
                  - type: gauge
                    entity: sensor.omv_cpu_usage
                    name: CPU
                  - type: gauge
                    entity: sensor.omv_memory_usage
                    name: RAM
                  - type: gauge
                    entity: sensor.omv_disk_usage
                    name: Disk
              - type: entities
                show_header_toggle: false
                entities:
                  - entity: sensor.omv_containers_active
                    name: Docker containers
                  - entity: sensor.omv_uptime
                    name: Uptime
```

For `weather.kbox`, use whatever your NWS weather entity is called. Tune sizes for your monitor (1080p works well with this layout). If something overflows, drop a row from the printer or FPP entity list.

Open **Profile** (bottom-left, as the `kiosk` user later, or now as yourself) and turn on **Always hide the sidebar** as a second layer.

## 5. Auto-booting HDMI kiosk on OMV

These steps are done over SSH on the OMV box (OMV 7 is Debian 12; OMV 8 is Debian 13; the commands are the same).

### 5.1 Install a minimal X stack

```bash
sudo apt update
sudo apt install -y --no-install-recommends xserver-xorg xinit openbox chromium unclutter x11-xserver-utils curl
```

If X later fails to start on your GPU, also install the matching driver, e.g. `xserver-xorg-video-intel` or `xserver-xorg-video-amdgpu`. The generic `modesetting` driver works on most hardware.

### 5.2 Create the kiosk user

```bash
sudo adduser --disabled-password --gecos '' kiosk
sudo usermod -aG video,render kiosk
```

### 5.3 Auto-login on tty1

```bash
sudo mkdir -p /etc/systemd/system/getty@tty1.service.d
sudo tee /etc/systemd/system/getty@tty1.service.d/autologin.conf >/dev/null <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin kiosk --noclear %I $TERM
EOF
sudo systemctl daemon-reload
```

### 5.4 Start X automatically for the kiosk user

```bash
sudo -u kiosk tee /home/kiosk/.bash_profile >/dev/null <<'EOF'
if [ -z $DISPLAY ] && [ $(tty) = /dev/tty1 ]; then
  exec startx -- -nocursor
fi
EOF

sudo -u kiosk tee /home/kiosk/.xinitrc >/dev/null <<'EOF'
#!/bin/sh
# never blank or sleep the display
xset -dpms
xset s off
xset s noblank

unclutter -idle 0.5 -root &
openbox &

# wait for Home Assistant to come up after boot
until curl -sf -o /dev/null http://localhost:8123; do sleep 3; done

# relaunch Chromium if it ever crashes
while true; do
  chromium --kiosk --noerrdialogs --disable-infobars --no-first-run \
    --disable-session-crashed-bubble --disable-translate \
    --check-for-update-interval=31536000 --password-store=basic \
    --user-data-dir=/home/kiosk/.chromium-kiosk \
    http://localhost:8123/dashboard-kiosk/kiosk
  sleep 3
done
EOF

sudo chmod +x /home/kiosk/.xinitrc
```

The `-nocursor` flag already hides the pointer; `unclutter` is a harmless extra layer in case you plug in a mouse later.

## 6. Zero-login via trusted networks

Edit `configuration.yaml` and add this at the top level. Replace `KIOSK_USER_ID` with the ID you copied in section 2.

```yaml
homeassistant:
  auth_providers:
    - type: trusted_networks
      trusted_networks:
        - 127.0.0.1
        - "::1"
      trusted_users:
        127.0.0.1: KIOSK_USER_ID
        "::1": KIOSK_USER_ID
      allow_bypass_login: true
    - type: homeassistant   # keep this so you can still log in normally
```

Check configuration, then restart Home Assistant. Notes:

- Only requests that originate **from the OMV host itself** (`127.0.0.1`) get the automatic login. Your Chromebook on `OMV_IP:8123` still sees the normal login page.
- It logs in as the **non-admin** `kiosk` user, so a stray keyboard on the server can't change settings. Keep it that way.
- Keep the `homeassistant` provider in the list, or you'll lock yourself out.
- This relies on HA using host networking. In bridge mode, the source IP would be the Docker gateway instead.

Finally, reboot the OMV server: `sudo reboot`. It should go from boot straight to the dashboard on the HDMI monitor with no input.

## 7. Verification and troubleshooting

**Checklist**

- [ ] `docker ps` shows `homeassistant`, `glances`, `mosquitto` running
- [ ] Glances, NWS, Bambu, MQTT integrations show no errors
- [ ] `sensor.fpp_state` changes when the tree starts/stops
- [ ] Dry box temp/humidity update every ~30 s
- [ ] Dashboard fits the monitor with no scrolling
- [ ] Cold reboot lands on the dashboard unattended

**Common problems**

| Symptom | Fix |
|---|---|
| Black screen or login prompt on HDMI | Check `sudo journalctl -b -u getty@tty1` and `/home/kiosk/.local/share/xorg/Xorg.0.log`. If X refuses to start as non-root, run `sudo apt install xserver-xorg-legacy`. |
| Kiosk shows the HA login page | The `kiosk` user ID is wrong, or HA isn't seeing the request as `127.0.0.1`. Check the HA log for "not trusted" entries. |
| Header/sidebar still visible | Kiosk Mode isn't installed or the dashboard YAML lacks the `kiosk_mode:` block. Hard-refresh Chromium after installing. |
| Glances integration can't connect | Confirm `curl http://127.0.0.1:61208/api/4/cpu` works on the host; the container must be in web mode (`-w`). |
| Bambu entities unavailable | Re-check the access code and that the printer is on the same network. Some A1 firmware needs LAN Mode on for local control. |
| Pico never appears | Check broker creds, and watch messages with `sudo docker exec mosquitto mosquitto_sub -u ha -P PASSWORD -t '#' -v`. |
| Screen goes blank at night | Confirm the `xset` lines ran. Also check the BIOS/console blanking settings. |

**Security hygiene:** reserve static IPs for OMV, the printer and FPP; don't expose port 8123 to the internet; and back up `APPDATA/homeassistant`. Settings → System → Backups isn't available in container installs, so copy the folder or snapshot it with OMV's rsync or backup tools.

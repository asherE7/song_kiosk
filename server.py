#!/usr/bin/env python3
"""Song kiosk server: serves the touch page and manages FPP with a PIN-protected admin menu."""
import datetime
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ----- EDIT THESE ------------------------------------------------------
FPP_URL = "http://192.168.50.59"   # your FPP Pi's address (no trailing slash)
FPP_USERNAME = os.environ.get("FPP_USERNAME")
FPP_PASSWORD = os.environ.get("FPP_PASSWORD")
ADMIN_PIN = os.environ.get("ADMIN_PIN")
HOST = "127.0.0.1"                 # kiosk API is intended for this Pi only
PORT = 8080                       # port this kiosk server listens on
MAX_QUEUE = 8                     # most songs that can wait in the queue
PIN_PROMPT_TIMEOUT_SECONDS = 30
MAX_REQUEST_BYTES = 64 * 1024
MAX_HTTP_WORKERS = 16
HTTP_REQUEST_TIMEOUT = 10
START_RETRY_SECONDS = 10

# Admin PIN (used to open the kiosk Menu)
MAX_PIN_TRIES = 5                 # wrong PINs allowed before a lockout
LOCKOUT_SECONDS = 30              # how long PIN entry is blocked after that
ADMIN_SESSION_SECONDS = 300       # how long one PIN unlock authorizes menu actions

# Volume control
VOLUME_MIN = 00                   # lowest volume the screen can set (percent)
VOLUME_MAX = 100                  # highest volume the screen can set (percent)
VOLUME_STEP = 5                   # size of each plus/minus tap (percent)
# "title" is what the screen shows. "playlist" must match the FPP playlist
# name exactly (same spelling and capitalization).
SONGS = [
    {"title": "Emmanuel", "playlist": "song_1"},
    {"title": "Christmas Jazz Volume 1", "playlist": "Christmas_Jazz_Vol_1"},
    {"title": "Christmas Jazz Volume 2", "playlist": "Christmas_Jazz_Vol_2"},
    {"title": "Lindsy Stirling", "playlist": "Lindsey_Stirling"},
    {"title": "Frank Sinatra", "playlist": "Frank_Sinatra"},
]
PLAYBACK_MODE_LABELS = {
    "normal": "Play normally",
    "repeat_song": "Repeat song",
    "repeat_playlist": "Repeat playlist",
    "shuffle": "Shuffle playlist",
}
# -----------------------------------------------------------------------

POLL_SECONDS = 1.5
HERE = Path(__file__).resolve().parent
PLAYLIST_CONFIG_PATH = HERE / "playlist_config.json"
SETTINGS_PATH = HERE / "settings.json"
PIN_CONFIG_PATH = HERE / "admin_pin.json"
TIME_HELPER_PATH = "/usr/local/sbin/songkiosk_time_control.py"
PIN_HASH_ITERATIONS = 300000
DEFAULT_SETTINGS = {
    "max_queue": MAX_QUEUE,
    "volume_min": VOLUME_MIN,
    "volume_max": VOLUME_MAX,
    "volume_step": VOLUME_STEP,
    "idle_timeout_seconds": PIN_PROMPT_TIMEOUT_SECONDS,
}
settings = dict(DEFAULT_SETTINGS)
admin_pin_hash = None
playlist_items = [dict(song) for song in SONGS]
TITLES = {s["playlist"]: s["title"] for s in SONGS}

lock = threading.Lock()
settings_io_lock = threading.Lock()
queue = []
latest = {"ok": False, "status": "unknown", "playlist": None, "volume": None,
          "queue_error": None}
tokens = {}          # unlock token -> (time it expires, scope)
pin_state = {"fails": 0, "locked_until": 0.0}
flags = {"paused": False}   # True while the queue is on hold


def atomic_write_json(value, path, mode=None):
    path = Path(path)
    temp_path = path.with_name(path.name + ".tmp")
    try:
        descriptor = os.open(
            str(temp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            mode if mode is not None else 0o666)
        if mode is not None:
            os.chmod(temp_path, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8") as config_file:
            json.dump(value, config_file, ensure_ascii=False, indent=2)
            config_file.write("\n")
        os.replace(str(temp_path), str(path))
    except OSError:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise


def validate_settings(value):
    if not isinstance(value, dict):
        raise ValueError("Settings must be an object.")
    if set(value) != set(DEFAULT_SETTINGS):
        raise ValueError("Settings have missing or unexpected fields.")

    integer_ranges = {
        "max_queue": (1, 50),
        "volume_min": (0, 99),
        "volume_max": (1, 100),
        "volume_step": (1, 100),
        "idle_timeout_seconds": (5, 600),
    }
    normalized = {}
    for key, (minimum, maximum) in integer_ranges.items():
        number = value[key]
        if isinstance(number, bool) or not isinstance(number, int) or not minimum <= number <= maximum:
            raise ValueError("%s must be an integer from %d to %d." % (key, minimum, maximum))
        normalized[key] = number
    if normalized["volume_min"] >= normalized["volume_max"]:
        raise ValueError("volume_min must be less than volume_max.")
    if ((normalized["volume_max"] - normalized["volume_min"]) %
            normalized["volume_step"]):
        raise ValueError("volume_step must divide the volume range evenly.")

    return normalized


def validate_time_settings(value):
    expected = {
        "timezone", "ntp_server", "kiosk_ntp_enabled", "kiosk_local_time",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError("Time settings have missing or unexpected fields.")
    timezone = value["timezone"]
    if (not isinstance(timezone, str) or len(timezone) > 128 or
            not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_.+-]+)*", timezone) or
            ".." in timezone.split("/")):
        raise ValueError("timezone must be a valid time-zone identifier.")
    ntp_server = value["ntp_server"]
    if not isinstance(ntp_server, str) or len(ntp_server) > 253:
        raise ValueError("ntp_server must be a hostname or IP address.")
    if ntp_server:
        try:
            ipaddress.ip_address(ntp_server)
        except ValueError:
            labels = ntp_server.rstrip(".").split(".")
            if (not labels or any(
                    not re.fullmatch(
                        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                    for label in labels)):
                raise ValueError("ntp_server must be a hostname or IP address.")
    if not isinstance(value["kiosk_ntp_enabled"], bool):
        raise ValueError("kiosk_ntp_enabled must be a boolean.")
    if value["kiosk_ntp_enabled"] and not ntp_server:
        raise ValueError("Set an NTP server before enabling synchronization.")
    local_time = value["kiosk_local_time"]
    if not isinstance(local_time, str):
        raise ValueError("Enter a manual date and time for the kiosk.")
    if not value["kiosk_ntp_enabled"] or local_time:
        try:
            datetime.datetime.strptime(local_time, "%Y-%m-%dT%H:%M")
        except ValueError as exc:
            raise ValueError("Enter a valid manual date and time for the kiosk.") from exc
    return dict(value)


def apply_settings(value):
    global settings, MAX_QUEUE, VOLUME_MIN, VOLUME_MAX, VOLUME_STEP
    normalized = validate_settings(value)
    with lock:
        settings = normalized
        MAX_QUEUE = normalized["max_queue"]
        VOLUME_MIN = normalized["volume_min"]
        VOLUME_MAX = normalized["volume_max"]
        VOLUME_STEP = normalized["volume_step"]
    return dict(normalized)


def load_settings(path=None):
    path = Path(path) if path is not None else Path(SETTINGS_PATH)
    try:
        contents = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        normalized = validate_settings(DEFAULT_SETTINGS)
        atomic_write_json(normalized, path)
    else:
        try:
            normalized = validate_settings(json.loads(contents))
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError("Invalid settings at %s: %s" % (path, exc)) from exc
    return apply_settings(normalized)


def save_settings(value, path=None):
    normalized = validate_settings(value)
    with settings_io_lock:
        atomic_write_json(normalized, path if path is not None else SETTINGS_PATH)
        return apply_settings(normalized)


def validate_admin_pin(pin):
    if not isinstance(pin, str) or len(pin) != 6 or not pin.isascii() or not pin.isdigit():
        raise ValueError("PIN must contain six digits.")
    if pin in {"100713", "123456", "000000"}:
        raise ValueError("Choose a PIN that is not a known default.")


def make_pin_hash(pin):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", pin.encode("ascii"), salt, PIN_HASH_ITERATIONS)
    return {
        "algorithm": "pbkdf2_sha256",
        "iterations": PIN_HASH_ITERATIONS,
        "salt": salt.hex(),
        "digest": digest.hex(),
    }


def validate_pin_hash(value):
    if not isinstance(value, dict) or set(value) != {
            "algorithm", "iterations", "salt", "digest"}:
        raise ValueError("PIN configuration is malformed.")
    if value["algorithm"] != "pbkdf2_sha256":
        raise ValueError("PIN configuration uses an unsupported algorithm.")
    iterations = value["iterations"]
    if isinstance(iterations, bool) or not isinstance(iterations, int) or not 100000 <= iterations <= 1000000:
        raise ValueError("PIN configuration has invalid hash parameters.")
    salt = value["salt"]
    digest = value["digest"]
    if (not isinstance(salt, str) or not re.fullmatch(r"[0-9a-f]{32}", salt) or
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("PIN configuration is malformed.")
    return dict(value)


def load_admin_pin_config(path=None):
    global admin_pin_hash
    path = Path(path) if path is not None else Path(PIN_CONFIG_PATH)
    try:
        contents = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        admin_pin_hash = None
    else:
        try:
            admin_pin_hash = validate_pin_hash(json.loads(contents))
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError("Invalid admin PIN configuration at %s: %s" % (path, exc)) from exc
    return admin_pin_hash


def verify_admin_pin(pin):
    if not isinstance(pin, str):
        return False
    if admin_pin_hash is None:
        return isinstance(ADMIN_PIN, str) and hmac.compare_digest(
            pin.encode("utf-8"), ADMIN_PIN.encode("utf-8"))
    digest = hashlib.pbkdf2_hmac(
        "sha256", pin.encode("utf-8"), bytes.fromhex(admin_pin_hash["salt"]),
        admin_pin_hash["iterations"]).hex()
    return hmac.compare_digest(digest, admin_pin_hash["digest"])


def change_admin_pin(new_pin, path=None):
    global admin_pin_hash
    validate_admin_pin(new_pin)
    pin_hash = make_pin_hash(new_pin)
    atomic_write_json(pin_hash, path if path is not None else PIN_CONFIG_PATH, mode=0o600)
    with lock:
        admin_pin_hash = pin_hash
        tokens.clear()
        pin_state.update(fails=0, locked_until=0.0)


def normalize_playlist_items(items):
    if not isinstance(items, list):
        raise ValueError("Playlist configuration must be a list.")
    normalized = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each playlist configuration item must be an object.")
        name = item.get("playlist")
        title = item.get("title")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Each playlist must have a non-empty name.")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Each playlist must have a non-empty title.")
        if name in seen:
            raise ValueError("Playlist names must be unique.")
        seen.add(name)
        normalized.append({"title": title, "playlist": name})
    return normalized


def write_playlist_config(items, path=None):
    path = Path(path) if path is not None else Path(PLAYLIST_CONFIG_PATH)
    atomic_write_json(items, path)


def apply_playlist_items(items):
    global playlist_items, TITLES
    with lock:
        playlist_items = [dict(item) for item in items]
        TITLES = {item["playlist"]: item["title"] for item in playlist_items}


def load_playlist_config(path=None):
    path = Path(path) if path is not None else Path(PLAYLIST_CONFIG_PATH)
    try:
        contents = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        items = normalize_playlist_items(SONGS)
        write_playlist_config(items, path)
    else:
        try:
            items = normalize_playlist_items(json.loads(contents))
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError("Invalid playlist configuration at %s: %s" % (path, exc)) from exc
    apply_playlist_items(items)
    return [dict(item) for item in items]


def current_playlist_items():
    with lock:
        return [dict(item) for item in playlist_items]


def parse_fpp_playlist_names(response):
    try:
        names = json.loads(response)
    except json.JSONDecodeError as exc:
        raise ValueError("FPP returned invalid playlist JSON.") from exc
    if not isinstance(names, list) or any(
            not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError("FPP returned an unexpected playlist list.")
    if len(set(names)) != len(names):
        raise ValueError("FPP returned duplicate playlist names.")
    return names


def get_fpp_playlist_names():
    return parse_fpp_playlist_names(fpp_request("/api/playlists"))


def check_config():
    if not FPP_USERNAME or not FPP_PASSWORD:
        raise SystemExit("Set FPP_USERNAME and FPP_PASSWORD environment variables before starting.")
    if admin_pin_hash is None:
        try:
            validate_admin_pin(ADMIN_PIN)
        except ValueError as exc:
            raise SystemExit("Set ADMIN_PIN to a private six-digit value in /etc/songkiosk.env: %s" % exc)
    if not (0 <= VOLUME_MIN < VOLUME_MAX <= 100 and VOLUME_STEP > 0):
        raise SystemExit("Check VOLUME_MIN, VOLUME_MAX and VOLUME_STEP.")


def to_int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def fpp_opener():
    """Create an opener that answers FPP's HTTP Basic Auth challenge."""
    password_manager = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    password_manager.add_password(None, FPP_URL, FPP_USERNAME, FPP_PASSWORD)
    auth_handler = urllib.request.HTTPBasicAuthHandler(password_manager)
    return urllib.request.build_opener(auth_handler)


def fpp_request(path):
    with fpp_opener().open(FPP_URL + path, timeout=4) as resp:
        return resp.read().decode("utf-8", "replace")


def queued_playlist(entry):
    return entry["playlist"] if isinstance(entry, dict) else entry


def queued_mode(entry):
    return entry.get("mode", "normal") if isinstance(entry, dict) else "normal"


def playlist_has_single_sequence(name):
    path = "/api/playlist/" + urllib.parse.quote(name, safe="")
    try:
        playlist = json.loads(fpp_request(path))
    except json.JSONDecodeError as exc:
        raise ValueError("FPP returned invalid playlist details.") from exc
    if not isinstance(playlist, dict):
        raise ValueError("FPP returned invalid playlist details.")

    sections = []
    for section_name in ("leadIn", "mainPlaylist", "leadOut"):
        entries = playlist.get(section_name, [])
        if not isinstance(entries, list):
            raise ValueError("FPP returned invalid playlist details.")
        sections.extend(entries)
    if len(sections) != 1:
        return False

    entry = sections[0]
    if not isinstance(entry, dict) or entry.get("type") not in ("sequence", "both"):
        return False
    enabled = entry.get("enabled", 1)
    return enabled is not False and enabled != 0 and enabled != "0"


def call_kiosk_time_helper(request):
    command = ["/usr/bin/sudo", "-n", TIME_HELPER_PATH]
    try:
        response = subprocess.run(
            command, input=json.dumps(request), check=False, timeout=30,
            capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Could not run the kiosk time helper") from exc
    try:
        result = json.loads(response.stdout)
    except (json.JSONDecodeError, TypeError) as exc:
        raise RuntimeError("Kiosk time helper returned invalid data") from exc
    if (response.returncode != 0 or not isinstance(result, dict) or
            result.get("ok") is not True):
        message = result.get("message") if isinstance(result, dict) else None
        raise RuntimeError(message or "Kiosk time helper failed")
    if not isinstance(result.get("time"), dict):
        raise RuntimeError("Kiosk time helper returned invalid data")
    return result["time"]


def get_fpp_setting(name):
    result = json.loads(fpp_request("/api/settings/" + name))
    if not isinstance(result, dict) or "value" not in result:
        raise ValueError("FPP returned an invalid setting")
    return result["value"]


def set_fpp_setting(name, value):
    request = urllib.request.Request(
        FPP_URL + "/api/settings/" + name,
        data=value.encode("utf-8"),
        headers={"Content-Type": "text/plain; charset=utf-8"},
        method="PUT",
    )
    with fpp_opener().open(request, timeout=8) as response:
        result = json.loads(response.read().decode("utf-8", "replace"))
    if not isinstance(result, dict) or result.get("status") != "OK":
        raise ValueError("FPP did not apply the setting")


def read_time_settings():
    kiosk_time = call_kiosk_time_helper({"action": "status"})
    timezone = get_fpp_setting("TimeZone")
    ntp_server = get_fpp_setting("ntpServer")
    use_ntp_from_dhcp = get_fpp_setting("UseNTPFromDHCP")
    if not isinstance(timezone, str) or not isinstance(ntp_server, str):
        raise ValueError("FPP returned invalid time settings")
    if not isinstance(kiosk_time, dict) or not isinstance(kiosk_time.get("ntp_enabled"), bool):
        raise ValueError("Kiosk time helper returned invalid status")
    if not isinstance(kiosk_time.get("timezone"), str) or not isinstance(kiosk_time.get("ntp_server"), str):
        raise ValueError("Kiosk time helper returned invalid status")
    if not isinstance(kiosk_time.get("local_time"), str):
        raise ValueError("Kiosk time helper returned invalid status")
    if str(use_ntp_from_dhcp).lower() not in ("0", "1", "false", "true"):
        raise ValueError("FPP returned invalid DHCP NTP setting")
    result = {
        "timezone": timezone,
        "ntp_server": ntp_server,
        "kiosk_ntp_enabled": kiosk_time["ntp_enabled"],
        "kiosk_local_time": kiosk_time["local_time"],
        "fpp_ntp_enabled": True,
        "fpp_ntp_from_dhcp": str(use_ntp_from_dhcp).lower() in ("1", "true"),
        "settings_differ": (
            kiosk_time["timezone"] != timezone or
            kiosk_time["ntp_server"] != ntp_server
        ),
    }
    validate_time_settings({
        "timezone": result["timezone"],
        "ntp_server": result["ntp_server"],
        "kiosk_ntp_enabled": result["kiosk_ntp_enabled"],
        "kiosk_local_time": result["kiosk_local_time"],
    })
    return result


def set_fpp_volume(vol):
    """Set FPP's volume. Try the documented POST first, then the command API."""
    body = json.dumps({"volume": vol}).encode("utf-8")
    req = urllib.request.Request(
        FPP_URL + "/api/system/volume", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        fpp_opener().open(req, timeout=4).read()
    except Exception as exc:
        print("Volume POST failed (%s); trying command API" % exc, flush=True)
        fpp_request("/api/command/Volume%20Set/" + str(vol))
    with lock:
        latest["volume"] = vol


def stop_fpp_playlist():
    """Stop the playlist that is playing now. Try FPP's Stop Now command first."""
    try:
        fpp_request("/api/command/Stop%20Now")
    except Exception as exc:
        print("Stop Now failed (%s); trying playlist stop" % exc, flush=True)
        fpp_request("/api/playlists/stop")


def start_fpp_playlist(name, mode):
    encoded_name = urllib.parse.quote(name, safe="")
    if mode == "normal":
        path = "/api/playlist/" + encoded_name + "/start"
    elif mode in ("repeat_song", "repeat_playlist"):
        path = "/api/playlist/" + encoded_name + "/start/true"
    elif mode == "shuffle":
        path = "/api/command/Start%20Playlist/" + encoded_name + "/false/true/false"
    else:
        raise ValueError("Unsupported playback mode.")

    response = fpp_request(path)
    try:
        result = json.loads(response)
    except json.JSONDecodeError:
        return
    if isinstance(result, dict) and result.get("Status") == "Error":
        raise RuntimeError(result.get("Message") or "FPP rejected the playlist start.")


def start_next_queued_playlist():
    """Try the queue head once; leave it queued unless FPP accepts the start."""
    with lock:
        nxt = None if (flags["paused"] or not queue) else dict(
            queue[0] if isinstance(queue[0], dict) else
            {"playlist": queue[0], "mode": "normal"})
    if nxt is None:
        return False, False
    name = queued_playlist(nxt)
    mode = queued_mode(nxt)
    try:
        start_fpp_playlist(name, mode)
    except Exception as exc:
        with lock:
            if any(queued_playlist(item) == name for item in queue):
                latest["queue_error"] = (
                    "Could not start %s; it remains queued and will retry shortly." %
                    TITLES.get(name, name))
            else:
                latest["queue_error"] = None
        print("FPP start error:", exc, flush=True)
        return True, False
    with lock:
        if queue and queued_playlist(queue[0]) == name:
            queue.pop(0)
        latest.update(status="playing", playlist=name, queue_error=None)
    print("Started playlist:", name, "with mode", mode, flush=True)
    return True, True


def worker():
    """Watch FPP. When it is idle and songs are queued, start the next one."""
    retry_after = 0.0
    while True:
        time.sleep(POLL_SECONDS)
        try:
            status = json.loads(fpp_request("/api/fppd/status"))
            name = status.get("status_name", "unknown")
            current = status.get("current_playlist") or {}
            playlist = current.get("playlist") or None
            vol = to_int(status.get("volume"))
            with lock:
                latest.update(ok=True, status=name, playlist=playlist)
                if vol is not None:
                    latest["volume"] = vol
        except Exception as exc:
            with lock:
                latest.update(ok=False, status="unreachable", playlist=None)
            print("FPP status error:", exc, flush=True)
            continue
        if name != "idle":
            continue
        if time.monotonic() < retry_after:
            continue
        attempted, started = start_next_queued_playlist()
        if attempted:
            if started:
                retry_after = 0.0
            else:
                retry_after = time.monotonic() + START_RETRY_SECONDS
        if started:
            time.sleep(3)  # give FPP time to switch from idle to playing


def try_unlock(pin, scope):
    """Check the shared PIN for startup access or an admin session."""
    if scope not in ("admin", "startup"):
        return {"ok": False, "message": "Bad request"}, 400
    now = time.monotonic()
    with lock:
        if now < pin_state["locked_until"]:
            wait = int(pin_state["locked_until"] - now) + 1
            return {"ok": False, "message": "Too many tries. Wait %d seconds." % wait}, 429
        if verify_admin_pin(pin):
            pin_state["fails"] = 0
            for t in [t for t, (exp, _) in tokens.items() if exp <= now]:
                del tokens[t]
            if scope == "startup":
                return {"ok": True, "scope": "startup"}, 200
            seconds = ADMIN_SESSION_SECONDS
            token = secrets.token_hex(16)
            tokens[token] = (now + seconds, scope)
            reply = {"ok": True, "token": token, "seconds": seconds, "scope": scope}
            reply.update(min=VOLUME_MIN, max=VOLUME_MAX, step=VOLUME_STEP,
                         idle_timeout=settings["idle_timeout_seconds"],
                         volume=latest["volume"])
            return reply, 200
        pin_state["fails"] += 1
        if pin_state["fails"] >= MAX_PIN_TRIES:
            pin_state["fails"] = 0
            pin_state["locked_until"] = now + LOCKOUT_SECONDS
            return {"ok": False,
                    "message": "Too many tries. Wait %d seconds." % LOCKOUT_SECONDS}, 429
        left = MAX_PIN_TRIES - pin_state["fails"]
        word = "try" if left == 1 else "tries"
        return {"ok": False, "message": "Wrong PIN (%d %s left)" % (left, word)}, 403


def token_ok(token, scope):
    if not isinstance(token, str):
        return False
    now = time.monotonic()
    with lock:
        entry = tokens.get(token)
        if entry is None:
            return False
        exp, tscope = entry
        if now >= exp:
            del tokens[token]
            return False
        return tscope == "admin" and scope == "admin"


def consume_token(token, scope):
    """Validate and invalidate a one-time authorization token atomically."""
    if not isinstance(token, str):
        return False
    now = time.monotonic()
    with lock:
        entry = tokens.pop(token, None)
        if entry is None:
            return False
        exp, tscope = entry
        return now < exp and tscope == "admin" and scope == "admin"


def start_power_action(action):
    """Run one fixed system power action without invoking a shell."""
    commands = {
        "reboot": ["/usr/bin/sudo", "-n", "/usr/bin/systemctl", "reboot"],
        "shutdown": ["/usr/bin/sudo", "-n", "/usr/bin/systemctl", "poweroff"],
    }
    command = commands.get(action)
    if command is None:
        raise ValueError("Unsupported power action")
    try:
        subprocess.run(command, check=True, timeout=10, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        print("Power action failed with exit code", exc.returncode, detail, flush=True)
    except (OSError, subprocess.SubprocessError) as exc:
        print("Power action failed:", exc, flush=True)


def power_permission_ok(action):
    """Check sudo authorization without executing the system power command."""
    commands = {
        "reboot": ["/usr/bin/systemctl", "reboot"],
        "shutdown": ["/usr/bin/systemctl", "poweroff"],
    }
    command = commands.get(action)
    if command is None:
        return False
    try:
        subprocess.run(
            ["/usr/bin/sudo", "-n", "-l", *command],
            check=True, timeout=5, capture_output=True, text=True)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = "SongKiosk"
    sys_version = ""

    def setup(self):
        self.request.settimeout(HTTP_REQUEST_TIMEOUT)
        super().setup()

    def log_message(self, fmt, *args):
        pass  # keep the log quiet

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; connect-src 'self'; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        super().end_headers()

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        if self.headers.get("Transfer-Encoding") is not None:
            self.close_connection = True
            self.send_json({"ok": False, "message": "Transfer-Encoding is not supported"}, 400)
            return None
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self.close_connection = True
            self.send_json({"ok": False, "message": "Content-Length is required"}, 411)
            return None
        try:
            length = int(raw_length)
        except ValueError:
            self.close_connection = True
            self.send_json({"ok": False, "message": "Invalid Content-Length"}, 400)
            return None
        if length < 0:
            self.close_connection = True
            self.send_json({"ok": False, "message": "Invalid Content-Length"}, 400)
            return None
        if length > MAX_REQUEST_BYTES:
            self.close_connection = True
            self.send_json({"ok": False, "message": "Request body is too large"}, 413)
            return None
        if self.headers.get_content_type() != "application/json":
            self.close_connection = True
            self.send_json({"ok": False, "message": "Content-Type must be application/json"}, 415)
            return None
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("incomplete request body")
            data = json.loads(body or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError, OSError, ValueError):
            self.close_connection = True
            self.send_json({"ok": False, "message": "Malformed JSON body"}, 400)
            return None
        if not isinstance(data, dict):
            self.send_json({"ok": False, "message": "JSON body must be an object"}, 400)
            return None
        return data

    def do_GET(self):
        request_path = urllib.parse.urlsplit(self.path).path
        if self.path in ("/", "/index.html"):
            body = (HERE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif request_path == "/startup-logo.png":
            body = (HERE / "Site Logo Transparent 4.png").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/songs":
            self.send_json(current_playlist_items())
        elif self.path == "/api/state":
            with lock:
                st = dict(latest)
                waiting = list(queue)
                paused = flags["paused"]
            playing = TITLES.get(st["playlist"], st["playlist"]) if st["playlist"] else None
            queue_items = [{
                "playlist": queued_playlist(item),
                "title": TITLES.get(queued_playlist(item), queued_playlist(item)),
                "mode": queued_mode(item),
                "mode_label": PLAYBACK_MODE_LABELS[queued_mode(item)],
            } for item in waiting]
            self.send_json({
                "fpp_ok": st["ok"],
                "status": st["status"],
                "playing": playing,
                "queue": [item["title"] for item in queue_items],
                "queue_items": queue_items,
                "max": MAX_QUEUE,
                "volume": st["volume"],
                "paused": paused,
                "queue_error": st.get("queue_error"),
            })
        else:
            self.send_error(404)

    def do_POST(self):
        data = self.read_json()
        if data is None:
            return
        path = self.path
        if path == "/api/request":
            self.handle_request(data)
        elif path == "/api/unlock":
            self.send_json(*try_unlock(data.get("pin", ""), data.get("scope", "admin")))
        elif path == "/api/lock":
            token = data.get("token")
            if isinstance(token, str):
                with lock:
                    tokens.pop(token, None)
            self.send_json({"ok": True})
        elif path == "/api/playlist-manager/list":
            self.handle_playlist_manager(data, "list")
        elif path == "/api/playlist-manager/save":
            self.handle_playlist_manager(data, "save")
        elif path == "/api/settings/read":
            self.handle_settings(data, "read")
        elif path == "/api/settings/save":
            self.handle_settings(data, "save")
        elif path == "/api/time/read":
            self.handle_time_settings(data, "read")
        elif path == "/api/time/save":
            self.handle_time_settings(data, "save")
        elif path == "/api/pin/change":
            self.handle_pin_change(data)
        elif path == "/api/volume":
            self.handle_volume(data)
        elif path in ("/api/queue/remove", "/api/queue/clear", "/api/skip",
                      "/api/stop", "/api/resume"):
            self.handle_queue_admin(path, data)
        elif path in ("/api/power/reboot", "/api/power/shutdown"):
            self.handle_power(data, path.rsplit("/", 1)[-1])
        else:
            self.send_error(404)

    def handle_settings(self, data, action):
        if not token_ok(data.get("token"), "admin"):
            self.send_json({"ok": False, "locked": True, "message": "Locked"}, 403)
            return
        if action == "read":
            with lock:
                current = dict(settings)
            self.send_json({"ok": True, "settings": current})
            return
        try:
            requested = validate_settings(data.get("settings"))
        except ValueError as exc:
            self.send_json({"ok": False, "message": str(exc)}, 400)
            return
        try:
            saved = save_settings(requested)
        except OSError as exc:
            print("Settings save error:", exc, flush=True)
            self.send_json({"ok": False, "message": "Could not save settings"}, 500)
            return
        self.send_json({"ok": True, "settings": saved, "message": "Settings saved"})

    def handle_time_settings(self, data, action):
        if not token_ok(data.get("token"), "admin"):
            self.send_json({"ok": False, "locked": True, "message": "Locked"}, 403)
            return
        if action == "read":
            try:
                current = read_time_settings()
            except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                print("Time settings read error:", exc, flush=True)
                self.send_json({
                    "ok": False,
                    "message": "Could not read settings from the kiosk and FPP",
                }, 502)
                return
            self.send_json({"ok": True, "time": current})
            return

        try:
            requested = validate_time_settings(data.get("time"))
        except ValueError as exc:
            self.send_json({"ok": False, "message": str(exc)}, 400)
            return

        try:
            dhcp_value = get_fpp_setting("UseNTPFromDHCP")
            if str(dhcp_value).lower() not in ("0", "1", "false", "true"):
                raise ValueError("FPP returned an invalid DHCP NTP setting")
        except (OSError, ValueError, TimeoutError) as exc:
            print("FPP time settings read error:", exc, flush=True)
            self.send_json({
                "ok": False,
                "message": "Could not verify the FPP NTP settings; no time settings were changed",
            }, 502)
            return

        try:
            set_fpp_setting("TimeZone", requested["timezone"])
        except (OSError, ValueError, TimeoutError) as exc:
            print("FPP time-zone update error:", exc, flush=True)
            self.send_json({
                "ok": False,
                "message": "Could not apply the FPP time zone; the kiosk clock was not changed",
                "applied_devices": [],
                "failed_device": "FPP",
            }, 502)
            return
        try:
            set_fpp_setting("ntpServer", requested["ntp_server"])
        except (OSError, ValueError, TimeoutError) as exc:
            print("FPP NTP-server update error:", exc, flush=True)
            self.send_json({
                "ok": False,
                "message": (
                    "FPP time zone was updated, but its NTP server could not be; "
                    "the kiosk clock was not changed"
                ),
                "applied_devices": ["FPP time zone"],
                "failed_device": "FPP",
            }, 502)
            return
        try:
            kiosk_time = call_kiosk_time_helper({
                "action": "configure",
                "timezone": requested["timezone"],
                "ntp_server": requested["ntp_server"],
                "ntp_enabled": requested["kiosk_ntp_enabled"],
                "local_time": requested["kiosk_local_time"],
            })
        except RuntimeError as exc:
            print("Kiosk time settings update error:", exc, flush=True)
            self.send_json({
                "ok": False,
                "message": "FPP time settings were applied, but the kiosk clock could not be updated",
                "applied_devices": ["FPP"],
                "failed_device": "kiosk",
            }, 502)
            return

        result = {
            "timezone": requested["timezone"],
            "ntp_server": requested["ntp_server"],
            "kiosk_ntp_enabled": requested["kiosk_ntp_enabled"],
            "kiosk_local_time": kiosk_time.get("local_time", requested["kiosk_local_time"]),
            "fpp_ntp_enabled": True,
            "fpp_ntp_from_dhcp": str(dhcp_value).lower() in ("1", "true"),
            "settings_differ": False,
        }
        message = "Time settings applied to the kiosk and FPP"
        if result["fpp_ntp_from_dhcp"]:
            message += "; FPP's DHCP NTP server may override the shared server"
        self.send_json({
            "ok": True,
            "time": result,
            "message": message,
        })

    def handle_pin_change(self, data):
        token = data.get("token")
        if not token_ok(token, "admin"):
            self.send_json({"ok": False, "locked": True, "message": "Locked"}, 403)
            return
        new_pin = data.get("new_pin")
        if new_pin != data.get("confirm_new_pin"):
            self.send_json({"ok": False, "message": "New PIN entries do not match"}, 400)
            return
        if new_pin == data.get("current_pin"):
            self.send_json({"ok": False, "message": "New PIN must differ from the current PIN"}, 400)
            return
        try:
            validate_admin_pin(new_pin)
        except ValueError as exc:
            self.send_json({"ok": False, "message": str(exc)}, 400)
            return
        response, status = try_unlock(data.get("current_pin"), "startup")
        if status != 200:
            self.send_json(response, status)
            return
        if not token_ok(token, "admin"):
            self.send_json({"ok": False, "locked": True, "message": "Locked"}, 403)
            return
        try:
            change_admin_pin(new_pin)
        except OSError as exc:
            print("Admin PIN save error:", exc, flush=True)
            self.send_json({"ok": False, "message": "Could not save the new PIN"}, 500)
            return
        self.send_json({"ok": True, "message": "PIN changed. Unlock with the new PIN."})

    def handle_playlist_manager(self, data, action):
        if not token_ok(data.get("token"), "admin"):
            self.send_json({"ok": False, "locked": True, "message": "Locked"}, 403)
            return
        if action == "list":
            try:
                available = get_fpp_playlist_names()
            except (OSError, ValueError, TimeoutError) as exc:
                print("Playlist list error:", exc, flush=True)
                self.send_json({"ok": False, "message": "Could not load playlists from FPP"}, 502)
                return
            self.send_json({
                "ok": True,
                "available": available,
                "selected": current_playlist_items(),
            })
            return

        requested = data.get("playlists")
        if not isinstance(requested, list) or any(not isinstance(name, str) for name in requested):
            self.send_json({"ok": False, "message": "Playlists must be a list of names"}, 400)
            return
        if len(set(requested)) != len(requested):
            self.send_json({"ok": False, "message": "Playlist names must be unique"}, 400)
            return
        try:
            available = set(get_fpp_playlist_names())
        except (OSError, ValueError, TimeoutError) as exc:
            print("Playlist validation error:", exc, flush=True)
            self.send_json({"ok": False, "message": "Could not verify playlists with FPP"}, 502)
            return

        existing = current_playlist_items()
        existing_names = {item["playlist"] for item in existing}
        if any(name not in available and name not in existing_names for name in requested):
            self.send_json({"ok": False, "message": "One or more playlists are not available in FPP"}, 400)
            return
        existing_titles = {item["playlist"]: item["title"] for item in existing}
        items = [{"playlist": name, "title": existing_titles.get(name, name)}
                 for name in requested]
        try:
            write_playlist_config(items)
        except OSError as exc:
            print("Playlist configuration save error:", exc, flush=True)
            self.send_json({"ok": False, "message": "Could not save playlist configuration"}, 500)
            return
        apply_playlist_items(items)
        self.send_json({
            "ok": True,
            "selected": items,
            "available": sorted(available),
            "message": "Playlist buttons saved",
        })

    def handle_request(self, data):
        name = data.get("playlist")
        if not isinstance(name, str) or name not in TITLES:
            self.send_json({"ok": False, "message": "Unknown song"}, 400)
            return
        mode = data.get("mode", "normal")
        if not isinstance(mode, str) or mode not in PLAYBACK_MODE_LABELS:
            self.send_json({"ok": False, "message": "Unknown playback mode"}, 400)
            return
        if mode == "repeat_song":
            try:
                single_sequence = playlist_has_single_sequence(name)
            except (OSError, ValueError) as exc:
                print("Playlist validation error:", exc, flush=True)
                self.send_json({
                    "ok": False,
                    "message": "Could not verify this playlist with FPP",
                }, 502)
                return
            if not single_sequence:
                self.send_json({
                    "ok": False,
                    "message": "Repeat song is available only for playlists containing one sequence",
                }, 400)
                return
        with lock:
            if any(queued_playlist(item) == name for item in queue):
                result = ({"ok": False, "message": "Already in the queue"}, 409)
            elif latest["status"] != "idle" and latest["playlist"] == name:
                result = ({"ok": False, "message": "That song is playing now"}, 409)
            elif len(queue) >= MAX_QUEUE:
                result = ({"ok": False, "message": "The queue is full"}, 429)
            else:
                queue.append({"playlist": name, "mode": mode})
                note = " Playback is on hold." if flags["paused"] else ""
                result = ({"ok": True,
                           "message": "Added to the queue (spot %d).%s" % (len(queue), note)}, 200)
        self.send_json(*result)

    def handle_volume(self, data):
        if not token_ok(data.get("token"), "admin"):
            self.send_json({"ok": False, "locked": True, "message": "Locked"}, 403)
            return
        vol = to_int(data.get("volume"))
        if vol is None:
            self.send_json({"ok": False, "message": "Bad volume"}, 400)
            return
        vol = max(VOLUME_MIN, min(VOLUME_MAX, vol))
        try:
            set_fpp_volume(vol)
        except Exception as exc:
            print("Volume error:", exc, flush=True)
            self.send_json({"ok": False, "message": "Could not reach FPP"}, 502)
            return
        self.send_json({"ok": True, "volume": vol})

    def handle_queue_admin(self, path, data):
        if not token_ok(data.get("token"), "admin"):
            self.send_json({"ok": False, "locked": True, "message": "Locked"}, 403)
            return
        if path == "/api/queue/remove":
            name = data.get("playlist")
            with lock:
                item = next((queued for queued in queue
                             if queued_playlist(queued) == name), None)
                if item is not None:
                    queue.remove(item)
                    latest["queue_error"] = None
                    result = ({"ok": True, "message": "Removed"}, 200)
                else:
                    result = ({"ok": False, "message": "Already gone from the queue"}, 404)
            self.send_json(*result)
        elif path == "/api/queue/clear":
            with lock:
                count = len(queue)
                del queue[:]
                latest["queue_error"] = None
            self.send_json({"ok": True, "message": "Queue cleared (%d removed)" % count})
        elif path == "/api/stop":
            # Stop the current song and hold the queue until Resume is tapped.
            with lock:
                flags["paused"] = True
                busy = latest["status"] != "idle"
            if busy:
                try:
                    stop_fpp_playlist()
                except Exception as exc:
                    with lock:
                        flags["paused"] = False
                    print("Stop error:", exc, flush=True)
                    self.send_json({"ok": False, "message": "Could not reach FPP"}, 502)
                    return
            self.send_json({"ok": True, "message": "Stopped. The queue is on hold."})
        elif path == "/api/resume":
            with lock:
                flags["paused"] = False
            self.send_json({"ok": True, "message": "Queue resumed"})
        else:  # /api/skip
            with lock:
                busy = latest["status"] != "idle"
            if not busy:
                self.send_json({"ok": False, "message": "Nothing is playing"}, 409)
                return
            try:
                stop_fpp_playlist()
            except Exception as exc:
                print("Skip error:", exc, flush=True)
                self.send_json({"ok": False, "message": "Could not reach FPP"}, 502)
                return
            self.send_json({"ok": True, "message": "Skipped"})

    def handle_power(self, data, action):
        if action not in ("reboot", "shutdown"):
            self.send_json({"ok": False, "message": "Unsupported power action"}, 400)
            return
        token = data.get("token")
        if not token_ok(token, "admin"):
            self.send_json({"ok": False, "locked": True, "message": "Locked"}, 403)
            return
        if not power_permission_ok(action):
            self.send_json({
                "ok": False,
                "message": "Power controls are not configured on this Pi. See POWER_SETUP.md.",
            }, 503)
            return
        if not consume_token(token, "admin"):
            self.send_json({"ok": False, "locked": True, "message": "Locked"}, 403)
            return
        # Delay execution so the HTTP acknowledgment can reach the kiosk first.
        timer = threading.Timer(1.5, start_power_action, args=(action,))
        timer.daemon = True
        timer.start()
        label = "Rebooting" if action == "reboot" else "Shutting down"
        self.send_json({"ok": True, "message": label + " the kiosk Pi"})


class KioskHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server with a fixed worker limit and small accept backlog."""
    daemon_threads = True
    request_queue_size = MAX_HTTP_WORKERS

    def __init__(self, server_address, request_handler):
        self._worker_slots = threading.BoundedSemaphore(MAX_HTTP_WORKERS)
        super().__init__(server_address, request_handler)

    def process_request(self, request, client_address):
        if not self._worker_slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Connection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._worker_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()


if __name__ == "__main__":
    try:
        load_settings()
        load_admin_pin_config()
    except (OSError, ValueError) as exc:
        raise SystemExit("Settings configuration error: %s" % exc)
    check_config()
    try:
        load_playlist_config()
    except (OSError, ValueError) as exc:
        raise SystemExit("Playlist configuration error: %s" % exc)
    threading.Thread(target=worker, daemon=True).start()
    print("Song kiosk listening on %s:%d" % (HOST, PORT), flush=True)
    KioskHTTPServer((HOST, PORT), Handler).serve_forever()
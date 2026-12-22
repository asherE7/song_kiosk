#!/usr/bin/env python3
"""Song kiosk server: serves the touch page and manages FPP with a PIN-protected admin menu."""
import base64
import copy
import datetime
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

def _env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return None


# ----- EDIT THESE ------------------------------------------------------
# Set FPP_URL in /etc/songkiosk.env (your FPP Pi's address, no trailing slash).
FPP_URL = os.environ.get("FPP_URL", "http://192.168.50.141").rstrip("/")
FPP_USERNAME = os.environ.get("FPP_USERNAME")
FPP_PASSWORD = os.environ.get("FPP_PASSWORD")
TUYA_API_URL = os.environ.get("TUYA_API_URL", "").rstrip("/")
TUYA_ACCESS_ID = os.environ.get("TUYA_ACCESS_ID")
TUYA_ACCESS_SECRET = os.environ.get("TUYA_ACCESS_SECRET")
TUYA_DEVICE_ID = os.environ.get("TUYA_DEVICE_ID")
TUYA_SWITCH_CODE = os.environ.get("TUYA_SWITCH_CODE")
ADMIN_PIN = os.environ.get("ADMIN_PIN")
HOST = "127.0.0.1"                 # kiosk API is intended for this Pi only
PORT = 8080                       # port this kiosk server listens on
# The DJ web interface uses its own LAN listener. Set DJ_HOST=127.0.0.1 to
# keep it local, or DJ_PORT=0 to disable it in check_config.
DJ_HOST = os.environ.get("DJ_HOST", "0.0.0.0")
DJ_PORT = _env_int("DJ_PORT", 8081)
# Optional address shown in the kiosk pairing screen, for installations where
# the Pi has more than one LAN address or is reached by hostname.
DJ_PUBLIC_URL = os.environ.get("DJ_PUBLIC_URL", "").strip().rstrip("/")
DJ_ACCESS_PAIRING_SECONDS = 5 * 60
DJ_ACCESS_CODE_SECONDS = 2 * 60
DJ_ACCESS_RESULT_SECONDS = 30
DJ_ACCESS_MAX_ATTEMPTS = 5
DJ_SESSION_IDLE_SECONDS = 12 * 60 * 60
DJ_SESSION_MAX_SECONDS = 24 * 60 * 60
DJ_ACCESS_COOKIE = "songkiosk_dj_session"
DJ_ACCESS_REQUEST_COOKIE = "songkiosk_dj_request"
DJ_MAX_AUDIO_MB = _env_int("DJ_MAX_AUDIO_MB", 200)
DJ_MAX_AUDIO_BYTES = (DJ_MAX_AUDIO_MB or 0) * 1024 * 1024
MAX_QUEUE = 8                     # most songs that can wait in the queue
PIN_PROMPT_TIMEOUT_SECONDS = 30
MAX_REQUEST_BYTES = 64 * 1024
MAX_HTTP_WORKERS = 16
HTTP_REQUEST_TIMEOUT = 10
START_RETRY_SECONDS = 10
OUTLET_POWER_CYCLE_SECONDS = 5

# Admin PIN (used to open the kiosk Menu)
MAX_PIN_TRIES = 5                 # wrong PINs allowed before a lockout
LOCKOUT_SECONDS = 30              # how long PIN entry is blocked after that
ADMIN_SESSION_SECONDS = 300       # how long one PIN unlock authorizes menu actions

# Volume control
VOLUME_MIN = 00                   # lowest volume the screen can set (percent)
VOLUME_MAX = 100                  # highest volume the screen can set (percent)
VOLUME_STEP = 5                   # size of each plus/minus tap (percent)
# Playlist tiles are configured at runtime and stored in playlist_config.json.
# A fresh install starts with an empty grid; add playlists from the Settings
# playlist manager.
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
LIGHTS_CONFIG_PATH = HERE / "lights_config.json"
SETTINGS_PATH = HERE / "settings.json"
PIN_CONFIG_PATH = HERE / "admin_pin.json"
DJ_DATA_PATH = HERE / "dj_data.json"
DJ_HTML_PATH = HERE / "dj.html"
TIME_HELPER_PATH = "/usr/local/sbin/songkiosk_time_control.py"
PIN_HASH_ITERATIONS = 300000
DJ_PLAYLIST_PREFIX = "__songkiosk_dj_"
DJ_BACKGROUND_PREFIX = DJ_PLAYLIST_PREFIX + "bg_"
DJ_PLAYBACK_START_GRACE = 4.0
DJ_PLAYBACK_END_POLLS = 2
DJ_BACKGROUND_END_SLACK = 0.5
DJ_BACKGROUND_DURATION_RETRY = 15.0
DJ_AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".oga", ".opus"}
DJ_VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".mpg", ".mpeg"}
DJ_DATA_VERSION = 1
DEFAULT_SETTINGS = {
    "max_queue": MAX_QUEUE,
    "volume_min": VOLUME_MIN,
    "volume_max": VOLUME_MAX,
    "volume_step": VOLUME_STEP,
    "idle_timeout_seconds": PIN_PROMPT_TIMEOUT_SECONDS,
    "fpp_shutdown_delay_seconds": 30,
}
settings = dict(DEFAULT_SETTINGS)
admin_pin_hash = None
playlist_items = []
lights_config = {"idle_playlist": ""}
lights_runtime = {"error": None}
lights_io_lock = threading.Lock()
retired_idle_playlist = None
TITLES = {}

lock = threading.Lock()
settings_io_lock = threading.Lock()
queue = []
latest = {"ok": False, "status": "unknown", "playlist": None, "volume": None,
          "queue_error": None}
tokens = {}          # unlock token -> (time it expires, scope)
pin_state = {"fails": 0, "locked_until": 0.0}
flags = {"paused": False}   # True while the queue is on hold

# DJ device authorization is intentionally memory-only: sessions and pairing
# requests disappear when the service stops or the kiosk reboots.
dj_access_lock = threading.RLock()
dj_access_state = {
    "sessions": {},   # DJ session token -> {ip, created_at, last_seen}
    "pairing": None,  # active approval window or a short-lived terminal result
}

# DJ mode. dj_state is persisted to dj_data.json; dj_control_lock serializes
# all FPP start/stop operations between the kiosk worker and DJ commands.
dj_lock = threading.RLock()
dj_control_lock = threading.RLock()
dj_state = {
    "version": DJ_DATA_VERSION,
    "active": False,
    "pending_stop": "",
    "playback": None,
    "playlists": [],
    "shows": [],
}
dj_runtime = {
    "enter_error": None, "last_error": None,
    "playback_started_at": 0.0, "playback_missed_polls": 0,
    "background": None, "paused": False,
}
fpp_power_operation = {
    "id": None, "action": None, "status": "idle", "message": "",
}
tuya_token = {"value": None, "expires_at": 0.0, "config_key": None}
tuya_token_lock = threading.Lock()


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
    legacy_fields = set(DEFAULT_SETTINGS) - {"fpp_shutdown_delay_seconds"}
    if set(value) == legacy_fields:
        value = dict(value)
        value["fpp_shutdown_delay_seconds"] = DEFAULT_SETTINGS["fpp_shutdown_delay_seconds"]
    if set(value) != set(DEFAULT_SETTINGS):
        raise ValueError("Settings have missing or unexpected fields.")

    integer_ranges = {
        "max_queue": (1, 50),
        "volume_min": (0, 99),
        "volume_max": (1, 100),
        "volume_step": (1, 100),
        "idle_timeout_seconds": (5, 600),
        "fpp_shutdown_delay_seconds": (5, 300),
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
            stored = json.loads(contents)
            normalized = validate_settings(stored)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError("Invalid settings at %s: %s" % (path, exc)) from exc
        if "fpp_shutdown_delay_seconds" not in stored:
            atomic_write_json(normalized, path)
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
    # A new PIN also ends every DJ device session and any pending approval.
    with dj_access_lock:
        dj_access_state["sessions"].clear()
        dj_access_state["pairing"] = None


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
        items = []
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


def validate_lights_config(value):
    if not isinstance(value, dict) or set(value) != {"idle_playlist"}:
        raise ValueError("Lights configuration must contain only idle_playlist.")
    idle_playlist = value["idle_playlist"]
    if (not isinstance(idle_playlist, str) or len(idle_playlist) > 256 or
            (idle_playlist and not idle_playlist.strip())):
        raise ValueError("idle_playlist must be a playlist name.")
    return {"idle_playlist": idle_playlist}


def write_lights_config(value, path=None):
    path = Path(path) if path is not None else Path(LIGHTS_CONFIG_PATH)
    atomic_write_json(validate_lights_config(value), path)


def apply_lights_config(value):
    global lights_config
    normalized = validate_lights_config(value)
    with lock:
        lights_config = normalized
    return dict(normalized)


def load_lights_config(path=None):
    path = Path(path) if path is not None else Path(LIGHTS_CONFIG_PATH)
    try:
        contents = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        value = {"idle_playlist": ""}
        write_lights_config(value, path)
    else:
        try:
            value = validate_lights_config(json.loads(contents))
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError("Invalid lights configuration at %s: %s" % (path, exc)) from exc
    return apply_lights_config(value)


def save_lights_config(value, path=None):
    normalized = validate_lights_config(value)
    with lights_io_lock:
        atomic_write_json(normalized, path if path is not None else LIGHTS_CONFIG_PATH)
        return apply_lights_config(normalized)


def current_idle_playlist():
    with lock:
        return lights_config["idle_playlist"]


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


def get_fpp_playlist_names(include_generated=False):
    names = parse_fpp_playlist_names(fpp_request("/api/playlists"))
    if include_generated:
        return names
    return [name for name in names if not name.startswith(DJ_PLAYLIST_PREFIX)]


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
    if not isinstance(DJ_HOST, str) or not DJ_HOST.strip():
        raise SystemExit("Set DJ_HOST to an address such as 0.0.0.0 or 127.0.0.1.")
    if DJ_PORT != 0 and (isinstance(DJ_PORT, bool) or not isinstance(DJ_PORT, int) or
                         not 1 <= DJ_PORT <= 65535 or DJ_PORT == PORT):
        raise SystemExit("Set DJ_PORT to a free port between 1 and 65535 (not %d), or 0 to disable." % PORT)
    if (isinstance(DJ_MAX_AUDIO_MB, bool) or not isinstance(DJ_MAX_AUDIO_MB, int) or
            not 1 <= DJ_MAX_AUDIO_MB <= 2048):
        raise SystemExit("Set DJ_MAX_AUDIO_MB to a whole number between 1 and 2048.")
    if DJ_PUBLIC_URL:
        parsed = urllib.parse.urlsplit(DJ_PUBLIC_URL)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or
                parsed.username is not None or parsed.password is not None or
                parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise SystemExit("Set DJ_PUBLIC_URL to a base URL such as http://192.168.1.20:8081.")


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


class FppAPIError(RuntimeError):
    pass


class DJError(RuntimeError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def fpp_api_request(method, path, payload=None, timeout=8):
    """Send a non-GET request to FPP and return its decoded JSON (or None)."""
    body = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif method in ("POST", "PUT", "PATCH"):
        body = b""
    request = urllib.request.Request(
        FPP_URL + path, data=body, headers=headers, method=method)
    try:
        with fpp_opener().open(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            error_body = exc.read().decode("utf-8", "replace")
            parsed = json.loads(error_body)
            if isinstance(parsed, dict):
                detail = parsed.get("Message") or parsed.get("message") or ""
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        raise FppAPIError(
            "FPP returned HTTP %d%s" % (exc.code, (": " + detail) if detail else "")
        ) from exc
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        raise FppAPIError("Could not reach FPP") from exc
    if not text.strip():
        return None
    try:
        result = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FppAPIError("FPP returned invalid JSON") from exc
    if isinstance(result, dict) and result.get("Status") == "Error":
        raise FppAPIError(result.get("Message") or "FPP rejected the request")
    return result


def _fpp_extract_names(result):
    if isinstance(result, dict):
        for key in ("files", "media", "sequences", "items", "data", "results"):
            if isinstance(result.get(key), list):
                result = result[key]
                break
        else:
            return []
    if not isinstance(result, list):
        raise ValueError("FPP returned an unexpected file list.")
    names = []
    seen = set()
    for item in result:
        if isinstance(item, str):
            name = item
        elif isinstance(item, dict):
            name = next((item[key] for key in ("name", "Name", "file", "filename", "label")
                         if isinstance(item.get(key), str)), None)
        else:
            name = None
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if name not in seen:
            seen.add(name)
            names.append(name)
    return names


def fpp_playlist_names_raw():
    return parse_fpp_playlist_names(fpp_request("/api/playlists"))


def fpp_list_media():
    result = json.loads(fpp_request("/api/media"))
    return sorted((name for name in _fpp_extract_names(result)
                   if "/" not in name and "\\" not in name), key=str.casefold)


def fpp_audio_names():
    return [name for name in fpp_list_media()
            if os.path.splitext(name)[1].lower() in DJ_AUDIO_EXTENSIONS]


def fpp_sequence_names():
    result = json.loads(fpp_request("/api/sequence"))
    names = []
    for name in _fpp_extract_names(result):
        if "/" in name or "\\" in name:
            continue
        if not name.lower().endswith((".fseq", ".eseq")):
            name += ".fseq"
        if name not in names:
            names.append(name)
    return sorted(names, key=str.casefold)


def fpp_write_playlist(name, entries):
    encoded = urllib.parse.quote(name, safe="")
    payload = {
        "name": name,
        "version": 3,
        "repeat": 0,
        "loopCount": 0,
        "desc": "Song Kiosk DJ generated playlist",
        "mainPlaylist": entries,
        "playlistInfo": {},
    }
    result = fpp_api_request("POST", "/api/playlist/" + encoded, payload)
    if result is not None and not isinstance(result, dict):
        raise FppAPIError("FPP returned an unexpected playlist response")


def fpp_delete_playlist(name):
    """Best-effort cleanup of a generated DJ playlist."""
    if (not isinstance(name, str) or not name.startswith(DJ_PLAYLIST_PREFIX) or
            name.startswith(DJ_BACKGROUND_PREFIX)):
        return
    try:
        fpp_api_request("DELETE", "/api/playlist/" + urllib.parse.quote(name, safe=""))
    except Exception as exc:
        print("DJ playlist cleanup error:", exc, flush=True)


def _fpp_run_command(path):
    response = fpp_request(path)
    if not isinstance(response, str) or not response.strip():
        return
    try:
        result = json.loads(response)
    except json.JSONDecodeError:
        return
    if isinstance(result, dict) and result.get("Status") == "Error":
        raise FppAPIError(result.get("Message") or "FPP rejected the command.")


def fpp_play_background_media(name):
    """Play one media file through FPP's background Play Media command."""
    if (not isinstance(name, str) or not name or len(name) > 255 or
            "/" in name or "\\" in name):
        raise ValueError("Choose a valid media file.")
    _fpp_run_command(
        "/api/command/Play%20Media/" + urllib.parse.quote(name, safe="") + "/1/0")


def fpp_stop_background_media():
    """Stop command-started media without interrupting any running playlist."""
    _fpp_run_command("/api/command/Stop%20All%20Media")


def fpp_media_duration(name):
    """Ask FPP for the duration of a media file in seconds."""
    path = "/api/media/" + urllib.parse.quote(name, safe="") + "/duration"
    result = json.loads(fpp_request(path))
    if not isinstance(result, dict) or not result:
        raise ValueError("FPP returned an unexpected media duration.")
    info = result.get(name)
    if not isinstance(info, dict):
        if len(result) == 1:
            info = next(iter(result.values()))
        else:
            info = None
    if not isinstance(info, dict):
        raise ValueError("FPP returned an unexpected media duration.")
    duration = to_float(info.get("duration"))
    if duration is None or duration <= 0:
        raise ValueError("FPP returned an invalid media duration.")
    return duration


def sanitize_audio_filename(raw_name):
    if not isinstance(raw_name, str) or len(raw_name) > 300:
        raise ValueError("Choose a valid audio filename.")
    name = raw_name.strip().replace("\\", "/").rsplit("/", 1)[-1]
    stem, extension = os.path.splitext(name)
    extension = extension.lower()
    if extension not in DJ_AUDIO_EXTENSIONS:
        raise ValueError("Unsupported audio file type. Use MP3, M4A, AAC, FLAC, WAV, OGG or OPUS.")
    clean = re.sub(r"[^A-Za-z0-9 ._()&'+-]", "_", stem)
    clean = re.sub(r"\s+", " ", clean).strip(" .")[:160].rstrip(" .")
    if not clean:
        clean = "audio"
    return clean + extension


def fpp_upload_audio(file_path, filename):
    """Stream a prepared audio file to FPP's music media directory."""
    endpoint = urllib.parse.urlsplit(FPP_URL)
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname:
        raise FppAPIError("FPP_URL is not a valid HTTP address")
    path = endpoint.path.rstrip("/") + "/api/file/music/" + urllib.parse.quote(filename, safe="")
    credentials = base64.b64encode(
        (str(FPP_USERNAME or "") + ":" + str(FPP_PASSWORD or "")).encode("utf-8")
    ).decode("ascii")
    size = os.path.getsize(file_path)
    connection_class = (
        http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection)
    connection = connection_class(endpoint.hostname, endpoint.port, timeout=120)
    try:
        connection.putrequest("POST", path)
        connection.putheader("Authorization", "Basic " + credentials)
        connection.putheader("Content-Type", "application/octet-stream")
        connection.putheader("Content-Length", str(size))
        connection.endheaders()
        with open(file_path, "rb") as audio_file:
            while True:
                chunk = audio_file.read(64 * 1024)
                if not chunk:
                    break
                connection.send(chunk)
        response = connection.getresponse()
        body = response.read().decode("utf-8", "replace")
    except (OSError, http.client.HTTPException, TimeoutError) as exc:
        raise FppAPIError("Could not upload the audio file to FPP") from exc
    finally:
        connection.close()
    if response.status < 200 or response.status >= 300:
        detail = ""
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                detail = parsed.get("error") or parsed.get("Message") or parsed.get("status") or ""
                if str(detail).lower() == "ok":
                    detail = ""
        except (json.JSONDecodeError, TypeError):
            pass
        raise FppAPIError("FPP rejected the upload (HTTP %d%s)" % (
            response.status, (": " + str(detail)) if detail else ""))
    if body.strip():
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError as exc:
            raise FppAPIError("FPP returned an invalid upload response") from exc
        if (not isinstance(parsed, dict) or
                str(parsed.get("status", "")).lower() != "ok"):
            raise FppAPIError("FPP did not accept the audio upload")


def default_dj_state():
    return {
        "version": DJ_DATA_VERSION,
        "active": False,
        "pending_stop": "",
        "playback": None,
        "playlists": [],
        "shows": [],
    }


def validate_dj_data(value):
    if not isinstance(value, dict) or set(value) != {
            "version", "active", "pending_stop", "playback", "playlists", "shows"}:
        raise ValueError("Unexpected fields.")
    if value["version"] != DJ_DATA_VERSION or isinstance(value["version"], bool):
        raise ValueError("Unsupported version.")
    if not isinstance(value["active"], bool):
        raise ValueError("active must be true or false.")
    pending_stop = value["pending_stop"]
    if (not isinstance(pending_stop, str) or len(pending_stop) > 200 or
            (pending_stop and not pending_stop.startswith(DJ_PLAYLIST_PREFIX))):
        raise ValueError("pending_stop is invalid.")

    def valid_name(name):
        return (isinstance(name, str) and name == name.strip() and
                1 <= len(name) <= 80 and not any(ord(char) < 32 for char in name))

    if not isinstance(value["playlists"], list) or len(value["playlists"]) > 100:
        raise ValueError("playlists must be a list.")
    playlists = []
    playlist_ids = set()
    playlist_names = set()
    for item in value["playlists"]:
        if not isinstance(item, dict) or set(item) != {"id", "name", "tracks", "repeat"}:
            raise ValueError("Each playlist must contain id, name, tracks and repeat.")
        item_id = item["id"]
        if not isinstance(item_id, str) or not re.fullmatch(r"[a-z0-9]{1,32}", item_id):
            raise ValueError("Playlist id is invalid.")
        if item_id in playlist_ids:
            raise ValueError("Playlist ids must be unique.")
        playlist_ids.add(item_id)
        if not valid_name(item["name"]) or item["name"].casefold() in playlist_names:
            raise ValueError("Playlist names must be unique and valid.")
        playlist_names.add(item["name"].casefold())
        tracks = item["tracks"]
        if not isinstance(tracks, list) or not 0 <= len(tracks) <= 200:
            raise ValueError("Playlist tracks must be a list.")
        seen_tracks = set()
        cleaned_tracks = []
        for track in tracks:
            if (not isinstance(track, str) or not track or len(track) > 255 or
                    "/" in track or "\\" in track or track in seen_tracks):
                raise ValueError("Playlist tracks are invalid.")
            seen_tracks.add(track)
            cleaned_tracks.append(track)
        if not isinstance(item["repeat"], bool):
            raise ValueError("Playlist repeat must be true or false.")
        playlists.append({"id": item_id, "name": item["name"],
                          "tracks": cleaned_tracks, "repeat": item["repeat"]})

    if not isinstance(value["shows"], list) or len(value["shows"]) > 100:
        raise ValueError("shows must be a list.")
    shows = []
    show_ids = set()
    show_names = set()
    for item in value["shows"]:
        if not isinstance(item, dict) or set(item) != {"id", "name", "steps", "repeat"}:
            raise ValueError("Each show must contain id, name, steps and repeat.")
        item_id = item["id"]
        if not isinstance(item_id, str) or not re.fullmatch(r"[a-z0-9]{1,32}", item_id):
            raise ValueError("Show id is invalid.")
        if item_id in show_ids:
            raise ValueError("Show ids must be unique.")
        show_ids.add(item_id)
        if not valid_name(item["name"]) or item["name"].casefold() in show_names:
            raise ValueError("Show names must be unique and valid.")
        show_names.add(item["name"].casefold())
        steps = item["steps"]
        if not isinstance(steps, list) or not 0 <= len(steps) <= 100:
            raise ValueError("Show steps must be a list.")
        cleaned_steps = []
        for step in steps:
            if not isinstance(step, dict) or set(step) != {"sequence", "repeats"}:
                raise ValueError("Show steps are invalid.")
            sequence = step["sequence"]
            repeats = step["repeats"]
            if (not isinstance(sequence, str) or not sequence or len(sequence) > 255 or
                    "/" in sequence or "\\" in sequence):
                raise ValueError("Show sequence names are invalid.")
            if isinstance(repeats, bool) or not isinstance(repeats, int) or not 1 <= repeats <= 20:
                raise ValueError("Show step repeats must be between 1 and 20.")
            cleaned_steps.append({"sequence": sequence, "repeats": repeats})
        if not isinstance(item["repeat"], bool):
            raise ValueError("Show repeat must be true or false.")
        shows.append({"id": item_id, "name": item["name"],
                      "steps": cleaned_steps, "repeat": item["repeat"]})

    playback = value["playback"]
    cleaned_playback = None
    if playback is not None:
        if not isinstance(playback, dict) or set(playback) != {
                "kind", "source_id", "title", "fpp_playlist", "entries", "run_order", "repeat"}:
            raise ValueError("Saved playback is invalid.")
        if playback["kind"] not in ("audio", "show", "sequence"):
            raise ValueError("Saved playback kind is invalid.")
        source_id = playback["source_id"]
        if source_id is not None and (not isinstance(source_id, str) or len(source_id) > 32):
            raise ValueError("Saved playback source is invalid.")
        if (not isinstance(playback["title"], str) or not playback["title"] or
                len(playback["title"]) > 255):
            raise ValueError("Saved playback title is invalid.")
        fpp_playlist = playback["fpp_playlist"]
        if (not isinstance(fpp_playlist, str) or len(fpp_playlist) > 200 or
                not fpp_playlist.startswith(DJ_PLAYLIST_PREFIX)):
            raise ValueError("Saved playback playlist is invalid.")
        entries = playback["entries"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= 200:
            raise ValueError("Saved playback entries are invalid.")
        cleaned_entries = []
        for entry in entries:
            if (not isinstance(entry, dict) or
                    entry.get("type") not in ("media", "sequence") or
                    not isinstance(entry.get("name"), str) or not entry["name"] or
                    len(entry["name"]) > 255 or "/" in entry["name"] or "\\" in entry["name"] or
                    not isinstance(entry.get("label"), str) or not entry["label"] or
                    len(entry["label"]) > 255):
                raise ValueError("Saved playback entries are invalid.")
            allowed_keys = {"type", "name", "label"}
            if entry["type"] == "sequence":
                allowed_keys.add("media")
            if not {"type", "name", "label"}.issubset(entry) or set(entry) - allowed_keys:
                raise ValueError("Saved playback entries are invalid.")
            cleaned = {"type": entry["type"], "name": entry["name"],
                       "label": entry["label"]}
            if "media" in entry:
                media = entry["media"]
                if (not isinstance(media, str) or not media or len(media) > 255 or
                        "/" in media or "\\" in media):
                    raise ValueError("Saved playback entries are invalid.")
                cleaned["media"] = media
            cleaned_entries.append(cleaned)
        run_order = playback["run_order"]
        if (not isinstance(run_order, list) or not 1 <= len(run_order) <= len(cleaned_entries) or
                any(isinstance(index, bool) or not isinstance(index, int) or
                    index < 0 or index >= len(cleaned_entries) for index in run_order) or
                len(set(run_order)) != len(run_order)):
            raise ValueError("Saved playback order is invalid.")
        if not isinstance(playback["repeat"], bool):
            raise ValueError("Saved playback repeat must be true or false.")
        cleaned_playback = {
            "kind": playback["kind"], "source_id": source_id, "title": playback["title"],
            "fpp_playlist": fpp_playlist, "entries": cleaned_entries,
            "run_order": list(run_order), "repeat": playback["repeat"],
        }

    return {
        "version": DJ_DATA_VERSION,
        "active": value["active"],
        "pending_stop": pending_stop,
        "playback": cleaned_playback,
        "playlists": playlists,
        "shows": shows,
    }


def load_dj_data(path=None):
    global dj_state
    path = Path(path) if path is not None else Path(DJ_DATA_PATH)
    try:
        contents = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        value = default_dj_state()
        _dj_write_file(value, path)
    else:
        try:
            raw = json.loads(contents)
            raw = dict(raw, version=raw.get("version", DJ_DATA_VERSION)) if isinstance(raw, dict) else raw
            value = validate_dj_data(raw)
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            raise ValueError("Invalid DJ configuration at %s: %s" % (path, exc)) from exc
    with dj_lock:
        dj_state = value
        dj_runtime.update(
            enter_error=None, last_error=None,
            playback_started_at=0.0, playback_missed_polls=0, background=None,
            paused=False)
    return copy.deepcopy(value)


def _dj_write_file(value, path=None):
    atomic_write_json(validate_dj_data(value), path if path is not None else DJ_DATA_PATH)


def _dj_persist_locked():
    _dj_write_file(dj_state)


def _dj_save_locked():
    """Persist dj_state; callers hold dj_lock."""
    try:
        _dj_persist_locked()
    except OSError as exc:
        print("DJ configuration save error:", exc, flush=True)
        raise DJError("Could not save DJ settings on the kiosk Pi", 500) from exc


class TuyaAPIError(RuntimeError):
    pass


def tuya_configuration():
    required = {
        "TUYA_API_URL": TUYA_API_URL,
        "TUYA_ACCESS_ID": TUYA_ACCESS_ID,
        "TUYA_ACCESS_SECRET": TUYA_ACCESS_SECRET,
        "TUYA_DEVICE_ID": TUYA_DEVICE_ID,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise TuyaAPIError(
            "Configure " + ", ".join(missing) + " in /etc/songkiosk.env")

    try:
        endpoint = urllib.parse.urlsplit(TUYA_API_URL)
        endpoint_port = endpoint.port
    except ValueError as exc:
        raise TuyaAPIError("TUYA_API_URL is invalid") from exc
    if (endpoint.scheme != "https" or endpoint.hostname not in {
            "openapi.tuyaus.com", "openapi.tuyaeu.com",
            "openapi.tuyacn.com", "openapi.tuyain.com"} or
            endpoint_port is not None or endpoint.path or endpoint.query or endpoint.fragment or
            endpoint.username or endpoint.password):
        raise TuyaAPIError("TUYA_API_URL must be a supported Tuya HTTPS regional endpoint")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", TUYA_DEVICE_ID):
        raise TuyaAPIError("TUYA_DEVICE_ID has an invalid format")
    if TUYA_SWITCH_CODE and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", TUYA_SWITCH_CODE):
        raise TuyaAPIError("TUYA_SWITCH_CODE has an invalid format")

    return endpoint, (
        TUYA_API_URL, TUYA_ACCESS_ID,
        hashlib.sha256(TUYA_ACCESS_SECRET.encode("utf-8")).hexdigest(),
    )


def tuya_signed_request(method, path, params, body, access_token):
    endpoint, _ = tuya_configuration()
    query = urllib.parse.urlencode(sorted((params or {}).items()))
    request_path = path + (("?" + query) if query else "")
    body_bytes = b""
    if body:
        body_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")
    content_hash = hashlib.sha256(body_bytes).hexdigest()
    timestamp = str(int(time.time() * 1000))
    string_to_sign = method + "\n" + content_hash + "\n\n" + request_path
    sign_source = TUYA_ACCESS_ID + access_token + timestamp + string_to_sign
    signature = hmac.new(
        TUYA_ACCESS_SECRET.encode("utf-8"),
        sign_source.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().upper()
    headers = {
        "client_id": TUYA_ACCESS_ID,
        "sign": signature,
        "sign_method": "HMAC-SHA256",
        "t": timestamp,
        "Content-Type": "application/json",
    }
    if access_token:
        headers["access_token"] = access_token
    request = urllib.request.Request(
        TUYA_API_URL + request_path,
        data=body_bytes if body is not None else None,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            response_body = response.read()
    except urllib.error.HTTPError as exc:
        raise TuyaAPIError("Tuya API returned HTTP %d" % exc.code) from exc
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        raise TuyaAPIError("Could not reach the Tuya cloud API") from exc

    try:
        result = json.loads(response_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TuyaAPIError("Tuya API returned invalid JSON") from exc
    if not isinstance(result, dict) or result.get("success") is not True:
        code = result.get("code") if isinstance(result, dict) else None
        message = result.get("msg") if isinstance(result, dict) else None
        details = []
        if code is not None:
            details.append("code %s" % code)
        if isinstance(message, str) and message:
            details.append(message)
        suffix = " (%s)" % "; ".join(details) if details else ""
        if path == "/v1.0/token":
            request_name = "token request"
        elif path.endswith("/shadow/properties/issue"):
            request_name = "device command"
        elif path.endswith("/shadow/properties"):
            request_name = "device properties request"
        elif path.endswith("/shadow/actions"):
            request_name = "device command"
        elif path.endswith("/status"):
            request_name = "device status request"
        elif path.endswith("/commands"):
            request_name = "device command"
        elif path.startswith("/v2.0/cloud/thing/"):
            request_name = "device details request"
        else:
            request_name = "API request"
        raise TuyaAPIError("Tuya %s failed%s" % (request_name, suffix))
    return result


def tuya_access_token(config_key):
    with tuya_token_lock:
        if (tuya_token["value"] and tuya_token["config_key"] == config_key and
                tuya_token["expires_at"] > time.monotonic()):
            return tuya_token["value"]
        response = tuya_signed_request(
            "GET", "/v1.0/token", {"grant_type": 1}, None, "")
        result = response.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("access_token"), str):
            raise TuyaAPIError("Tuya API returned an invalid access token")
        expires_in = result.get("expire_time", result.get("expire", 7200))
        if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)):
            raise TuyaAPIError("Tuya API returned an invalid token lifetime")
        tuya_token.update(
            value=result["access_token"],
            config_key=config_key,
            expires_at=time.monotonic() + max(1, expires_in - 60),
        )
        return tuya_token["value"]


def tuya_api_request(method, path, params=None, body=None):
    _, config_key = tuya_configuration()
    token = tuya_access_token(config_key)
    return tuya_signed_request(method, path, params, body, token)


def tuya_device_status():
    device_path = "/v2.0/cloud/thing/" + urllib.parse.quote(TUYA_DEVICE_ID, safe="")
    device_response = tuya_api_request("GET", device_path)
    device = device_response.get("result")
    online = None
    if isinstance(device, dict):
        online = device.get("online")
        if not isinstance(online, bool):
            online = device.get("is_online")
    if not isinstance(online, bool):
        raise TuyaAPIError("Tuya did not return the outlet's online status")
    if not online:
        raise TuyaAPIError("Tuya reports the smart outlet offline")

    status_response = tuya_api_request(
        "GET", device_path + "/shadow/properties")
    status_result = status_response.get("result")
    if isinstance(status_result, dict):
        status_items = status_result.get("properties")
    else:
        status_items = status_result
    if not isinstance(status_items, list):
        raise TuyaAPIError("Tuya returned invalid outlet status data")
    if TUYA_SWITCH_CODE:
        switches = [
            item for item in status_items
            if isinstance(item, dict) and item.get("code") == TUYA_SWITCH_CODE
        ]
    else:
        switches = [
            item for item in status_items
            if isinstance(item, dict) and
            isinstance(item.get("code"), str) and
            item["code"].startswith("switch") and
            isinstance(item.get("value"), (bool, str, int))
        ]
        switches = [
            item for item in switches
            if item.get("value") in (True, False, 0, 1, "true", "false", "0", "1")
        ]
    if len(switches) != 1:
        raise TuyaAPIError(
            "Could not identify one outlet switch data point; set TUYA_SWITCH_CODE")
    switch = switches[0]
    value = switch.get("value")
    if value in (True, 1, "true", "1"):
        is_on = True
    elif value in (False, 0, "false", "0"):
        is_on = False
    else:
        is_on = None
    return {"online": True, "switch_code": switch["code"], "is_on": is_on}


def set_tuya_outlet(is_on, switch_code):
    path = "/v2.0/cloud/thing/" + urllib.parse.quote(
        TUYA_DEVICE_ID, safe="") + "/shadow/properties/issue"
    tuya_api_request("POST", path, body={
        "properties": json.dumps({switch_code: bool(is_on)}, separators=(",", ":")),
    })


def fpp_system_power(action):
    paths = {
        "reboot": "/api/system/reboot",
        "shutdown": "/api/system/shutdown",
    }
    path = paths.get(action)
    if path is None:
        raise ValueError("Unsupported FPP system power action")
    request = urllib.request.Request(
        FPP_URL + path,
        data=b"",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with fpp_opener().open(request, timeout=8) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError:
        raise
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Could not reach FPP") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("FPP returned an invalid power response") from exc
    if not isinstance(result, dict) or result.get("status") != "OK":
        raise ValueError("FPP did not accept the power action")
    return result


def update_fpp_power_operation(operation_id, status, message):
    with lock:
        if fpp_power_operation["id"] == operation_id:
            fpp_power_operation.update(status=status, message=message)


def run_fpp_power_sequence(operation_id, action, delay, switch_code):
    try:
        time.sleep(delay)
        set_tuya_outlet(False, switch_code)
        if action == "power_cycle":
            update_fpp_power_operation(
                operation_id, "waiting_to_power_on", "Outlet is off; restoring power shortly")
            time.sleep(OUTLET_POWER_CYCLE_SECONDS)
            set_tuya_outlet(True, switch_code)
            message = "FPP power cycle complete"
        else:
            message = "FPP is shut down and the outlet is off"
        update_fpp_power_operation(operation_id, "complete", message)
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        print("FPP power sequence error:", exc, flush=True)
        if action == "power_cycle":
            try:
                set_tuya_outlet(True, switch_code)
            except (OSError, RuntimeError, TimeoutError, ValueError) as restore_exc:
                print("FPP outlet restore error:", restore_exc, flush=True)
                message = (
                    "Outlet control failed after FPP shutdown; automatic power restore "
                    "also failed. Use Turn FPP Outlet On after checking Tuya.")
            else:
                message = (
                    "Outlet power cycle failed after FPP shutdown; a power-on command "
                    "was sent. Check the outlet status.")
        else:
            message = (
                "FPP shutdown was accepted, but outlet control failed: %s" % exc)
        update_fpp_power_operation(
            operation_id, "failed", message)


def schedule_fpp_power_sequence(operation_id, action, delay, switch_code):
    worker = threading.Thread(
        target=run_fpp_power_sequence,
        args=(operation_id, action, delay, switch_code),
        daemon=True,
    )
    worker.start()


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


def fpp_pause_playlist():
    """Pause FPP's current playlist, keeping its item and position."""
    _fpp_run_command("/api/command/Pause%20Playlist")


def fpp_resume_playlist():
    """Resume FPP's paused playlist from the item and position it kept."""
    _fpp_run_command("/api/command/Resume%20Playlist")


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


def start_idle_playlist():
    """Try to start the configured idle playlist with repeat mode once."""
    name = current_idle_playlist()
    if not name:
        return False, False
    try:
        start_fpp_playlist(name, "repeat_playlist")
    except Exception as exc:
        with lock:
            lights_runtime["error"] = (
                "Could not start the idle playlist %s; it will retry." % name)
        print("Idle lights start error:", exc, flush=True)
        return True, False
    with lock:
        lights_runtime["error"] = None
    print("Started idle lights:", name, flush=True)
    return True, True


def retire_idle_playlist(name):
    """Stop an old idle playlist after the configuration changes."""
    if not name:
        return
    global retired_idle_playlist
    with lock:
        retired_idle_playlist = name


def clear_retired_idle_playlist(name):
    global retired_idle_playlist
    with lock:
        if retired_idle_playlist == name:
            retired_idle_playlist = None


# ----- DJ mode -----------------------------------------------------------------

def strip_audio_extension(name):
    return os.path.splitext(name)[0] or name


def strip_sequence_extension(name):
    base = os.path.basename(name)
    for extension in (".fseq", ".eseq"):
        if base.lower().endswith(extension):
            return base[:-len(extension)]
    return base


def _dj_playback_is_background(playback):
    return bool(
        isinstance(playback, dict) and
        isinstance(playback.get("fpp_playlist"), str) and
        playback["fpp_playlist"].startswith(DJ_BACKGROUND_PREFIX))


def _dj_is_background_token(name):
    return isinstance(name, str) and name.startswith(DJ_BACKGROUND_PREFIX)


def _dj_media_base_name(name):
    return os.path.splitext(name)[0]


def _dj_clean_media_name(name):
    return re.sub(r"[^A-Za-z0-9_ \t\n\x0b\f\r\-~,;\[\]().]", "", name)


def _dj_sequence_media_name(sequence, mf, audio_names):
    """Pick the audio file linked to a sequence the way FPP does.

    The sequence's mf (media filename) header is preferred, then a file with
    the same base name as the sequence. FPP compares names case-sensitively.
    """
    mf_leaf = ""
    if isinstance(mf, str):
        mf_leaf = mf.replace("\\", "/").rsplit("/", 1)[-1]
    bases = []
    if mf_leaf:
        clean = _dj_clean_media_name(mf_leaf)
        if mf_leaf in audio_names:
            return mf_leaf
        if clean and clean in audio_names:
            return clean
        bases.extend((_dj_media_base_name(mf_leaf),
                      _dj_media_base_name(clean)))
    bases.append(_dj_media_base_name(sequence))
    seen_bases = set()
    for base in bases:
        if not base or base in seen_bases:
            continue
        seen_bases.add(base)
        found = [
            name for name in audio_names
            if (_dj_media_base_name(name) == base and
                os.path.splitext(name)[1].lower() in DJ_AUDIO_EXTENSIONS)
        ]
        if found:
            found.sort(key=lambda name: (
                0 if os.path.splitext(name)[1].lower() == ".mp3" else 1,
                name))
            return found[0]
    return None


def dj_resolve_sequence_audio(sequences):
    """Map each unique sequence name to its linked audio file, if any."""
    unique = []
    for sequence in sequences:
        if sequence and sequence not in unique:
            unique.append(sequence)
    if not unique:
        return {}
    try:
        audio_names = fpp_audio_names()
    except (OSError, ValueError, TimeoutError, FppAPIError, urllib.error.URLError) as exc:
        print("DJ linked audio list error:", exc, flush=True)
        return {sequence: None for sequence in unique}
    if not audio_names:
        return {sequence: None for sequence in unique}
    linked = {}
    for sequence in unique:
        mf = ""
        meta_path = "/api/sequence/" + urllib.parse.quote(sequence, safe="") + "/meta"
        try:
            meta = json.loads(fpp_request(meta_path))
        except (OSError, ValueError, TimeoutError, FppAPIError,
                urllib.error.URLError):
            meta = None
        if isinstance(meta, dict):
            headers = meta.get("variableHeaders")
            if isinstance(headers, dict) and isinstance(headers.get("mf"), str):
                mf = headers["mf"]
        linked[sequence] = _dj_sequence_media_name(sequence, mf, audio_names)
    return linked


def dj_mode_active():
    with dj_lock:
        return dj_state["active"]


def _dj_require_active():
    with dj_lock:
        if not dj_state["active"]:
            raise DJError("Enable DJ Mode before controlling playback.", 423)


def _dj_fpp_call(function, message):
    try:
        return function()
    except (OSError, ValueError, TimeoutError, FppAPIError, urllib.error.URLError) as exc:
        print("DJ FPP error:", exc, flush=True)
        raise DJError(message, 502) from exc


def dj_library():
    fpp_errors = []
    try:
        sequences = fpp_sequence_names()
    except (OSError, ValueError, TimeoutError, FppAPIError, urllib.error.URLError) as exc:
        print("DJ sequence list error:", exc, flush=True)
        sequences = []
        fpp_errors.append("Could not load sequences from FPP")
    media = []
    try:
        media = fpp_list_media()
    except (OSError, ValueError, TimeoutError, FppAPIError, urllib.error.URLError) as exc:
        print("DJ media list error:", exc, flush=True)
        media = []
        fpp_errors.append("Could not load audio files from FPP")
    audio = [name for name in media
             if os.path.splitext(name)[1].lower() in DJ_AUDIO_EXTENSIONS]
    with dj_lock:
        playlists = copy.deepcopy(dj_state["playlists"])
        shows = copy.deepcopy(dj_state["shows"])
    return {
        "sequences": [{"name": name, "label": strip_sequence_extension(name)}
                      for name in sequences],
        "audio": [{"name": name, "label": strip_audio_extension(name)} for name in audio],
        "playlists": playlists,
        "shows": shows,
        "fpp_error": "; ".join(fpp_errors) if fpp_errors else None,
    }


def dj_playback_view(playback, status, background=None, paused=False):
    view = {"playback": None, "transport": {
        "playing": False, "paused": False, "current_index": None,
        "has_previous": False, "has_next": False,
        "seconds_elapsed": None, "seconds_remaining": None,
    }}
    if not playback:
        return view
    view["playback"] = {
        "kind": playback["kind"],
        "source_id": playback["source_id"],
        "title": playback["title"],
        "repeat": playback["repeat"],
        "entries": copy.deepcopy(playback["entries"]),
    }
    name = status.get("status")
    is_paused = bool(paused or name == "paused")
    run_order = playback["run_order"]
    if _dj_playback_is_background(playback):
        if name in (None, "unknown", "unreachable"):
            return view
        background = background if isinstance(background, dict) else {}
        position = background.get("position", 0)
        if (isinstance(position, bool) or not isinstance(position, int) or
                not 0 <= position < len(run_order)):
            position = 0
        elapsed = background.get("elapsed")
        remaining = background.get("remaining")
        duration = background.get("duration")
        started_at = background.get("started_at")
        if (isinstance(elapsed, bool) or not isinstance(elapsed, (int, float))) and \
                isinstance(started_at, (int, float)) and not isinstance(started_at, bool):
            elapsed = max(0.0, time.monotonic() - started_at)
        elif isinstance(elapsed, bool):
            elapsed = None
        if (isinstance(remaining, bool) or not isinstance(remaining, (int, float))) and \
                isinstance(elapsed, (int, float)) and \
                isinstance(duration, (int, float)) and not isinstance(duration, bool):
            remaining = max(0.0, duration - elapsed)
        elif isinstance(remaining, bool):
            remaining = None
        transport = view["transport"]
        transport.update(
            playing=not is_paused,
            paused=is_paused,
            current_index=run_order[position],
            has_previous=bool(position > 0 or playback["repeat"]),
            has_next=bool(position + 1 < len(run_order) or playback["repeat"]),
            seconds_elapsed=elapsed,
            seconds_remaining=remaining,
        )
        return view
    if status.get("playlist") != playback["fpp_playlist"] or name in (
            None, "idle", "unknown", "unreachable"):
        return view
    entries = playback["entries"]
    fpp_index = status.get("playlist_index")
    if isinstance(fpp_index, bool) or not isinstance(fpp_index, int):
        fpp_index = 0
    if fpp_index < 0 or fpp_index >= len(run_order):
        fpp_index = 0
    current_index = run_order[fpp_index]
    transport = view["transport"]
    transport.update(
        playing=not is_paused,
        paused=is_paused,
        current_index=current_index,
        has_previous=bool(fpp_index > 0 or playback["repeat"]),
        has_next=bool(fpp_index + 1 < len(run_order) or playback["repeat"]),
        seconds_elapsed=status.get("seconds_elapsed"),
        seconds_remaining=status.get("seconds_remaining"),
    )
    return view


def dj_public_state():
    with dj_lock:
        active = dj_state["active"]
        playback = copy.deepcopy(dj_state["playback"])
        background = copy.deepcopy(dj_runtime.get("background"))
        dj_paused = bool(dj_runtime.get("paused"))
        enter_error = dj_runtime["enter_error"] if active else None
    with lock:
        status = dict(latest)
        queue_count = len(queue)
        paused = flags["paused"]
    view = dj_playback_view(playback, status, background, paused=dj_paused)
    return {
        "ok": True,
        "dj_mode": active,
        "fpp_ok": bool(status.get("ok")),
        "fpp_status": status.get("status") or "unknown",
        "volume": status.get("volume"),
        "volume_min": VOLUME_MIN,
        "volume_max": VOLUME_MAX,
        "volume_step": VOLUME_STEP,
        "kiosk_queue_count": queue_count,
        "kiosk_paused": paused,
        "enter_error": enter_error,
        "playback": view["playback"],
        "transport": view["transport"],
    }


def _validate_dj_name(value):
    if not isinstance(value, str):
        raise DJError("Enter a name.", 400)
    name = value.strip()
    if not name or len(name) > 80 or any(ord(char) < 32 for char in name):
        raise DJError("Names must be 1 to 80 characters.", 400)
    return name


def _dj_audio_existence(tracks):
    try:
        available = set(fpp_audio_names())
    except (OSError, ValueError, TimeoutError, FppAPIError, urllib.error.URLError) as exc:
        print("DJ audio validation error:", exc, flush=True)
        raise DJError("Could not verify audio files with FPP.", 502) from exc
    missing = [track for track in tracks if track not in available]
    if missing:
        raise DJError("No longer available on FPP: " + ", ".join(missing[:3]) +
                      ("..." if len(missing) > 3 else ""), 400)


def _dj_sequence_existence(sequences):
    try:
        available = set(fpp_sequence_names())
    except (OSError, ValueError, TimeoutError, FppAPIError, urllib.error.URLError) as exc:
        print("DJ sequence validation error:", exc, flush=True)
        raise DJError("Could not verify sequences with FPP.", 502) from exc
    missing = [sequence for sequence in sequences if sequence not in available]
    if missing:
        raise DJError("No longer available on FPP: " +
                      ", ".join(strip_sequence_extension(name) for name in missing[:3]) +
                      ("..." if len(missing) > 3 else ""), 400)


def _dj_id(payload, kind):
    item_id = payload.get("id")
    if item_id in (None, ""):
        return secrets.token_hex(6)
    if not isinstance(item_id, str) or not re.fullmatch(r"[a-z0-9]{1,32}", item_id):
        raise DJError("Invalid %s id." % kind, 400)
    return item_id


def _dj_check_duplicate_name(items, name, current_id):
    if any(item["name"].casefold() == name.casefold() and item["id"] != current_id
           for item in items):
        raise DJError("A saved item already uses that name.", 409)


def dj_save_playlist(payload):
    item_id = _dj_id(payload, "playlist")
    name = _validate_dj_name(payload.get("name"))
    tracks = payload.get("tracks")
    if not isinstance(tracks, list) or not 1 <= len(tracks) <= 200:
        raise DJError("Add at least one track and keep the playlist under 200 tracks.", 400)
    cleaned = []
    for track in tracks:
        if (not isinstance(track, str) or not track or len(track) > 255 or
                "/" in track or "\\" in track):
            raise DJError("One of the tracks is invalid.", 400)
        if track in cleaned:
            raise DJError("Each track can appear only once in a playlist.", 400)
        cleaned.append(track)
    repeat = payload.get("repeat", False)
    if not isinstance(repeat, bool):
        raise DJError("Repeat must be true or false.", 400)
    _dj_audio_existence(cleaned)
    with dj_lock:
        existing = next((item for item in dj_state["playlists"]
                         if item["id"] == item_id), None)
        _dj_check_duplicate_name(dj_state["playlists"], name, item_id)
        previous = copy.deepcopy(dj_state)
        item = {"id": item_id, "name": name, "tracks": cleaned, "repeat": repeat}
        if existing is None:
            dj_state["playlists"].append(item)
        else:
            existing.update(item)
        try:
            _dj_save_locked()
        except DJError:
            dj_state.clear()
            dj_state.update(previous)
            raise
        return copy.deepcopy(item)


def dj_delete_playlist(payload):
    item_id = payload.get("id")
    if not isinstance(item_id, str):
        raise DJError("Choose a playlist to delete.", 400)
    with dj_playback_command_lock():
        with dj_lock:
            item = next((entry for entry in dj_state["playlists"]
                         if entry["id"] == item_id), None)
            if item is None:
                raise DJError("That playlist no longer exists.", 404)
            playback = dj_state["playback"]
            if playback and playback.get("source_id") == item_id:
                raise DJError("Stop this playlist before deleting it.", 409)
            previous = copy.deepcopy(dj_state)
            dj_state["playlists"].remove(item)
            try:
                _dj_save_locked()
            except DJError:
                dj_state.clear()
                dj_state.update(previous)
                raise
            return copy.deepcopy(item)


class dj_playback_command_lock:
    """Context manager for DJ library edits that must not race playback."""

    def __enter__(self):
        dj_control_lock.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        dj_control_lock.release()
        return False


def dj_save_show(payload):
    item_id = _dj_id(payload, "show")
    name = _validate_dj_name(payload.get("name"))
    raw_steps = payload.get("steps")
    if not isinstance(raw_steps, list) or not 1 <= len(raw_steps) <= 100:
        raise DJError("Add at least one sequence and keep the show under 100 steps.", 400)
    steps = []
    for raw_step in raw_steps:
        if not isinstance(raw_step, dict):
            raise DJError("Each show step needs a sequence and repeat count.", 400)
        sequence = raw_step.get("sequence")
        repeats = raw_step.get("repeats", 1)
        if (not isinstance(sequence, str) or not sequence or len(sequence) > 255 or
                "/" in sequence or "\\" in sequence):
            raise DJError("Choose a valid sequence for each step.", 400)
        if isinstance(repeats, bool) or not isinstance(repeats, int) or not 1 <= repeats <= 20:
            raise DJError("Step repeat counts must be between 1 and 20.", 400)
        steps.append({"sequence": sequence, "repeats": repeats})
    repeat = payload.get("repeat", False)
    if not isinstance(repeat, bool):
        raise DJError("Repeat must be true or false.", 400)
    _dj_sequence_existence([step["sequence"] for step in steps])
    with dj_lock:
        existing = next((item for item in dj_state["shows"] if item["id"] == item_id), None)
        _dj_check_duplicate_name(dj_state["shows"], name, item_id)
        previous = copy.deepcopy(dj_state)
        item = {"id": item_id, "name": name, "steps": steps, "repeat": repeat}
        if existing is None:
            dj_state["shows"].append(item)
        else:
            existing.update(item)
        try:
            _dj_save_locked()
        except DJError:
            dj_state.clear()
            dj_state.update(previous)
            raise
        return copy.deepcopy(item)


def dj_delete_show(payload):
    item_id = payload.get("id")
    if not isinstance(item_id, str):
        raise DJError("Choose a show to delete.", 400)
    with dj_control_lock:
        with dj_lock:
            item = next((entry for entry in dj_state["shows"]
                         if entry["id"] == item_id), None)
            if item is None:
                raise DJError("That show no longer exists.", 404)
            playback = dj_state["playback"]
            if playback and playback.get("source_id") == item_id:
                raise DJError("Stop this show before deleting it.", 409)
            previous = copy.deepcopy(dj_state)
            dj_state["shows"].remove(item)
            try:
                _dj_save_locked()
            except DJError:
                dj_state.clear()
                dj_state.update(previous)
                raise
            return copy.deepcopy(item)


def _dj_latest_playback_busy():
    with lock:
        return bool(latest.get("status") not in ("idle", "unknown", "unreachable"))


def _dj_idle_lights_playing_locked():
    with lock:
        idle_playlist = lights_config["idle_playlist"]
        return bool(
            idle_playlist and
            latest.get("status") not in ("idle", "unknown", "unreachable") and
            latest.get("playlist") == idle_playlist)


def enable_dj_mode():
    with dj_control_lock:
        with dj_lock:
            if dj_state["active"]:
                return {"warning": None, "message": "DJ Mode is already active"}
            previous = copy.deepcopy(dj_state)
            previous_pending = dj_state["pending_stop"]
            idle_playing = _dj_idle_lights_playing_locked()
            busy = _dj_latest_playback_busy() and not idle_playing
            dj_state["active"] = True
            dj_state["playback"] = None
            dj_state["pending_stop"] = ""
            try:
                _dj_save_locked()
            except DJError:
                dj_state.clear()
                dj_state.update(previous)
                raise
            dj_runtime.update(
                enter_error=None, last_error=None,
                playback_started_at=0.0, playback_missed_polls=0, background=None,
                paused=False)
        warning = None
        if previous_pending and _dj_is_background_token(previous_pending):
            try:
                fpp_stop_background_media()
            except Exception as exc:
                warning = ("DJ Mode is active, but previous background audio could not be stopped. "
                           "Try stopping playback again.")
                print("DJ enter background stop error:", exc, flush=True)
                with dj_lock:
                    dj_runtime["enter_error"] = warning
            else:
                _dj_clear_pending_stop(previous_pending)
                previous_pending = ""
        if busy or (previous_pending and not idle_playing):
            try:
                stop_fpp_playlist()
            except Exception as exc:
                warning = "DJ Mode is active, but the previous FPP playback could not be stopped. Try starting something or stop again."
                print("DJ enter stop error:", exc, flush=True)
                with dj_lock:
                    dj_runtime["enter_error"] = warning
                    if previous_pending:
                        dj_state["pending_stop"] = previous_pending
                        try:
                            _dj_save_locked()
                        except DJError:
                            pass
            else:
                if previous_pending:
                    fpp_delete_playlist(previous_pending)
                with lock:
                    latest.update(status="idle", playlist=None, playlist_index=None,
                                  seconds_elapsed=None, seconds_remaining=None,
                                  queue_error=None)
        elif previous_pending:
            # Idle lights are already playing; clean up an old DJ playlist
            # without interrupting them.
            fpp_delete_playlist(previous_pending)
        message = "DJ Mode enabled. The kiosk is disabled."
        if warning:
            message += " " + warning
        return {"warning": warning, "message": message}


def disable_dj_mode(clear_queue):
    """End DJ Mode without changing any paired device authorizations."""
    with dj_control_lock:
        with dj_lock:
            previous = copy.deepcopy(dj_state)
            was_active = dj_state["active"]
            playback = copy.deepcopy(dj_state["playback"])
            pending = playback["fpp_playlist"] if playback else dj_state["pending_stop"]
            if was_active:
                dj_state["active"] = False
                dj_state["playback"] = None
                dj_state["pending_stop"] = pending
                try:
                    _dj_save_locked()
                except DJError:
                    dj_state.clear()
                    dj_state.update(previous)
                    raise
            else:
                pending = dj_state["pending_stop"]
        stopped = False
        stopped_background = False
        warning = None
        idle_playing = _dj_idle_lights_playing_locked()
        with lock:
            status_name = latest.get("status")
            current_playlist = latest.get("playlist")
            idle_playlist = lights_config["idle_playlist"]
        if pending and _dj_is_background_token(pending):
            try:
                fpp_stop_background_media()
            except Exception as exc:
                warning = ("DJ Mode ended, but FPP playback could not be stopped; "
                           "the kiosk will retry before resuming.")
                print("DJ exit stop error:", exc, flush=True)
            else:
                stopped_background = True
                _dj_clear_pending_stop(pending)
                pending = ""
                if (status_name == "paused" and idle_playlist and
                        current_playlist == idle_playlist):
                    # Leave the idle lights running for normal kiosk operation.
                    try:
                        fpp_resume_playlist()
                    except Exception as exc:
                        print("DJ exit idle lights resume error:", exc, flush=True)
        else:
            playback_playing = bool(
                playback and status_name not in ("idle", "unknown", "unreachable") and
                current_playlist == playback["fpp_playlist"])
            should_stop = playback_playing or (
                _dj_latest_playback_busy() and was_active and not idle_playing)
            if should_stop:
                try:
                    stop_fpp_playlist()
                except Exception as exc:
                    warning = ("DJ Mode ended, but FPP playback could not be stopped; "
                               "the kiosk will retry before resuming.")
                    print("DJ exit stop error:", exc, flush=True)
                else:
                    stopped = True
            if stopped or not should_stop:
                if pending and (stopped or not _dj_latest_playback_busy()):
                    fpp_delete_playlist(pending)
                    with dj_lock:
                        if dj_state["pending_stop"] == pending:
                            dj_state["pending_stop"] = ""
                            try:
                                _dj_save_locked()
                            except DJError:
                                pass
        with lock:
            if clear_queue:
                queue.clear()
                latest["queue_error"] = None
            flags["paused"] = False
            if stopped:
                latest.update(status="idle", playlist=None, playlist_index=None,
                              seconds_elapsed=None, seconds_remaining=None,
                              queue_error=None)
        with dj_lock:
            dj_runtime.update(
                enter_error=None, last_error=None,
                playback_started_at=0.0, playback_missed_polls=0, background=None,
                paused=False)
            playback_cleared = dj_state["playback"] is None
        if was_active and not playback_cleared:
            raise DJError("Could not update DJ Mode state.", 500)
        message = "DJ Mode disabled. The kiosk is re-enabled."
        if warning:
            message += " " + warning
        return {"warning": warning, "message": message}


def _dj_start_program_locked(kind, title, source_id, entries, start_index, repeat):
    _dj_require_active()
    if not entries:
        raise DJError("Nothing is available to play.", 400)
    if (isinstance(start_index, bool) or not isinstance(start_index, int) or
            not 0 <= start_index < len(entries)):
        raise DJError("Choose a valid starting item.", 400)
    count = len(entries)
    if repeat:
        run_order = list(range(start_index, count)) + list(range(0, start_index))
    else:
        run_order = list(range(start_index, count))
    fpp_entries = []
    for index in run_order:
        entry = entries[index]
        if entry["type"] == "media":
            fpp_entries.append({
                "type": "media", "enabled": 1, "playOnce": 0,
                "mediaName": entry["name"], "duration": 0,
            })
        elif entry.get("media"):
            fpp_entries.append({
                "type": "both", "enabled": 1, "playOnce": 0,
                "sequenceName": entry["name"], "mediaName": entry["media"],
                "duration": 0,
            })
        else:
            fpp_entries.append({
                "type": "sequence", "enabled": 1, "playOnce": 0,
                "sequenceName": entry["name"], "duration": 0,
            })
    with lock:
        idle_playlist = lights_config["idle_playlist"]
        idle_playing = bool(
            idle_playlist and
            latest.get("status") not in ("idle", "unknown", "unreachable") and
            latest.get("playlist") == idle_playlist)
        idle_paused = bool(idle_playing and latest.get("status") == "paused")
    with dj_lock:
        previous_background = _dj_playback_is_background(dj_state["playback"])
    background_mode = bool(
        kind == "audio" and idle_playlist and
        all(entry["type"] == "media" for entry in entries))
    fpp_playlist = (
        DJ_BACKGROUND_PREFIX if background_mode else DJ_PLAYLIST_PREFIX
    ) + secrets.token_hex(6)
    background_started = False
    stopped_before_fallback = False
    if background_mode:
        idle_may_be_playing = idle_playing
        try:
            if not idle_playing:
                if _dj_latest_playback_busy():
                    stop_fpp_playlist()
                start_fpp_playlist(idle_playlist, "repeat_playlist")
                idle_may_be_playing = True
            elif idle_paused:
                fpp_resume_playlist()
            fpp_stop_background_media()
            fpp_play_background_media(entries[run_order[0]]["name"])
            background_started = True
        except Exception as exc:
            print("DJ background audio start error:", exc, flush=True)
            background_mode = False
            fpp_playlist = DJ_PLAYLIST_PREFIX + secrets.token_hex(6)
            if idle_may_be_playing:
                try:
                    stop_fpp_playlist()
                    stopped_before_fallback = True
                except Exception as stop_exc:
                    print("DJ background cleanup error:", stop_exc, flush=True)
            try:
                fpp_stop_background_media()
            except Exception as stop_exc:
                print("DJ background cleanup error:", stop_exc, flush=True)
    if not background_started:
        try:
            if previous_background:
                fpp_stop_background_media()
            fpp_write_playlist(fpp_playlist, fpp_entries)
            if idle_playing and not stopped_before_fallback:
                stop_fpp_playlist()
            start_fpp_playlist(fpp_playlist, "repeat_playlist" if repeat else "normal")
        except Exception as exc:
            fpp_delete_playlist(fpp_playlist)
            print("DJ playback start error:", exc, flush=True)
            raise DJError("Could not start playback on FPP: %s" % exc, 502) from exc
    with dj_lock:
        previous = copy.deepcopy(dj_state)
        old_playlist = previous["playback"]["fpp_playlist"] if previous["playback"] else ""
        playback = {
            "kind": kind, "source_id": source_id, "title": title,
            "fpp_playlist": fpp_playlist, "entries": copy.deepcopy(entries),
            "run_order": run_order, "repeat": repeat,
        }
        dj_state["playback"] = playback
        try:
            _dj_save_locked()
        except DJError:
            dj_state.clear()
            dj_state.update(previous)
            try:
                if background_started:
                    fpp_stop_background_media()
                else:
                    stop_fpp_playlist()
            except Exception:
                pass
            if not background_started:
                fpp_delete_playlist(fpp_playlist)
            raise
        started_at = time.monotonic()
        if background_started:
            dj_runtime.update(
                enter_error=None, last_error=None,
                playback_started_at=started_at, playback_missed_polls=0,
                paused=False,
                background={
                    "position": 0, "started_at": started_at,
                    "media": entries[run_order[0]]["name"],
                    "duration": None, "duration_retry_at": 0.0,
                    "elapsed": 0.0, "remaining": None,
                    "missed_polls": 0, "retry_at": 0.0,
                })
        else:
            dj_runtime.update(
                enter_error=None, last_error=None,
                playback_started_at=started_at, playback_missed_polls=0,
                background=None, paused=False)
    with lock:
        if background_started:
            latest.update(
                ok=True, status="playing", playlist=idle_playlist, playlist_index=0,
                seconds_elapsed=0, seconds_remaining=None, current_song=None,
                current_sequence=None, queue_error=None,
            )
        else:
            latest.update(
                ok=True, status="playing", playlist=fpp_playlist, playlist_index=0,
                seconds_elapsed=0, seconds_remaining=None, current_song=None,
                current_sequence=None, queue_error=None,
            )
    if (old_playlist and old_playlist != fpp_playlist and
            not _dj_is_background_token(old_playlist)):
        fpp_delete_playlist(old_playlist)
    return copy.deepcopy(playback)


def dj_play_audio(payload):
    item_id = payload.get("id")
    start_index = payload.get("start_index", 0)
    if not isinstance(item_id, str):
        raise DJError("Choose a playlist to play.", 400)
    if isinstance(start_index, bool) or not isinstance(start_index, int) or start_index < 0:
        raise DJError("Choose a valid starting track.", 400)
    with dj_control_lock:
        _dj_require_active()
        with dj_lock:
            playlist = next((item for item in dj_state["playlists"]
                             if item["id"] == item_id), None)
        if playlist is None:
            raise DJError("That playlist no longer exists.", 404)
        tracks = list(playlist["tracks"])
        if not tracks:
            raise DJError("Add tracks before playing this playlist.", 400)
        if start_index >= len(tracks):
            raise DJError("Choose a valid starting track.", 400)
        _dj_audio_existence(tracks)
        entries = [{"type": "media", "name": track,
                    "label": strip_audio_extension(track)} for track in tracks]
        _dj_start_program_locked(
            "audio", playlist["name"], playlist["id"], entries, start_index,
            bool(playlist["repeat"]))
        return "Playing playlist: " + playlist["name"]


def dj_play_show(payload):
    item_id = payload.get("id")
    if not isinstance(item_id, str):
        raise DJError("Choose a show to play.", 400)
    with dj_control_lock:
        _dj_require_active()
        with dj_lock:
            show = next((item for item in dj_state["shows"] if item["id"] == item_id), None)
        if show is None:
            raise DJError("That show no longer exists.", 404)
        if not show["steps"]:
            raise DJError("Add sequences before playing this show.", 400)
        _dj_sequence_existence([step["sequence"] for step in show["steps"]])
        linked = dj_resolve_sequence_audio(
            [step["sequence"] for step in show["steps"]])
        entries = []
        for step in show["steps"]:
            for _ in range(step["repeats"]):
                entry = {
                    "type": "sequence", "name": step["sequence"],
                    "label": strip_sequence_extension(step["sequence"]),
                }
                media = linked.get(step["sequence"])
                if media:
                    entry["media"] = media
                entries.append(entry)
        _dj_start_program_locked(
            "show", show["name"], show["id"], entries, 0, bool(show["repeat"]))
        return "Playing show: " + show["name"]


def dj_play_sequence(payload):
    sequence = payload.get("sequence")
    if (not isinstance(sequence, str) or not sequence or len(sequence) > 255 or
            "/" in sequence or "\\" in sequence):
        raise DJError("Choose a valid sequence.", 400)
    with dj_control_lock:
        _dj_require_active()
        _dj_sequence_existence([sequence])
        media = dj_resolve_sequence_audio([sequence]).get(sequence)
        entry = {"type": "sequence", "name": sequence,
                 "label": strip_sequence_extension(sequence)}
        if media:
            entry["media"] = media
        entries = [entry]
        _dj_start_program_locked("sequence", entries[0]["label"], None, entries, 0, False)
        return "Playing sequence: " + entries[0]["label"]


def dj_stop_playback():
    with dj_control_lock:
        _dj_require_active()
        with dj_lock:
            playback = copy.deepcopy(dj_state["playback"])
        if playback is None:
            raise DJError("Nothing is playing.", 409)
        background = _dj_playback_is_background(playback)
        with lock:
            idle_playlist = lights_config["idle_playlist"]
            idle_paused = bool(
                background and idle_playlist and latest.get("status") == "paused" and
                latest.get("playlist") == idle_playlist)
        try:
            if background:
                fpp_stop_background_media()
            else:
                stop_fpp_playlist()
        except Exception as exc:
            print("DJ stop error:", exc, flush=True)
            raise DJError("Could not reach FPP to stop playback.", 502) from exc
        if idle_paused:
            try:
                fpp_resume_playlist()
            except Exception as exc:
                print("DJ stop idle lights resume error:", exc, flush=True)
        with lock:
            if background:
                if idle_playlist:
                    latest.update(
                        ok=True, status="playing", playlist=idle_playlist,
                        playlist_index=0, seconds_elapsed=None,
                        seconds_remaining=None, current_song=None,
                        current_sequence=None, queue_error=None)
                else:
                    latest.update(status="idle", playlist=None, playlist_index=None,
                                  seconds_elapsed=None, seconds_remaining=None,
                                  current_song=None, current_sequence=None,
                                  queue_error=None)
            else:
                latest.update(status="idle", playlist=None, playlist_index=None,
                              seconds_elapsed=None, seconds_remaining=None,
                              current_song=None, current_sequence=None, queue_error=None)
        with dj_lock:
            if (dj_state["playback"] and
                    dj_state["playback"]["fpp_playlist"] == playback["fpp_playlist"]):
                dj_state["playback"] = None
                try:
                    _dj_save_locked()
                except DJError:
                    pass
            dj_runtime.update(
                playback_started_at=0.0, playback_missed_polls=0, background=None,
                paused=False)
        if not background:
            fpp_delete_playlist(playback["fpp_playlist"])
        return "Playback stopped"


def _dj_playback_active_in_status(playback, status):
    """Whether FPP's latest status belongs to the saved DJ playback."""
    status_name = status.get("status")
    if status_name in (None, "idle", "unknown", "unreachable"):
        return False
    if _dj_playback_is_background(playback):
        with lock:
            idle_playlist = lights_config["idle_playlist"]
        return bool(idle_playlist and status.get("playlist") == idle_playlist)
    return status.get("playlist") == playback["fpp_playlist"]


def dj_set_paused(paused):
    """Pause or resume the current DJ playback without changing its position."""
    with dj_control_lock:
        _dj_require_active()
        with dj_lock:
            playback = copy.deepcopy(dj_state["playback"])
            runtime_paused = bool(dj_runtime.get("paused"))
            background = copy.deepcopy(dj_runtime.get("background"))
        if playback is None:
            raise DJError("Nothing is playing.", 409)
        with lock:
            status = dict(latest)
        background_mode = _dj_playback_is_background(playback)
        status_paused = status.get("status") == "paused"
        is_paused = bool(runtime_paused or status_paused)
        active = _dj_playback_active_in_status(playback, status)

        if paused:
            if is_paused:
                now = time.monotonic()
                with dj_lock:
                    if (dj_state["playback"] and
                            dj_state["playback"]["fpp_playlist"] == playback["fpp_playlist"]):
                        dj_runtime["paused"] = True
                        if background_mode:
                            dj_runtime["background"] = _dj_freeze_background(
                                dj_runtime.get("background") or background, now)
                return "Playback already paused"
            if not active:
                raise DJError("Nothing is playing.", 409)
            try:
                fpp_pause_playlist()
            except Exception as exc:
                print("DJ pause error:", exc, flush=True)
                raise DJError("Could not reach FPP to pause playback.", 502) from exc
            now = time.monotonic()
            with dj_lock:
                if (dj_state["playback"] and
                        dj_state["playback"]["fpp_playlist"] == playback["fpp_playlist"]):
                    dj_runtime["paused"] = True
                    if background_mode:
                        dj_runtime["background"] = _dj_freeze_background(
                            dj_runtime.get("background") or background, now)
            with lock:
                if latest.get("playlist") == status.get("playlist"):
                    latest["status"] = "paused"
            return "Playback paused"

        if not is_paused:
            if not active:
                raise DJError("Nothing is playing.", 409)
            return "Playback is already playing"
        try:
            fpp_resume_playlist()
        except Exception as exc:
            print("DJ resume error:", exc, flush=True)
            raise DJError("Could not reach FPP to resume playback.", 502) from exc
        now = time.monotonic()
        with dj_lock:
            if (dj_state["playback"] and
                    dj_state["playback"]["fpp_playlist"] == playback["fpp_playlist"]):
                dj_runtime["paused"] = False
                if background_mode:
                    dj_runtime["background"] = _dj_thaw_background(
                        dj_runtime.get("background") or background, now)
        with lock:
            if latest.get("status") == "paused":
                latest["status"] = "playing"
        return "Playback resumed"


def dj_pause_playback():
    return dj_set_paused(True)


def dj_resume_playback():
    return dj_set_paused(False)


def dj_skip(previous=False):
    with dj_control_lock:
        _dj_require_active()
        with dj_lock:
            playback = copy.deepcopy(dj_state["playback"])
            background = copy.deepcopy(dj_runtime.get("background"))
            paused = bool(dj_runtime.get("paused"))
        with lock:
            status = dict(latest)
        view = dj_playback_view(playback, status, background, paused=paused)
        if not playback or not (view["transport"]["playing"] or view["transport"]["paused"]):
            raise DJError("Nothing is playing.", 409)
        if view["transport"]["paused"]:
            raise DJError("Resume or stop the paused playback first.", 409)
        current = view["transport"]["current_index"]
        run_order = playback["run_order"]
        position = run_order.index(current) if current in run_order else 0
        if previous:
            if position > 0:
                target_position = position - 1
            elif playback["repeat"]:
                target_position = len(run_order) - 1
            else:
                raise DJError("Already at the first item.", 409)
        else:
            if position + 1 < len(run_order):
                target_position = position + 1
            elif playback["repeat"]:
                target_position = 0
            else:
                raise DJError("Already at the last item.", 409)
        target_logical = run_order[target_position]
        _dj_start_program_locked(
            playback["kind"], playback["title"], playback["source_id"],
            playback["entries"], target_logical, playback["repeat"])
        label = playback["entries"][target_logical]["label"]
        return ("Previous: " if previous else "Next: ") + label


def dj_set_volume(volume):
    if isinstance(volume, bool) or not isinstance(volume, (int, float)):
        raise DJError("Enter a valid volume.", 400)
    with dj_control_lock:
        _dj_require_active()
        vol = max(VOLUME_MIN, min(VOLUME_MAX, int(round(volume))))
        try:
            set_fpp_volume(vol)
        except Exception as exc:
            print("DJ volume error:", exc, flush=True)
            raise DJError("Could not reach FPP to change the volume.", 502) from exc
        return vol


def dj_cleanup_stale_playlists():
    """Delete orphaned generated playlists, keeping the active DJ playback."""
    with dj_control_lock:
        with dj_lock:
            playback = dj_state["playback"] if dj_state["active"] else None
            keep = playback["fpp_playlist"] if playback else None
        try:
            names = fpp_playlist_names_raw()
        except Exception as exc:
            print("DJ playlist sweep skipped:", exc, flush=True)
            return
        for name in names:
            if name.startswith(DJ_PLAYLIST_PREFIX) and name != keep:
                fpp_delete_playlist(name)


def to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _dj_fpp_playlist_index(status, current):
    for source in (current, status):
        if not isinstance(source, dict):
            continue
        for key in ("index", "playlist_index", "current_index"):
            index = to_int(source.get(key))
            if index is not None:
                return index
    return None


def _dj_clear_finished_playback(playback, status_name, playlist, now):
    """Clear a DJ playback that FPP has stopped reporting as active.

    A short grace period after starting avoids treating a lagging FPP status
    poll as the end of a just-started sequence or playlist.
    """
    if playback is None:
        return None
    generated = playback["fpp_playlist"]
    playing_ours = (
        status_name not in ("idle", "unknown", "unreachable") and
        playlist == generated)
    with dj_lock:
        if playing_ours:
            dj_runtime["playback_missed_polls"] = 0
            return None
        if status_name in ("unknown", "unreachable"):
            return None
        started_at = dj_runtime.get("playback_started_at") or 0.0
        if now - started_at < DJ_PLAYBACK_START_GRACE:
            return None
        missed = int(dj_runtime.get("playback_missed_polls") or 0) + 1
        dj_runtime["playback_missed_polls"] = missed
        if missed < DJ_PLAYBACK_END_POLLS:
            return None
        current = dj_state["playback"]
        if current is None or current["fpp_playlist"] != generated:
            dj_runtime["playback_missed_polls"] = 0
            return None
        previous = copy.deepcopy(dj_state)
        dj_state["playback"] = None
        try:
            _dj_save_locked()
        except DJError:
            dj_state.clear()
            dj_state.update(previous)
            dj_runtime["playback_missed_polls"] = 0
            return None
        dj_runtime.update(
            playback_started_at=0.0, playback_missed_polls=0, paused=False)
        return generated


def _dj_clear_pending_stop(name=None):
    with dj_lock:
        if name is not None and dj_state["pending_stop"] != name:
            return
        if not dj_state["pending_stop"]:
            return
        previous = dj_state["pending_stop"]
        dj_state["pending_stop"] = ""
        try:
            _dj_save_locked()
        except DJError:
            dj_state["pending_stop"] = previous


def _dj_status_media_basename(value):
    if not isinstance(value, str):
        return ""
    return value.replace("\\", "/").rsplit("/", 1)[-1]


def _dj_background_status_slot(status_json, media):
    """Return (slot status entry, whether FPP exposes stream slot data)."""
    slots = status_json.get("streamSlots") if isinstance(status_json, dict) else None
    if not isinstance(slots, list):
        return None, False
    basename = os.path.basename(media)
    for slot in slots:
        if not isinstance(slot, dict) or slot.get("status") != "playing":
            continue
        if _dj_status_media_basename(slot.get("mediaFilename")) == basename:
            return slot, True
    return None, True


def _dj_freeze_background(background, now):
    """Snapshot a background track's position so a pause does not consume time."""
    if not isinstance(background, dict):
        return background
    updated = dict(background)
    paused_at = updated.get("paused_at")
    if not isinstance(paused_at, bool) and isinstance(paused_at, (int, float)):
        return updated
    started_at = updated.get("started_at")
    if isinstance(started_at, bool) or not isinstance(started_at, (int, float)):
        started_at = now
    elapsed = max(0.0, now - started_at)
    duration = updated.get("duration")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration <= 0:
        duration = None
    remaining = max(0.0, duration - elapsed) if duration is not None else None
    updated.update(elapsed=elapsed, remaining=remaining, paused_at=now)
    return updated


def _dj_thaw_background(background, now):
    """Continue a paused background track from its frozen position."""
    if not isinstance(background, dict):
        return background
    updated = dict(background)
    paused_at = updated.pop("paused_at", None)
    if isinstance(paused_at, bool) or not isinstance(paused_at, (int, float)):
        return background
    elapsed = updated.get("elapsed")
    started_at = updated.get("started_at")
    if not isinstance(elapsed, bool) and isinstance(elapsed, (int, float)):
        started_at = now - max(0.0, elapsed)
    elif not isinstance(started_at, bool) and isinstance(started_at, (int, float)):
        started_at = started_at + max(0.0, now - paused_at)
    else:
        started_at = now
    updated.update(
        started_at=started_at, retry_at=0.0, duration_retry_at=0.0,
        missed_polls=0)
    return updated


def _dj_update_background_playback(playback, background, status_json, now):
    """Track background audio playback and advance to the next track when it ends."""
    if not isinstance(background, dict):
        background = {}
    paused_at = background.get("paused_at")
    if not isinstance(paused_at, bool) and isinstance(paused_at, (int, float)):
        return playback
    run_order = playback["run_order"]
    position = background.get("position", 0)
    if (isinstance(position, bool) or not isinstance(position, int) or
            not 0 <= position < len(run_order)):
        position = 0
        background = dict(background, position=0)
    retry_at = background.get("retry_at") or 0.0
    if now < retry_at:
        return playback
    media = playback["entries"][run_order[position]]["name"]
    started_at = background.get("started_at")
    if (isinstance(started_at, bool) or not isinstance(started_at, (int, float)) or
            started_at <= 0):
        started_at = now
    duration = background.get("duration")
    if (isinstance(duration, bool) or not isinstance(duration, (int, float)) or
            duration <= 0):
        duration = None
    duration_retry_at = background.get("duration_retry_at") or 0.0
    slot, has_slots = _dj_background_status_slot(status_json, media)
    slot_elapsed = None
    slot_remaining = None
    slot_total = None
    if slot is not None:
        elapsed_value = to_float(slot.get("secondsElapsed"))
        remaining_value = to_float(slot.get("secondsRemaining"))
        minutes_value = to_float(slot.get("minutesTotal"))
        seconds_value = to_float(slot.get("secondsTotal"))
        if elapsed_value is not None and elapsed_value > 0:
            slot_elapsed = elapsed_value
        if remaining_value is not None and remaining_value > 0:
            slot_remaining = remaining_value
        if (minutes_value is not None and minutes_value >= 0 and
                seconds_value is not None and seconds_value >= 0):
            total_value = minutes_value * 60 + seconds_value
            if total_value > 0:
                slot_total = total_value
        if duration is None:
            if slot_elapsed is not None and slot_remaining is not None:
                duration = slot_elapsed + slot_remaining
            elif slot_total is not None:
                duration = slot_total
    if duration is None and now >= duration_retry_at:
        try:
            duration = fpp_media_duration(media)
        except Exception as exc:
            print("DJ media duration lookup error:", exc, flush=True)
            duration_retry_at = now + DJ_BACKGROUND_DURATION_RETRY
    elapsed = slot_elapsed if slot_elapsed is not None else max(0.0, now - started_at)
    if duration is not None:
        remaining = max(0.0, duration - elapsed)
    else:
        remaining = slot_remaining
    missed_polls = background.get("missed_polls") or 0
    if isinstance(missed_polls, bool) or not isinstance(missed_polls, int):
        missed_polls = 0
    ended = False
    if duration is not None and elapsed >= duration + DJ_BACKGROUND_END_SLACK:
        ended = True
    elif has_slots:
        if slot is not None:
            missed_polls = 0
        elif now - started_at >= DJ_PLAYBACK_START_GRACE:
            missed_polls += 1
            if missed_polls >= DJ_PLAYBACK_END_POLLS:
                ended = True
    if not ended:
        updated = dict(background)
        updated.update(
            position=position, started_at=started_at, media=media,
            duration=duration, duration_retry_at=duration_retry_at,
            elapsed=elapsed, remaining=remaining, missed_polls=missed_polls,
            retry_at=0.0)
        with dj_lock:
            if (dj_state["playback"] and
                    dj_state["playback"]["fpp_playlist"] == playback["fpp_playlist"]):
                dj_runtime["background"] = updated
        return playback
    if position + 1 < len(run_order):
        next_position = position + 1
    elif playback["repeat"]:
        next_position = 0
    else:
        next_position = None
    if next_position is None:
        try:
            fpp_stop_background_media()
        except Exception as exc:
            print("DJ background audio stop error:", exc, flush=True)
            with dj_lock:
                if (dj_state["playback"] and
                        dj_state["playback"]["fpp_playlist"] == playback["fpp_playlist"]):
                    dj_runtime["background"] = dict(
                        background, position=position, started_at=started_at,
                        media=media, duration=duration,
                        duration_retry_at=duration_retry_at, elapsed=elapsed,
                        remaining=0.0, missed_polls=0,
                        retry_at=now + START_RETRY_SECONDS)
            return playback
        with dj_lock:
            if (not dj_state["playback"] or
                    dj_state["playback"]["fpp_playlist"] != playback["fpp_playlist"]):
                return None
            previous = copy.deepcopy(dj_state)
            dj_state["playback"] = None
            try:
                _dj_save_locked()
            except DJError:
                dj_state.clear()
                dj_state.update(previous)
                dj_runtime["background"] = dict(
                    background, retry_at=now + START_RETRY_SECONDS)
                return playback
            dj_runtime.update(
                playback_started_at=0.0, playback_missed_polls=0, background=None,
                paused=False)
        return None
    next_media = playback["entries"][run_order[next_position]]["name"]
    try:
        fpp_stop_background_media()
        fpp_play_background_media(next_media)
    except Exception as exc:
        print("DJ background audio advance error:", exc, flush=True)
        with dj_lock:
            if (dj_state["playback"] and
                    dj_state["playback"]["fpp_playlist"] == playback["fpp_playlist"]):
                dj_runtime["background"] = dict(
                    background, position=position, started_at=started_at,
                    media=media, duration=duration,
                    duration_retry_at=duration_retry_at, elapsed=elapsed,
                    remaining=remaining, missed_polls=0,
                    retry_at=now + START_RETRY_SECONDS)
        return playback
    with dj_lock:
        if (not dj_state["playback"] or
                dj_state["playback"]["fpp_playlist"] != playback["fpp_playlist"]):
            return None
        dj_runtime["background"] = {
            "position": next_position, "started_at": now, "media": next_media,
            "duration": None, "duration_retry_at": 0.0, "elapsed": 0.0,
            "remaining": None, "missed_polls": 0, "retry_at": 0.0,
        }
        dj_runtime["playback_started_at"] = now
        dj_runtime["playback_missed_polls"] = 0
    return playback


def worker():
    """Watch FPP. Start queued songs when idle, otherwise run the idle lights."""
    retry_after = 0.0
    idle_retry_after = 0.0
    idle_stop_retry_after = 0.0
    dj_cleanup_stale_playlists()
    while True:
        time.sleep(POLL_SECONDS)
        try:
            status = json.loads(fpp_request("/api/fppd/status"))
            name = status.get("status_name", "unknown")
            current = status.get("current_playlist") or {}
            playlist = current.get("playlist") or None
            vol = to_int(status.get("volume"))
            song = status.get("current_song")
            sequence = status.get("current_sequence")
            with lock:
                latest.update(
                    ok=True, status=name, playlist=playlist,
                    playlist_index=_dj_fpp_playlist_index(status, current),
                    seconds_elapsed=to_float(status.get("seconds_elapsed")),
                    seconds_remaining=to_float(status.get("seconds_remaining")),
                    current_song=song if isinstance(song, str) else None,
                    current_sequence=sequence if isinstance(sequence, str) else None,
                )
                if vol is not None:
                    latest["volume"] = vol
                idle_playlist = lights_config["idle_playlist"]
                paused = flags["paused"]
                has_queue = bool(queue)
                retired = retired_idle_playlist
        except Exception as exc:
            with lock:
                latest.update(ok=False, status="unreachable", playlist=None,
                              playlist_index=None, seconds_elapsed=None,
                              seconds_remaining=None, current_song=None,
                              current_sequence=None)
            print("FPP status error:", exc, flush=True)
            continue

        now = time.monotonic()
        sleep_for = 0.0
        with dj_control_lock:
            # Re-check inside the lock so entering DJ mode can never race an
            # automatic start that was already being decided by the worker.
            if dj_mode_active():
                with dj_lock:
                    playback = copy.deepcopy(dj_state["playback"])
                    background = copy.deepcopy(dj_runtime.get("background"))
                    dj_paused = bool(dj_runtime.get("paused"))
                if playback is not None and (dj_paused or name == "paused"):
                    # Pausing keeps the playback record and stops all automatic
                    # progression (including background-track end detection).
                    with dj_lock:
                        if (dj_state["playback"] and
                                dj_state["playback"]["fpp_playlist"] == playback["fpp_playlist"]):
                            dj_runtime["paused"] = True
                            if _dj_playback_is_background(playback):
                                dj_runtime["background"] = _dj_freeze_background(
                                    dj_runtime.get("background") or background, now)
                    continue
                if playback is not None and _dj_playback_is_background(playback):
                    playback = _dj_update_background_playback(playback, background, status, now)
                    if playback is not None:
                        if (idle_playlist and
                                not _dj_idle_lights_playing_locked() and
                                now >= idle_retry_after):
                            attempted, started = start_idle_playlist()
                            if attempted:
                                idle_retry_after = now + (
                                    3.0 if started else START_RETRY_SECONDS)
                        continue
                else:
                    finished = _dj_clear_finished_playback(playback, name, playlist, now)
                    if finished:
                        fpp_delete_playlist(finished)
                        playback = None
                if playback is None:
                    # Keep the idle lights running in DJ Mode whenever no DJ
                    # playback is active. Any DJ sequence, show, or audio
                    # playlist temporarily replaces them when started.
                    if name == "idle":
                        if idle_playlist and now >= idle_retry_after:
                            attempted, started = start_idle_playlist()
                            if attempted:
                                idle_retry_after = now + (
                                    3.0 if started else START_RETRY_SECONDS)
                    elif retired and playlist == retired:
                        try:
                            stop_fpp_playlist()
                        except Exception as exc:
                            print("Idle lights stop error:", exc, flush=True)
                            idle_stop_retry_after = now + START_RETRY_SECONDS
                        else:
                            clear_retired_idle_playlist(retired)
                continue
            with dj_lock:
                pending_stop = dj_state["pending_stop"]
            if pending_stop:
                if _dj_is_background_token(pending_stop):
                    if now < idle_stop_retry_after:
                        continue
                    try:
                        fpp_stop_background_media()
                    except Exception as exc:
                        print("DJ leftover audio stop error:", exc, flush=True)
                        idle_stop_retry_after = now + START_RETRY_SECONDS
                        continue
                    _dj_clear_pending_stop(pending_stop)
                    idle_stop_retry_after = now + POLL_SECONDS
                    continue
                if name == "idle" or (playlist and playlist != pending_stop):
                    fpp_delete_playlist(pending_stop)
                    _dj_clear_pending_stop(pending_stop)
                    pending_stop = ""
                elif playlist == pending_stop:
                    if now < idle_stop_retry_after:
                        continue
                    try:
                        stop_fpp_playlist()
                    except Exception as exc:
                        print("DJ leftover stop error:", exc, flush=True)
                        idle_stop_retry_after = now + START_RETRY_SECONDS
                        continue
                    fpp_delete_playlist(pending_stop)
                    _dj_clear_pending_stop(pending_stop)
                    idle_stop_retry_after = now + POLL_SECONDS
                    continue

            if name != "idle":
                if playlist and playlist == retired:
                    try:
                        stop_fpp_playlist()
                    except Exception as exc:
                        print("Idle lights stop error:", exc, flush=True)
                        idle_stop_retry_after = now + START_RETRY_SECONDS
                    else:
                        clear_retired_idle_playlist(retired)
                elif (idle_playlist and playlist == idle_playlist and has_queue and
                      not paused and now >= idle_stop_retry_after):
                    # A guest song is waiting; free FPP so the queue can start.
                    try:
                        stop_fpp_playlist()
                    except Exception as exc:
                        print("Idle lights stop error:", exc, flush=True)
                        idle_stop_retry_after = now + START_RETRY_SECONDS
                    else:
                        idle_stop_retry_after = now + POLL_SECONDS
                continue

            if paused:
                continue
            if has_queue:
                if now < retry_after:
                    continue
                attempted, started = start_next_queued_playlist()
                if attempted:
                    retry_after = 0.0 if started else now + START_RETRY_SECONDS
                if started:
                    sleep_for = 3.0  # give FPP time to switch from idle to playing
            elif idle_playlist and now >= idle_retry_after:
                attempted, started = start_idle_playlist()
                if attempted:
                    idle_retry_after = 0.0 if started else now + START_RETRY_SECONDS
                if started:
                    sleep_for = 3.0
        if sleep_for:
            time.sleep(sleep_for)


def try_unlock(pin, scope):
    """Check the shared PIN for startup or local kiosk admin access."""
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
        return tscope == scope


def refresh_token(token, scope):
    """Extend a live token and return its new lifetime in seconds."""
    if not isinstance(token, str):
        return None
    now = time.monotonic()
    with lock:
        entry = tokens.get(token)
        if entry is None:
            return None
        exp, tscope = entry
        if now >= exp or tscope != scope:
            return None
        seconds = ADMIN_SESSION_SECONDS if scope == "admin" else 0
        if not seconds:
            return None
        tokens[token] = (now + seconds, scope)
        return seconds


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


def normalize_client_ip(value):
    """Return a stable IP for display and binding, using the peer address only."""
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    raw = value.strip()
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return raw[:64]
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.compressed


def detect_lan_ipv4():
    """Find the Pi address used for its default LAN route, without sending data."""
    targets = []
    try:
        fpp_host = urllib.parse.urlsplit(FPP_URL).hostname
        if fpp_host:
            targets.append(fpp_host)
    except ValueError:
        pass
    targets.extend(("192.0.2.1", "8.8.8.8"))
    for target in targets:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.settimeout(0.25)
                probe.connect((target, 80))
                address = ipaddress.ip_address(probe.getsockname()[0])
        except (OSError, ValueError):
            continue
        if not (address.is_loopback or address.is_unspecified or address.is_link_local):
            return address.compressed
    try:
        addresses = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        addresses = []
    for entry in addresses:
        try:
            address = ipaddress.ip_address(entry[4][0])
        except (IndexError, ValueError):
            continue
        if not (address.is_loopback or address.is_unspecified or address.is_link_local):
            return address.compressed
    return None


def dj_public_url():
    """Return the LAN URL shown on the kiosk, or None when it is not reachable."""
    if not DJ_PORT:
        return None
    bind_host = DJ_HOST.strip().lower()
    if bind_host in ("", "localhost"):
        return None
    try:
        bind_address = ipaddress.ip_address(bind_host)
    except ValueError:
        bind_address = None
    if bind_address is not None and (bind_address.is_loopback or bind_address.is_unspecified):
        if bind_address.is_loopback:
            return None
        host = None
    elif bind_address is not None:
        host = bind_host
    else:
        host = None
    if DJ_PUBLIC_URL:
        return DJ_PUBLIC_URL + "/"
    if host is None:
        host = detect_lan_ipv4()
    if not host:
        return None
    if ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    return "http://%s:%d/" % (host, DJ_PORT)


DJ_ACCESS_ACTIVE_STATES = ("waiting", "requested", "code")


def _dj_hash_secret(secret):
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _dj_flow_matches(pairing, secret):
    if not isinstance(secret, str) or not secret or not pairing.get("flow_hash"):
        return False
    return hmac.compare_digest(pairing["flow_hash"], _dj_hash_secret(secret))


def _dj_seconds_remaining(deadline, now):
    return max(0, int(deadline - now + 0.999))


def _dj_access_cleanup_locked(now):
    pairing = dj_access_state["pairing"]
    if pairing is None or now < pairing["expires_at"]:
        return
    if pairing["state"] in DJ_ACCESS_ACTIVE_STATES:
        pairing.update(
            state="expired", code=None, code_expires_at=None,
            expires_at=now + DJ_ACCESS_RESULT_SECONDS)
    else:
        dj_access_state["pairing"] = None


def _dj_access_pairing_snapshot_locked(pairing, now):
    snapshot = {
        "state": pairing["state"],
        "expires_in": _dj_seconds_remaining(pairing["expires_at"], now),
    }
    if pairing.get("ip"):
        snapshot["ip"] = pairing["ip"]
    if pairing["state"] == "code":
        snapshot.update(
            code=pairing["code"],
            code_expires_in=_dj_seconds_remaining(pairing["code_expires_at"], now),
            attempts_remaining=max(
                0, DJ_ACCESS_MAX_ATTEMPTS - pairing.get("attempts", 0)),
        )
    return snapshot


def _dj_session_expired(session, now):
    return (now - session["last_seen"] >= DJ_SESSION_IDLE_SECONDS or
            now - session["created_at"] >= DJ_SESSION_MAX_SECONDS)


def _dj_access_devices_locked():
    now = time.monotonic()
    sessions = dj_access_state["sessions"]
    for token in [t for t, s in sessions.items() if _dj_session_expired(s, now)]:
        del sessions[token]
    grouped = {}
    for session in dj_access_state["sessions"].values():
        entry = grouped.setdefault(session["ip"], {
            "ip": session["ip"], "sessions": 0, "created_at": session["created_at"],
        })
        entry["sessions"] += 1
        entry["created_at"] = min(entry["created_at"], session["created_at"])
    return [
        {"ip": entry["ip"], "sessions": entry["sessions"]}
        for entry in sorted(grouped.values(), key=lambda value: (value["created_at"], value["ip"]))
    ]


def _dj_access_session_ok_locked(token, ip, now):
    if not isinstance(token, str) or not token:
        return False
    session = dj_access_state["sessions"].get(token)
    if session is None or session["ip"] != ip:
        return False
    if _dj_session_expired(session, now):
        del dj_access_state["sessions"][token]
        return False
    session["last_seen"] = now
    return True


def dj_access_admin_status(now=None):
    now = time.monotonic() if now is None else now
    with dj_access_lock:
        _dj_access_cleanup_locked(now)
        pairing = dj_access_state["pairing"]
        snapshot = None
        if pairing is not None and pairing["state"] not in ("denied", "cancelled"):
            snapshot = _dj_access_pairing_snapshot_locked(pairing, now)
        devices = _dj_access_devices_locked()
    return {
        "ok": True,
        "pairing": snapshot,
        "devices": devices,
        "dj_mode": dj_mode_active(),
        "public_url": dj_public_url(),
    }


def dj_access_start():
    url = dj_public_url()
    if not url:
        raise DJError(
            "The DJ website is not available on the LAN. Check DJ_HOST, DJ_PORT and DJ_PUBLIC_URL.",
            409)
    now = time.monotonic()
    with dj_access_lock:
        dj_access_state["pairing"] = {
            "state": "waiting", "ip": None, "flow_hash": None,
            "created_at": now, "expires_at": now + DJ_ACCESS_PAIRING_SECONDS,
            "code": None, "code_expires_at": None, "attempts": 0, "url": url,
        }
        snapshot = _dj_access_pairing_snapshot_locked(dj_access_state["pairing"], now)
    return {"ok": True, "pairing": snapshot}


def dj_access_request(flow_secret, ip):
    now = time.monotonic()
    with dj_access_lock:
        _dj_access_cleanup_locked(now)
        pairing = dj_access_state["pairing"]
        if pairing is None or pairing["state"] not in DJ_ACCESS_ACTIVE_STATES:
            raise DJError(
                "No approval session is open. Ask the kiosk operator to select Authenticate New Device.",
                409)
        if pairing["state"] == "waiting":
            new_secret = secrets.token_urlsafe(32)
            pairing.update(
                state="requested", ip=ip, flow_hash=_dj_hash_secret(new_secret),
                code=None, code_expires_at=None, attempts=0)
            return {
                "ok": True, "state": "requested", "ip": ip,
                "expires_in": _dj_seconds_remaining(pairing["expires_at"], now),
                "_set_request_cookie": new_secret,
            }
        if _dj_flow_matches(pairing, flow_secret) and pairing.get("ip") == ip:
            reply = {
                "ok": True, "state": pairing["state"], "ip": ip,
                "expires_in": _dj_seconds_remaining(pairing["expires_at"], now),
            }
            if pairing["state"] == "code":
                reply.update(
                    code_expires_in=_dj_seconds_remaining(pairing["code_expires_at"], now),
                    attempts_remaining=max(
                        0, DJ_ACCESS_MAX_ATTEMPTS - pairing.get("attempts", 0)),
                )
            return reply
        raise DJError("The kiosk is already reviewing another access request.", 409)


def dj_access_client_status(flow_secret, ip, session_token, now=None):
    now = time.monotonic() if now is None else now
    with dj_access_lock:
        if _dj_access_session_ok_locked(session_token, ip, now):
            return {"ok": True, "authenticated": True, "state": "authenticated", "ip": ip}
        _dj_access_cleanup_locked(now)
        pairing = dj_access_state["pairing"]
        reply = {"ok": True, "authenticated": False, "state": "idle", "ip": ip}
        if pairing is None or not _dj_flow_matches(pairing, flow_secret) or pairing.get("ip") != ip:
            return reply
        state = pairing["state"]
        reply["state"] = state
        if state in DJ_ACCESS_ACTIVE_STATES:
            reply["expires_in"] = _dj_seconds_remaining(pairing["expires_at"], now)
            if state == "code":
                reply.update(
                    code_expires_in=_dj_seconds_remaining(pairing["code_expires_at"], now),
                    attempts_remaining=max(
                        0, DJ_ACCESS_MAX_ATTEMPTS - pairing.get("attempts", 0)),
                )
        elif state == "denied":
            reply["message"] = "The kiosk operator denied this access request."
        elif state == "cancelled":
            reply["message"] = "The access request was cancelled on the kiosk."
        elif state == "revoked":
            reply["message"] = "Access for this device was revoked on the kiosk."
        elif state == "expired":
            reply["message"] = "The access request expired. Ask the kiosk operator to start again."
        elif state == "failed":
            reply["message"] = "Too many incorrect codes. Ask the kiosk operator to start again."
        else:
            reply["state"] = "idle"
        return reply


def dj_access_verify(flow_secret, ip, raw_code):
    code = raw_code.strip().replace(" ", "").replace("-", "") if isinstance(raw_code, str) else ""
    now = time.monotonic()
    with dj_access_lock:
        _dj_access_cleanup_locked(now)
        pairing = dj_access_state["pairing"]
        if (pairing is None or pairing["state"] != "code" or
                not _dj_flow_matches(pairing, flow_secret) or pairing.get("ip") != ip):
            if pairing is not None and pairing["state"] in (
                    "denied", "cancelled", "expired", "failed", "revoked"):
                reply = {"ok": False, "state": pairing["state"]}
            else:
                reply = {"ok": False, "state": "idle"}
            reply["message"] = "This access code is no longer active. Start again from the kiosk."
            return reply, 409
        if len(code) != 6 or not code.isascii() or not code.isdigit():
            return {
                "ok": False, "state": "code",
                "message": "Enter the six-digit access code shown on the kiosk.",
                "attempts_remaining": max(
                    0, DJ_ACCESS_MAX_ATTEMPTS - pairing.get("attempts", 0)),
            }, 400
        if not hmac.compare_digest(code, pairing["code"]):
            pairing["attempts"] = pairing.get("attempts", 0) + 1
            remaining = DJ_ACCESS_MAX_ATTEMPTS - pairing["attempts"]
            if remaining <= 0:
                pairing.update(
                    state="failed", code=None, code_expires_at=None,
                    expires_at=now + DJ_ACCESS_RESULT_SECONDS)
                return {
                    "ok": False, "state": "failed", "attempts_remaining": 0,
                    "message": "Too many incorrect codes. Ask the kiosk operator to start again.",
                }, 403
            word = "try" if remaining == 1 else "tries"
            return {
                "ok": False, "state": "code", "attempts_remaining": remaining,
                "message": "Incorrect access code (%d %s left)." % (remaining, word),
            }, 403
        session_token = secrets.token_urlsafe(32)
        dj_access_state["sessions"][session_token] = {
            "ip": ip, "created_at": now, "last_seen": now,
        }
        pairing.update(
            state="completed", code=None, code_expires_at=None,
            expires_at=now + DJ_ACCESS_RESULT_SECONDS)
        return {
            "ok": True, "authenticated": True, "state": "authenticated", "ip": ip,
            "_set_session_cookie": session_token,
        }, 200


def dj_access_session_valid(session_token, ip):
    with dj_access_lock:
        return _dj_access_session_ok_locked(session_token, ip, time.monotonic())


def dj_access_logout(session_token):
    if not isinstance(session_token, str):
        return
    with dj_access_lock:
        dj_access_state["sessions"].pop(session_token, None)


def dj_access_allow():
    now = time.monotonic()
    with dj_access_lock:
        _dj_access_cleanup_locked(now)
        pairing = dj_access_state["pairing"]
        if pairing is None or pairing["state"] != "requested":
            raise DJError("There is no pending device request to allow.", 409)
        code = "%06d" % secrets.randbelow(1000000)
        pairing.update(
            state="code", code=code,
            code_expires_at=now + DJ_ACCESS_CODE_SECONDS,
            expires_at=now + DJ_ACCESS_CODE_SECONDS, attempts=0)
        snapshot = _dj_access_pairing_snapshot_locked(pairing, now)
    return {"ok": True, "pairing": snapshot}


def dj_access_end_pairing(state_name):
    now = time.monotonic()
    with dj_access_lock:
        _dj_access_cleanup_locked(now)
        pairing = dj_access_state["pairing"]
        if pairing is None:
            return
        if pairing["state"] in DJ_ACCESS_ACTIVE_STATES:
            pairing.update(
                state=state_name, code=None, code_expires_at=None,
                expires_at=now + DJ_ACCESS_RESULT_SECONDS)
        else:
            dj_access_state["pairing"] = None


def dj_access_revoke(ip):
    if not isinstance(ip, str) or not ip.strip():
        raise DJError("Choose a device to revoke.", 400)
    ip = normalize_client_ip(ip)
    now = time.monotonic()
    with dj_access_lock:
        _dj_access_cleanup_locked(now)
        tokens_to_remove = [
            token for token, session in dj_access_state["sessions"].items()
            if session["ip"] == ip
        ]
        for token in tokens_to_remove:
            del dj_access_state["sessions"][token]
        pairing = dj_access_state["pairing"]
        if (pairing is not None and pairing["state"] in DJ_ACCESS_ACTIVE_STATES and
                pairing.get("ip") == ip):
            pairing.update(
                state="revoked", code=None, code_expires_at=None,
                expires_at=now + DJ_ACCESS_RESULT_SECONDS)
    return {"ok": True, "removed": len(tokens_to_remove)}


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

    def send_json(self, obj, code=200, headers=None):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers or ():
            self.send_header(name, value)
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
                idle_playlist = lights_config["idle_playlist"]
            playing = TITLES.get(st["playlist"], st["playlist"]) if st["playlist"] else None
            idle_playing = bool(
                idle_playlist and st["status"] != "idle" and
                st["playlist"] == idle_playlist)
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
                "idle_playing": idle_playing,
                "idle_playlist": idle_playlist,
                "queue": [item["title"] for item in queue_items],
                "queue_items": queue_items,
                "max": MAX_QUEUE,
                "volume": st["volume"],
                "paused": paused,
                "queue_error": st.get("queue_error"),
                "dj_mode": dj_mode_active(),
            })
        else:
            self.send_error(404)

    def do_POST(self):
        data = self.read_json()
        if data is None:
            return
        path = self.path
        if path == "/api/dj-recovery":
            self.handle_dj_recovery(data)
            return
        dj_access_path = path.startswith("/api/dj-access/")
        if (dj_mode_active() and path not in (
                "/api/lock", "/api/unlock", "/api/dj-mode/disable") and
                not dj_access_path):
            self.send_json({
                "ok": False, "dj_mode": True,
                "message": "The kiosk is disabled while DJ Mode is active.",
            }, 423)
            return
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
        elif path == "/api/lights/read":
            self.handle_lights(data, "read")
        elif path == "/api/lights/save":
            self.handle_lights(data, "save")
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
        elif path.startswith("/api/fpp-power/"):
            self.handle_fpp_power(data, path.rsplit("/", 1)[-1])
        elif path.startswith("/api/dj-access/"):
            self.handle_dj_access(data, path.rsplit("/", 1)[-1])
        elif path == "/api/dj-mode/disable":
            self.handle_dj_mode_disable(data)
        else:
            self.send_error(404)

    def handle_dj_recovery(self, data):
        if not dj_mode_active():
            self.send_json({"ok": False, "message": "DJ Mode is not active."}, 409)
            return
        queue_choice = data.get("queue")
        if queue_choice not in (None, "", "resume", "clear"):
            self.send_json({"ok": False, "message": "Choose resume or clear for the guest queue."}, 400)
            return
        response, status = try_unlock(data.get("pin", ""), "startup")
        if status != 200:
            self.send_json(response, status)
            return
        if not dj_mode_active():
            self.send_json({"ok": False, "message": "DJ Mode is not active."}, 409)
            return
        if queue_choice not in ("resume", "clear"):
            with lock:
                queue_count = len(queue)
            self.send_json({
                "ok": True, "pin_ok": True, "queue_count": queue_count,
                "message": "PIN accepted. Choose what to do with the guest queue.",
            })
            return
        try:
            result = disable_dj_mode(queue_choice == "clear")
        except DJError as exc:
            self.send_json({"ok": False, "message": str(exc)}, exc.status)
            return
        self.send_json({
            "ok": True,
            "dj_mode": False,
            "queue_cleared": queue_choice == "clear",
            "warning": result["warning"],
            "message": result["message"],
        })

    def handle_dj_access(self, data, action):
        token = data.get("token")
        if not token_ok(token, "admin"):
            self.send_json({
                "ok": False, "locked": True, "message": "Admin menu locked.",
            }, 403)
            return
        try:
            touch_session = False
            if action == "status":
                result = dj_access_admin_status()
                pairing = result.get("pairing")
                touch_session = bool(
                    pairing and pairing["state"] in DJ_ACCESS_ACTIVE_STATES)
            elif action == "start":
                result = dj_access_admin_status()
                started = dj_access_start()
                result.update(started)
                touch_session = True
            elif action == "allow":
                result = dj_access_admin_status()
                allowed = dj_access_allow()
                result["pairing"] = allowed["pairing"]
                touch_session = True
            elif action == "deny":
                dj_access_end_pairing("denied")
                result = dj_access_admin_status()
                result["pairing"] = None
                touch_session = True
            elif action == "cancel":
                dj_access_end_pairing("cancelled")
                result = dj_access_admin_status()
                result["pairing"] = None
                touch_session = True
            elif action == "revoke":
                revoked = dj_access_revoke(data.get("ip"))
                result = dj_access_admin_status()
                result.update(revoked)
                touch_session = True
            elif action == "dismiss":
                dj_access_end_pairing("cancelled")
                result = dj_access_admin_status()
                result["pairing"] = None
            else:
                self.send_json({"ok": False, "message": "Unknown DJ access action."}, 404)
                return
        except DJError as exc:
            self.send_json({"ok": False, "message": str(exc)}, exc.status)
            return
        if touch_session:
            seconds = refresh_token(token, "admin")
            if seconds:
                result["admin_seconds"] = seconds
        self.send_json(result)

    def handle_dj_mode_disable(self, data):
        if not token_ok(data.get("token"), "admin"):
            self.send_json({
                "ok": False, "locked": True, "message": "Admin menu locked.",
            }, 403)
            return
        choice = data.get("queue")
        if choice not in ("resume", "clear"):
            self.send_json({"ok": False, "message": "Choose resume or clear for the guest queue."}, 400)
            return
        try:
            result = disable_dj_mode(choice == "clear")
        except DJError as exc:
            self.send_json({"ok": False, "message": str(exc)}, exc.status)
            return
        self.send_json({
            "ok": True,
            "dj_mode": False,
            "queue_cleared": choice == "clear",
            "warning": result["warning"],
            "message": result["message"],
        })

    def handle_fpp_power(self, data, action):
        if not token_ok(data.get("token"), "admin"):
            self.send_json({"ok": False, "locked": True, "message": "Locked"}, 403)
            return
        if action == "status":
            with lock:
                operation = dict(fpp_power_operation)
                delay = settings["fpp_shutdown_delay_seconds"]
            self.send_json({
                "ok": True, "operation": operation,
                "shutdown_delay_seconds": delay,
            })
            return
        if action == "check":
            try:
                outlet = tuya_device_status()
            except TuyaAPIError as exc:
                with lock:
                    delay = settings["fpp_shutdown_delay_seconds"]
                self.send_json({
                    "ok": False, "message": str(exc),
                    "shutdown_delay_seconds": delay,
                }, 502)
                return
            with lock:
                delay = settings["fpp_shutdown_delay_seconds"]
            self.send_json({
                "ok": True, "outlet": outlet,
                "shutdown_delay_seconds": delay,
            })
            return
        if action not in ("shutdown", "reboot", "on"):
            self.send_json({"ok": False, "message": "Unsupported FPP power action"}, 400)
            return

        mode = data.get("mode") if action == "reboot" else None
        if action == "reboot" and mode not in ("software", "power_cycle"):
            self.send_json({"ok": False, "message": "Choose a supported FPP reboot method"}, 400)
            return
        operation_action = (
            "reboot_" + mode if action == "reboot" else
            "power_on" if action == "on" else "shutdown"
        )
        with lock:
            if fpp_power_operation["status"] in (
                    "checking", "waiting", "waiting_to_power_on"):
                self.send_json({
                    "ok": False, "message": "An FPP power action is already in progress",
                }, 409)
                return
            operation_id = secrets.token_urlsafe(12)
            fpp_power_operation.update(
                id=operation_id, action=operation_action,
                status="checking", message="Checking device control path")
            delay = settings["fpp_shutdown_delay_seconds"]

        try:
            if action in ("shutdown", "on") or mode == "power_cycle":
                outlet = tuya_device_status()
            if action == "on":
                set_tuya_outlet(True, outlet["switch_code"])
                update_fpp_power_operation(
                    operation_id, "complete", "FPP outlet is on; FPP should boot")
                self.send_json({
                    "ok": True, "message": "FPP outlet turned on",
                    "operation_id": operation_id,
                })
                return
            if action == "reboot" and mode == "software":
                fpp_system_power("reboot")
                update_fpp_power_operation(
                    operation_id, "complete", "FPP software reboot requested")
                self.send_json({
                    "ok": True, "message": "FPP software reboot requested",
                    "operation_id": operation_id,
                })
                return

            fpp_system_power("shutdown")
            update_fpp_power_operation(
                operation_id, "waiting",
                "FPP shutdown accepted; outlet power will turn off in %d seconds" % delay)
            schedule_fpp_power_sequence(
                operation_id, "power_cycle" if mode == "power_cycle" else "shutdown",
                delay, outlet["switch_code"])
        except TuyaAPIError as exc:
            update_fpp_power_operation(operation_id, "failed", str(exc))
            self.send_json({"ok": False, "message": str(exc)}, 502)
            return
        except (OSError, RuntimeError, TimeoutError, ValueError, urllib.error.HTTPError) as exc:
            print("FPP power request error:", exc, flush=True)
            update_fpp_power_operation(
                operation_id, "failed", "Could not start the requested FPP power action")
            self.send_json({
                "ok": False,
                "message": "Could not reach FPP or start the requested power action",
            }, 502)
            return

        label = "FPP shutdown" if action == "shutdown" else "FPP power-cycle reboot"
        self.send_json({
            "ok": True,
            "message": label + " started",
            "operation_id": operation_id,
        }, 202)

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

    def handle_lights(self, data, action):
        if not token_ok(data.get("token"), "admin"):
            self.send_json({"ok": False, "locked": True, "message": "Locked"}, 403)
            return
        try:
            available = get_fpp_playlist_names()
        except (OSError, ValueError, TimeoutError) as exc:
            print("Lights playlist list error:", exc, flush=True)
            self.send_json({"ok": False, "message": "Could not load playlists from FPP"}, 502)
            return

        if action == "read":
            with lock:
                idle_playlist = lights_config["idle_playlist"]
                error = lights_runtime["error"]
                st = dict(latest)
            self.send_json({
                "ok": True,
                "available": available,
                "idle_playlist": idle_playlist,
                "playing": bool(
                    idle_playlist and st["status"] != "idle" and
                    st["playlist"] == idle_playlist),
                "missing": bool(idle_playlist and idle_playlist not in available),
                "error": error,
            })
            return

        requested = data.get("idle_playlist")
        if not isinstance(requested, str) or len(requested) > 256:
            self.send_json({"ok": False, "message": "Choose a valid playlist"}, 400)
            return
        if requested and not requested.strip():
            self.send_json({"ok": False, "message": "Choose a valid playlist"}, 400)
            return
        if requested and requested not in available:
            self.send_json({
                "ok": False,
                "message": "That playlist is not available in FPP",
            }, 400)
            return

        with lock:
            previous = lights_config["idle_playlist"]
            was_playing = bool(
                previous and previous != requested and
                latest["status"] != "idle" and latest["playlist"] == previous)
        try:
            save_lights_config({"idle_playlist": requested})
        except OSError as exc:
            print("Lights configuration save error:", exc, flush=True)
            self.send_json({"ok": False, "message": "Could not save the idle lights playlist"}, 500)
            return

        if was_playing:
            try:
                stop_fpp_playlist()
            except Exception as exc:
                print("Idle lights stop error:", exc, flush=True)
                retire_idle_playlist(previous)
                with lock:
                    lights_runtime["error"] = (
                        "Could not stop the previous idle playlist; it will retry.")
            else:
                with lock:
                    lights_runtime["error"] = None
        else:
            with lock:
                lights_runtime["error"] = None

        message = "Idle lights saved"
        if requested:
            message += " — " + requested
        self.send_json({
            "ok": True,
            "available": available,
            "idle_playlist": requested,
            "message": message,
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
            idle_playing = bool(
                lights_config["idle_playlist"] and latest["status"] != "idle" and
                latest["playlist"] == lights_config["idle_playlist"])
            if any(queued_playlist(item) == name for item in queue):
                result = ({"ok": False, "message": "Already in the queue"}, 409)
            elif latest["status"] != "idle" and latest["playlist"] == name and not idle_playing:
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


class DJHandler(Handler):
    """LAN-facing DJ interface. Serves only /dj.html and /dj/api/*."""

    def _serve_dj_page(self):
        try:
            body = DJ_HTML_PATH.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _dj_client_ip(self):
        return normalize_client_ip(self.client_address[0])

    def _dj_cookie(self, name):
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            return None
        morsel = jar.get(name)
        return morsel.value if morsel is not None else None

    def _dj_cookie_header(self, name, value, max_age=None):
        parts = ["%s=%s" % (name, value), "Path=/", "HttpOnly", "SameSite=Strict"]
        if max_age is not None:
            parts.append("Max-Age=%d" % max_age)
        return "; ".join(parts)

    def _dj_session(self):
        token = self._dj_cookie(DJ_ACCESS_COOKIE)
        if dj_access_session_valid(token, self._dj_client_ip()):
            return token
        return None

    def _dj_authorized(self):
        if self._dj_session():
            return True
        self.send_json({
            "ok": False, "authenticated": False,
            "message": "DJ access is not active for this device. Request access again.",
        }, 401)
        return False

    def _dj_fail(self, exc):
        if isinstance(exc, DJError):
            self.send_json({"ok": False, "message": str(exc)}, exc.status)
        else:
            print("DJ handler error:", exc, flush=True)
            self.send_json({"ok": False, "message": "Unexpected DJ server error."}, 500)

    def do_GET(self):
        request_path = urllib.parse.urlsplit(self.path).path
        if request_path in ("/", "/dj.html"):
            self._serve_dj_page()
            return
        if request_path == "/dj/api/state":
            if not self._dj_authorized():
                return
            self.send_json(dj_public_state())
            return
        if request_path == "/dj/api/session":
            if self._dj_session():
                self.send_json({
                    "ok": True, "authenticated": True, "ip": self._dj_client_ip(),
                })
            else:
                self.send_json({
                    "ok": False, "authenticated": False,
                    "message": "Request access from the kiosk to use DJ Mode.",
                }, 401)
            return
        if request_path == "/dj/api/access/status":
            reply = dj_access_client_status(
                self._dj_cookie(DJ_ACCESS_REQUEST_COOKIE),
                self._dj_client_ip(),
                self._dj_cookie(DJ_ACCESS_COOKIE),
            )
            self.send_json(reply)
            return
        if request_path == "/dj/api/library":
            if not self._dj_authorized():
                return
            try:
                library = dj_library()
            except Exception as exc:
                self._dj_fail(exc)
                return
            self.send_json({"ok": True, **library})
            return
        self.send_error(404)

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/dj/api/upload":
            self.handle_dj_upload(parsed)
            return
        data = self.read_json()
        if data is None:
            return
        if path == "/dj/api/access/request":
            if self._dj_session():
                self.send_json({
                    "ok": True, "authenticated": True, "state": "authenticated",
                    "ip": self._dj_client_ip(),
                })
                return
            try:
                reply = dj_access_request(
                    self._dj_cookie(DJ_ACCESS_REQUEST_COOKIE), self._dj_client_ip())
            except DJError as exc:
                self._dj_fail(exc)
                return
            new_secret = reply.pop("_set_request_cookie", None)
            headers = []
            if new_secret:
                headers.append(("Set-Cookie", self._dj_cookie_header(
                    DJ_ACCESS_REQUEST_COOKIE, new_secret,
                    DJ_ACCESS_PAIRING_SECONDS + DJ_ACCESS_CODE_SECONDS)))
            self.send_json(reply, headers=headers)
            return
        if path == "/dj/api/access/verify":
            if self._dj_session():
                self.send_json({
                    "ok": True, "authenticated": True, "state": "authenticated",
                    "ip": self._dj_client_ip(),
                })
                return
            reply, status = dj_access_verify(
                self._dj_cookie(DJ_ACCESS_REQUEST_COOKIE),
                self._dj_client_ip(), data.get("code", ""))
            session_token = reply.pop("_set_session_cookie", None)
            headers = []
            if session_token:
                headers.append(("Set-Cookie", self._dj_cookie_header(
                    DJ_ACCESS_COOKIE, session_token, DJ_SESSION_MAX_SECONDS)))
                headers.append(("Set-Cookie", self._dj_cookie_header(
                    DJ_ACCESS_REQUEST_COOKIE, "", 0)))
            self.send_json(reply, status, headers)
            return
        if path in ("/dj/api/logout", "/dj/api/lock"):
            token = self._dj_cookie(DJ_ACCESS_COOKIE)
            dj_access_logout(token)
            self.send_json(
                {"ok": True},
                headers=[("Set-Cookie", self._dj_cookie_header(
                    DJ_ACCESS_COOKIE, "", 0))])
            return
        if not self._dj_authorized():
            return
        try:
            if path == "/dj/api/mode/enable":
                result = enable_dj_mode()
                self.send_json({"ok": True, "message": result["message"],
                                "warning": result["warning"]})
            elif path == "/dj/api/mode/disable":
                choice = data.get("queue")
                if choice not in ("resume", "clear"):
                    raise DJError("Choose resume or clear for the guest queue.", 400)
                result = disable_dj_mode(choice == "clear")
                self.send_json({
                    "ok": True, "message": result["message"],
                    "warning": result["warning"],
                    "queue_cleared": choice == "clear",
                })
            elif path == "/dj/api/playlists/save":
                item = dj_save_playlist(data)
                self.send_json({"ok": True, "playlist": item, "message": "Playlist saved"})
            elif path == "/dj/api/playlists/delete":
                item = dj_delete_playlist(data)
                self.send_json({"ok": True, "id": item["id"], "message": "Playlist deleted"})
            elif path == "/dj/api/shows/save":
                item = dj_save_show(data)
                self.send_json({"ok": True, "show": item, "message": "Show saved"})
            elif path == "/dj/api/shows/delete":
                item = dj_delete_show(data)
                self.send_json({"ok": True, "id": item["id"], "message": "Show deleted"})
            elif path == "/dj/api/play/audio":
                self.send_json({"ok": True, "message": dj_play_audio(data)})
            elif path == "/dj/api/play/show":
                self.send_json({"ok": True, "message": dj_play_show(data)})
            elif path == "/dj/api/play/sequence":
                self.send_json({"ok": True, "message": dj_play_sequence(data)})
            elif path == "/dj/api/stop":
                self.send_json({"ok": True, "message": dj_stop_playback()})
            elif path == "/dj/api/pause":
                self.send_json({"ok": True, "message": dj_pause_playback()})
            elif path == "/dj/api/resume":
                self.send_json({"ok": True, "message": dj_resume_playback()})
            elif path == "/dj/api/next":
                self.send_json({"ok": True, "message": dj_skip(previous=False)})
            elif path == "/dj/api/previous":
                self.send_json({"ok": True, "message": dj_skip(previous=True)})
            elif path == "/dj/api/volume":
                vol = dj_set_volume(data.get("volume"))
                self.send_json({"ok": True, "volume": vol})
            else:
                self.send_error(404)
        except Exception as exc:
            self._dj_fail(exc)

    def handle_dj_upload(self, parsed):
        if not self._dj_authorized():
            return
        if self.headers.get("Transfer-Encoding") is not None:
            self.close_connection = True
            self.send_json({"ok": False, "message": "Transfer-Encoding is not supported"}, 400)
            return
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else None
        except ValueError:
            length = None
        if length is None or length < 0:
            self.close_connection = True
            self.send_json({"ok": False, "message": "A valid Content-Length is required"}, 411)
            return
        if length == 0:
            self.send_json({"ok": False, "message": "Choose an audio file to upload"}, 400)
            return
        if length > DJ_MAX_AUDIO_BYTES:
            self.close_connection = True
            self.send_json({
                "ok": False,
                "message": "Audio uploads are limited to %d MB." % DJ_MAX_AUDIO_MB,
            }, 413)
            return
        if self.headers.get_content_type() != "application/octet-stream":
            self.close_connection = True
            self.send_json({"ok": False, "message": "Content-Type must be application/octet-stream"}, 415)
            return
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        raw_name = (query.get("filename") or [""])[0]
        try:
            filename = sanitize_audio_filename(raw_name)
        except ValueError as exc:
            self.close_connection = True
            self.send_json({"ok": False, "message": str(exc)}, 400)
            return
        try:
            existing = fpp_list_media()
        except Exception as exc:
            print("DJ upload library check error:", exc, flush=True)
            self.close_connection = True
            self.send_json({
                "ok": False, "message": "Could not check the FPP audio library before uploading.",
            }, 502)
            return
        existing_folded = {name.casefold() for name in existing}
        if filename in existing or filename.casefold() in existing_folded:
            self.close_connection = True
            self.send_json({
                "ok": False,
                "message": "An audio file named %s already exists on FPP. Rename the file and try again." % filename,
            }, 409)
            return
        temp_path = None
        try:
            descriptor, temp_name = tempfile.mkstemp(
                prefix="songkiosk_dj_upload_",
                suffix=os.path.splitext(filename)[1].lower())
            temp_path = Path(temp_name)
            remaining = length
            with os.fdopen(descriptor, "wb") as handle:
                while remaining > 0:
                    chunk = self.rfile.read(min(64 * 1024, remaining))
                    if not chunk:
                        raise ValueError("Incomplete upload")
                    handle.write(chunk)
                    remaining -= len(chunk)
            fpp_upload_audio(str(temp_path), filename)
        except ValueError as exc:
            self.close_connection = True
            self.send_json({"ok": False, "message": str(exc)}, 400)
            return
        except FppAPIError as exc:
            self.send_json({"ok": False, "message": str(exc)}, 502)
            return
        except OSError as exc:
            print("DJ upload error:", exc, flush=True)
            self.close_connection = True
            self.send_json({"ok": False, "message": "Upload failed before it completed."}, 400)
            return
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass
        self.send_json({
            "ok": True, "filename": filename,
            "message": "Uploaded " + filename,
        })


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
        load_lights_config()
    except (OSError, ValueError) as exc:
        raise SystemExit("Settings configuration error: %s" % exc)
    check_config()
    try:
        load_playlist_config()
        load_dj_data()
    except (OSError, ValueError) as exc:
        raise SystemExit("Configuration error: %s" % exc)
    if DJ_PORT:
        try:
            dj_server = KioskHTTPServer((DJ_HOST, DJ_PORT), DJHandler)
        except OSError as exc:
            raise SystemExit("Could not start DJ listener on %s:%d: %s" % (DJ_HOST, DJ_PORT, exc))
        threading.Thread(target=dj_server.serve_forever, daemon=True).start()
        print("DJ interface listening on %s:%d" % (DJ_HOST, DJ_PORT), flush=True)
    threading.Thread(target=worker, daemon=True).start()
    print("Song kiosk listening on %s:%d" % (HOST, PORT), flush=True)
    KioskHTTPServer((HOST, PORT), Handler).serve_forever()
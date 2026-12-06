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
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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
LIGHTS_CONFIG_PATH = HERE / "lights_config.json"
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
    "fpp_shutdown_delay_seconds": 30,
}
settings = dict(DEFAULT_SETTINGS)
admin_pin_hash = None
playlist_items = [dict(song) for song in SONGS]
lights_config = {"idle_playlist": ""}
lights_runtime = {"error": None}
lights_io_lock = threading.Lock()
retired_idle_playlist = None
TITLES = {s["playlist"]: s["title"] for s in SONGS}

lock = threading.Lock()
settings_io_lock = threading.Lock()
queue = []
latest = {"ok": False, "status": "unknown", "playlist": None, "volume": None,
          "queue_error": None}
tokens = {}          # unlock token -> (time it expires, scope)
pin_state = {"fails": 0, "locked_until": 0.0}
flags = {"paused": False}   # True while the queue is on hold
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


def worker():
    """Watch FPP. Start queued songs when idle, otherwise run the idle lights."""
    retry_after = 0.0
    idle_retry_after = 0.0
    idle_stop_retry_after = 0.0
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
                idle_playlist = lights_config["idle_playlist"]
                paused = flags["paused"]
                has_queue = bool(queue)
                retired = retired_idle_playlist
        except Exception as exc:
            with lock:
                latest.update(ok=False, status="unreachable", playlist=None)
            print("FPP status error:", exc, flush=True)
            continue

        now = time.monotonic()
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
                time.sleep(3)  # give FPP time to switch from idle to playing
            continue
        if idle_playlist and now >= idle_retry_after:
            attempted, started = start_idle_playlist()
            if attempted:
                idle_retry_after = 0.0 if started else now + START_RETRY_SECONDS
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
        else:
            self.send_error(404)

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
    except (OSError, ValueError) as exc:
        raise SystemExit("Playlist configuration error: %s" % exc)
    threading.Thread(target=worker, daemon=True).start()
    print("Song kiosk listening on %s:%d" % (HOST, PORT), flush=True)
    KioskHTTPServer((HOST, PORT), Handler).serve_forever()
#!/usr/bin/env python3
"""Song kiosk server: serves the touch page and manages FPP with a PIN-protected admin menu."""
import hmac
import json
import os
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
# -----------------------------------------------------------------------

POLL_SECONDS = 1.5
HERE = Path(__file__).resolve().parent
PLAYLIST_CONFIG_PATH = HERE / "playlist_config.json"
playlist_items = [dict(song) for song in SONGS]
TITLES = {s["playlist"]: s["title"] for s in SONGS}

lock = threading.Lock()
queue = []
latest = {"ok": False, "status": "unknown", "playlist": None, "volume": None,
          "queue_error": None}
tokens = {}          # unlock token -> (time it expires, scope)
pin_state = {"fails": 0, "locked_until": 0.0}
flags = {"paused": False}   # True while the queue is on hold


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
    temp_path = path.with_name(path.name + ".tmp")
    try:
        with temp_path.open("w", encoding="utf-8") as config_file:
            json.dump(items, config_file, ensure_ascii=False, indent=2)
            config_file.write("\n")
        os.replace(str(temp_path), str(path))
    except OSError:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise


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
    if not (isinstance(ADMIN_PIN, str) and len(ADMIN_PIN) == 6 and
            ADMIN_PIN.isascii() and ADMIN_PIN.isdigit()):
        raise SystemExit("Set ADMIN_PIN to a six-digit value in /etc/songkiosk.env.")
    if ADMIN_PIN in {"100713", "123456", "000000"}:
        raise SystemExit("ADMIN_PIN is a known default/weak value. Choose a different six-digit PIN.")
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


def start_next_queued_playlist():
    """Try the queue head once; leave it queued unless FPP accepts the start."""
    with lock:
        nxt = None if (flags["paused"] or not queue) else queue[0]
    if nxt is None:
        return False, False
    try:
        url = "/api/playlist/" + urllib.parse.quote(nxt, safe="") + "/start"
        fpp_request(url)
    except Exception as exc:
        with lock:
            if nxt in queue:
                latest["queue_error"] = (
                    "Could not start %s; it remains queued and will retry shortly." %
                    TITLES.get(nxt, nxt))
            else:
                latest["queue_error"] = None
        print("FPP start error:", exc, flush=True)
        return True, False
    with lock:
        if queue and queue[0] == nxt:
            queue.pop(0)
        latest.update(status="playing", playlist=nxt, queue_error=None)
    print("Started playlist:", nxt, flush=True)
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
    now = time.time()
    with lock:
        if now < pin_state["locked_until"]:
            wait = int(pin_state["locked_until"] - now) + 1
            return {"ok": False, "message": "Too many tries. Wait %d seconds." % wait}, 429
        if hmac.compare_digest(str(pin).encode("utf-8"), ADMIN_PIN.encode("utf-8")):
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
    now = time.time()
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
    now = time.time()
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
            self.send_json({
                "fpp_ok": st["ok"],
                "status": st["status"],
                "playing": playing,
                "queue": [TITLES.get(n, n) for n in waiting],
                "queue_items": [{"playlist": n, "title": TITLES.get(n, n)} for n in waiting],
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
        elif path == "/api/volume":
            self.handle_volume(data)
        elif path in ("/api/queue/remove", "/api/queue/clear", "/api/skip",
                      "/api/stop", "/api/resume"):
            self.handle_queue_admin(path, data)
        elif path in ("/api/power/reboot", "/api/power/shutdown"):
            self.handle_power(data, path.rsplit("/", 1)[-1])
        else:
            self.send_error(404)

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
        with lock:
            if name in queue:
                result = ({"ok": False, "message": "Already in the queue"}, 409)
            elif latest["status"] != "idle" and latest["playlist"] == name:
                result = ({"ok": False, "message": "That song is playing now"}, 409)
            elif len(queue) >= MAX_QUEUE:
                result = ({"ok": False, "message": "The queue is full"}, 429)
            else:
                queue.append(name)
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
                if name in queue:
                    queue.remove(name)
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
    check_config()
    try:
        load_playlist_config()
    except (OSError, ValueError) as exc:
        raise SystemExit("Playlist configuration error: %s" % exc)
    threading.Thread(target=worker, daemon=True).start()
    print("Song kiosk listening on %s:%d" % (HOST, PORT), flush=True)
    KioskHTTPServer((HOST, PORT), Handler).serve_forever()
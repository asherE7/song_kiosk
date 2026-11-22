#!/usr/bin/env python3
"""Narrow privileged helper for kiosk system-time settings."""
import datetime
import ipaddress
import json
import os
import re
import subprocess
import sys
from pathlib import Path

TIMEDATECTL = "/usr/bin/timedatectl"
SYSTEMCTL = "/usr/bin/systemctl"
TIMESYNC_CONFIG_PATH = Path("/etc/systemd/timesyncd.conf.d/songkiosk.conf")
MAX_INPUT_BYTES = 4096


def validate_timezone(value):
    if (not isinstance(value, str) or len(value) > 128 or
            not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_.+-]+)*", value) or
            ".." in value.split("/")):
        raise ValueError("Invalid time zone")
    if not (Path("/usr/share/zoneinfo") / value).is_file():
        raise ValueError("Time zone is not installed on the kiosk")
    return value


def validate_ntp_server(value):
    if not isinstance(value, str) or len(value) > 253:
        raise ValueError("Invalid NTP server")
    if not value:
        return value
    try:
        ipaddress.ip_address(value)
    except ValueError:
        labels = value.rstrip(".").split(".")
        if (not labels or any(
                not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in labels)):
            raise ValueError("Invalid NTP server")
    return value


def validate_local_time(value):
    if not isinstance(value, str):
        raise ValueError("Enter a manual date and time")
    try:
        parsed = datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M")
    except ValueError as exc:
        raise ValueError("Enter a valid manual date and time") from exc
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def run_command(command):
    return subprocess.run(
        command, check=True, capture_output=True, text=True, timeout=15)


def read_ntp_server():
    try:
        contents = TIMESYNC_CONFIG_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    for line in contents.splitlines():
        if line.startswith("NTP="):
            return validate_ntp_server(line[4:].strip())
    return ""


def get_status():
    result = run_command([
        TIMEDATECTL, "show", "--property=Timezone", "--property=NTP", "--value",
    ])
    values = result.stdout.splitlines()
    if len(values) != 2 or values[1] not in ("yes", "no"):
        raise RuntimeError("Could not read kiosk time status")
    return {
        "timezone": validate_timezone(values[0]),
        "ntp_enabled": values[1] == "yes",
        "ntp_server": read_ntp_server(),
        "local_time": datetime.datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M"),
    }


def write_ntp_server(server):
    TIMESYNC_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    if server:
        temp_path = TIMESYNC_CONFIG_PATH.with_name(TIMESYNC_CONFIG_PATH.name + ".tmp")
        try:
            descriptor = os.open(
                str(temp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            with os.fdopen(descriptor, "w", encoding="utf-8") as config_file:
                config_file.write("[Time]\nNTP=%s\n" % server)
            os.chmod(temp_path, 0o644)
            os.replace(str(temp_path), str(TIMESYNC_CONFIG_PATH))
        except OSError:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass
            raise
    else:
        try:
            TIMESYNC_CONFIG_PATH.unlink()
        except FileNotFoundError:
            pass


def configure(value):
    expected = {
        "action", "timezone", "ntp_server", "ntp_enabled", "local_time",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError("Invalid time settings")
    timezone = validate_timezone(value["timezone"])
    ntp_server = validate_ntp_server(value["ntp_server"])
    ntp_enabled = value["ntp_enabled"]
    if not isinstance(ntp_enabled, bool):
        raise ValueError("NTP enabled must be a boolean")
    local_time = None
    if not ntp_enabled:
        local_time = validate_local_time(value["local_time"])
    elif not ntp_server:
        raise ValueError("Set an NTP server before enabling synchronization")

    run_command([TIMEDATECTL, "set-timezone", timezone])
    write_ntp_server(ntp_server)
    run_command([TIMEDATECTL, "set-ntp", "true" if ntp_enabled else "false"])
    if ntp_enabled:
        run_command([SYSTEMCTL, "restart", "systemd-timesyncd"])
    if local_time is not None:
        run_command([TIMEDATECTL, "set-time", local_time])
    return get_status()


def main():
    if len(sys.argv) != 1:
        raise ValueError("Arguments are not accepted")
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("Request is too large")
    request = json.loads(raw.decode("utf-8"))
    if not isinstance(request, dict):
        raise ValueError("Request must be an object")
    action = request.get("action")
    if action == "status" and set(request) == {"action"}:
        result = get_status()
    elif action == "configure":
        result = configure(request)
    else:
        raise ValueError("Unsupported time action")
    print(json.dumps({"ok": True, "time": result}))


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        print(json.dumps({"ok": False, "message": detail or "System time command failed"}))
        raise SystemExit(1)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError,
            json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "message": str(exc)}))
        raise SystemExit(1)

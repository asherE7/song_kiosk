#!/usr/bin/env bash
# shellcheck shell=bash
# =============================================================================
# Song Kiosk setup.sh
# =============================================================================
#
# One script for a fresh Raspberry Pi OS Trixie Desktop installation. Running
# it without arguments opens this menu:
#
#   1) Install / Update
#   2) Setup / Reconfigure
#   3) Uninstall
#   4) Quit
#
# The Setup submenu provides:
#
#   1) Change credentials and settings
#   2) Repair installation
#   3) Reapply desktop settings
#   4) Back
#
# WHAT "INSTALL / UPDATE" DOES
#   1. Verifies this is Raspberry Pi OS Trixie Desktop with lightdm, labwc,
#      pcmanfm, raspi-config, systemd, and Python 3.
#   2. Installs missing packages: Chromium, curl, tar, ca-certificates,
#      iproute2, and systemd-timesyncd.
#   3. Downloads the runtime files from the Song Kiosk GitHub repository
#      (asherE7/song_kiosk, branch main by default), verifies them, and
#      installs them into /home/<desktop-user>/songkiosk. Only this setup.sh
#      file needs to exist locally. Override the source with --repo/--ref or
#      the SONGKIOSK_REPO/SONGKIOSK_REF environment variables; override the
#      install location with INSTALL_DIR. When the archive contains setup.sh,
#      that copy is installed and linked to /usr/local/bin/kioskconfig, so the
#      command reflects the newest downloaded version; otherwise the running
#      setup.sh is installed instead.
#   4. Creates /etc/songkiosk.env with FPP_URL, FPP credentials, ADMIN_PIN,
#      and optional Tuya smart-outlet settings. The file is root-owned 0600.
#      Optional DJ_HOST, DJ_PORT, and DJ_MAX_AUDIO_MB settings are preserved
#      when present (defaults: 0.0.0.0, 8081, and 200).
#   5. Installs the systemd service and a drop-in that runs it as the desktop
#      user instead of the hardcoded "kiosk" account.
#   6. Installs the clock helper and the narrow sudoers rules for reboot,
#      shutdown, and clock changes.
#   7. Enables desktop autologin, disables labwc screen blanking, adds the
#      Chromium kiosk launcher, and sets the Falcon logo wallpaper.
#   8. Starts the server and verifies http://127.0.0.1:8080/startup-logo.png
#      and the LAN DJ interface on port 8081 (unless DJ_PORT=0).
#
# WHAT "SETUP / RECONFIGURE" DOES
#   * Change credentials rewrites /etc/songkiosk.env and restarts the service.
#     Values supplied in the environment override the saved ones; otherwise
#     pressing Enter keeps each existing setting.
#   * Repair reinstalls missing packages, files, service pieces, sudoers rules,
#     desktop integration, and verifies the running server.
#   * Reapply desktop settings only reapplies autologin, blanking, launcher,
#     and wallpaper settings.
#
# WHAT "UNINSTALL" DOES
#   Uninstall removes everything kiosk-specific:
#     - songkiosk.service and its drop-in
#     - both sudoers drop-ins and the clock helper
#     - the labwc kiosk launcher and the kiosk wallpaper settings
#     - /etc/songkiosk.env
#     - the /usr/local/bin/kioskconfig command
#     - the entire install directory, including playlist/settings/PIN data
#     - the install log and saved setup state
#   It also disables desktop autologin so the Pi returns to a graphical login
#   screen. Shared packages such as Chromium are intentionally left installed.
#   You must type UNINSTALL to confirm.
#
# BEFORE YOU START
#   - Flash Raspberry Pi OS Trixie Desktop (64-bit recommended) and finish the
#     first-boot wizard. Connect the Pi to your network and enable SSH if you
#     want to install remotely.
#   - Have the FPP controller's LAN URL (for example http://192.168.50.141),
#     the FPP username/password, and a private six-digit admin PIN ready.
#   - Tuya API URL, Access ID, Access Secret, Device ID, and optional switch
#     code are only needed for smart-outlet controls. You can skip them.
#
# HOW TO RUN
#   Place setup.sh on the Pi by itself; no other project files are needed.
#
#     curl -fsSL https://raw.githubusercontent.com/asherE7/song_kiosk/main/setup.sh -o setup.sh
#     chmod +x setup.sh
#     sudo ./setup.sh
#
#   The GitHub repository must be public because the Pi downloads the runtime
#   files from it over HTTPS. If you copied setup.sh from Windows or lost the
#   executable bit, run "sudo bash setup.sh".
#
#   Install/Update and Repair install the downloaded copy of this script and
#   create /usr/local/bin/kioskconfig, a symlink to it. After installation the
#   menu can be opened from any directory with:
#
#     sudo kioskconfig
#
#   Each Install/Update or Repair downloads the current runtime files from
#   GitHub, so kioskconfig reflects the newest downloaded setup.sh when the
#   archive includes one. Commands that do not download (credentials, desktop,
#   uninstall) keep using the installed copy.
#
#   Direct commands for automation:
#
#     sudo ./setup.sh install
#     sudo ./setup.sh setup credentials
#     sudo ./setup.sh setup repair
#     sudo ./setup.sh setup desktop
#     sudo ./setup.sh uninstall
#     sudo ./setup.sh --help
#     sudo ./setup.sh --no-reboot install
#     sudo ./setup.sh --ref v1.6-stable install
#     sudo ./setup.sh --repo asherE7/song_kiosk --ref main install
#
#   The script can also be run as "sudo bash setup.sh" if the executable bit
#   was lost while copying from Windows.
#
# ENVIRONMENT OVERRIDES (for unattended installs)
#   KIOSK_USER, INSTALL_DIR, SONGKIOSK_REPO, SONGKIOSK_REF, FPP_URL,
#   FPP_USERNAME, FPP_PASSWORD, ADMIN_PIN, TUYA_API_URL, TUYA_ACCESS_ID,
#   TUYA_ACCESS_SECRET, TUYA_DEVICE_ID, TUYA_SWITCH_CODE, DJ_HOST, DJ_PORT,
#   DJ_MAX_AUDIO_MB.
#
#   Example:
#     sudo FPP_URL=http://192.168.50.141 \
#          FPP_USERNAME=fpp FPP_PASSWORD='secret' \
#          ADMIN_PIN=573924 ./setup.sh install --no-reboot
#
#   SONGKIOSK_REF may be a branch, tag, or commit SHA. An advanced testing
#   override, SONGKIOSK_RUNTIME_URL, replaces the archive URL entirely.
#
#   Avoid putting secrets in shell history where possible. Interactive prompts
#   hide password and PIN input and are safer for one-off installs.
#
# IF YOU COPIED FILES FROM WINDOWS
#   Make sure the script uses Unix line endings. Git should do this through
#   .gitattributes, but a manual copy can still produce CRLF:
#
#     sed -i 's/\r$//' setup.sh
#
# WHAT IS PRESERVED ON RE-RUN
#   Install/Update and Repair preserve /etc/songkiosk.env and the existing
#   playlist_config.json, lights_config.json, settings.json, admin_pin.json,
#   and dj_data.json. Uninstall intentionally deletes them after confirmation.
#
# TROUBLESHOOTING
#   sudo systemctl status songkiosk.service
#   sudo journalctl -u songkiosk.service -n 100 --no-pager
#   curl -fsS http://127.0.0.1:8080/startup-logo.png
#   sudo tail -n 100 /var/log/songkiosk-install.log
#
# SECURITY NOTES
#   - /etc/songkiosk.env contains the FPP password, admin PIN, and optional
#     Tuya secret. It is written root:root mode 0600 and is never printed.
#   - The kiosk server binds only to 127.0.0.1 and is intended only for the
#     Chromium instance on this Pi.
#   - The DJ interface is a separate listener on 0.0.0.0:8081 (DJ_HOST/DJ_PORT)
#     protected by the admin PIN. Set DJ_PORT=0 to disable it or DJ_HOST to a
#     specific address. It is unencrypted HTTP, so use a trusted local network.
#   - The sudoers rules allow only reboot, poweroff, and the fixed clock helper.
#   - Use this kiosk only on a trusted local network.
#
# =============================================================================

set -Eeuo pipefail

SCRIPT_PATH="$(readlink -f -- "${BASH_SOURCE[0]}")"

SERVICE_NAME="songkiosk.service"
ENV_FILE="/etc/songkiosk.env"
UNIT_PATH="/etc/systemd/system/songkiosk.service"
DROPIN_DIR="/etc/systemd/system/songkiosk.service.d"
DROPIN_PATH="$DROPIN_DIR/10-kiosk-user.conf"
SUDOERS_POWER="/etc/sudoers.d/songkiosk-power"
SUDOERS_TIME="/etc/sudoers.d/songkiosk-time"
TIME_HELPER_DST="/usr/local/sbin/songkiosk_time_control.py"
KIOSKCONFIG_PATH="/usr/local/bin/kioskconfig"
TIMESYNCD_DROPIN="/etc/systemd/timesyncd.conf.d/songkiosk.conf"
STATE_DIR="/var/lib/songkiosk"
STATE_FILE="$STATE_DIR/install-state"
LOG_FILE="/var/log/songkiosk-install.log"

DEFAULT_FPP_URL="http://192.168.50.141"
DEFAULT_TUYA_URL="https://openapi.tuyaus.com"
MARKER_NAME=".songkiosk-install"

DEFAULT_REPO="asherE7/song_kiosk"
DEFAULT_REF="main"
RUNTIME_REPO="${SONGKIOSK_REPO:-$DEFAULT_REPO}"
RUNTIME_REF="${SONGKIOSK_REF:-$DEFAULT_REF}"
RUNTIME_ARCHIVE_URL="${SONGKIOSK_RUNTIME_URL:-}"
RUNTIME_DIR=""
RUNTIME_STAGE=""
RUNTIME_SHA256=""
RUNTIME_COMMIT=""
RUNTIME_FILES=(
    "server.py"
    "index.html"
    "dj.html"
    "startup.html"
    "kiosk-start.sh"
    "songkiosk_time_control.py"
    "songkiosk.service"
    "Site Logo Transparent 4.png"
)
RUNTIME_SETUP_SOURCE=""
RUNTIME_SETUP_FROM_ARCHIVE=0

COMMAND=""
SETUP_ACTION=""
NO_REBOOT=0
REBOOT_REQUIRED=0
BACKUP_DIR=""

KIOSK_USER="${KIOSK_USER:-}"
KIOSK_GROUP=""
KIOSK_HOME=""
INSTALL_DIR="${INSTALL_DIR:-}"
EXPLICIT_KIOSK_USER="${KIOSK_USER:-}"
EXPLICIT_INSTALL_DIR="${INSTALL_DIR:-}"

ORIGINAL_ARGS=()

on_error() {
    local status=$? line=$1
    printf '\nERROR: setup.sh failed at line %s (exit %s).\n' "$line" "$status" >&2
    printf 'See %s for details.\n' "$LOG_FILE" >&2
    exit "$status"
}
trap 'on_error $LINENO' ERR

cleanup_runtime_stage() {
    if [[ -n "${RUNTIME_STAGE:-}" && -d "$RUNTIME_STAGE" ]]; then
        rm -rf -- "$RUNTIME_STAGE"
    fi
}
trap cleanup_runtime_stage EXIT

info() {
    printf '%s\n' "$*"
}

warn() {
    printf 'WARNING: %s\n' "$*" >&2
}

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

usage() {
    sed -n '/^# Song Kiosk setup.sh$/,/^set -Eeuo pipefail$/p' "$SCRIPT_PATH" | sed '$d' | sed 's/^# \{0,1\}//' || true
}

parse_args() {
    while (($#)); do
        case "$1" in
            -h|--help)
                usage
                exit 0
                ;;
            --no-reboot)
                NO_REBOOT=1
                shift
                ;;
            --repo)
                (($# >= 2)) || die "--repo requires OWNER/REPO (for example asherE7/song_kiosk)."
                RUNTIME_REPO="$2"
                shift 2
                ;;
            --repo=*)
                RUNTIME_REPO="${1#*=}"
                shift
                ;;
            --ref)
                (($# >= 2)) || die "--ref requires a branch, tag, or commit SHA."
                RUNTIME_REF="$2"
                shift 2
                ;;
            --ref=*)
                RUNTIME_REF="${1#*=}"
                shift
                ;;
            install|update)
                [[ -z "$COMMAND" ]] || die "Only one main action may be supplied."
                COMMAND="install"
                shift
                ;;
            setup|reconfigure)
                [[ -z "$COMMAND" ]] || die "Only one main action may be supplied."
                COMMAND="setup"
                shift
                ;;
            credentials|repair|desktop)
                [[ "$COMMAND" == "setup" ]] || die "Use 'setup credentials', 'setup repair', or 'setup desktop'."
                [[ -z "$SETUP_ACTION" ]] || die "Only one setup action may be supplied."
                SETUP_ACTION="$1"
                shift
                ;;
            uninstall|remove)
                [[ -z "$COMMAND" ]] || die "Only one main action may be supplied."
                COMMAND="uninstall"
                shift
                ;;
            *)
                die "Unknown argument: $1 (try --help)"
                ;;
        esac
    done
}

ensure_root() {
    if [[ $EUID -eq 0 ]]; then
        return 0
    fi
    command -v sudo >/dev/null 2>&1 || die "sudo is required to install the kiosk."
    info "Administrator privileges are required. Re-running setup.sh with sudo..."
    # Re-exec through bash so this also works when the executable bit was
    # lost while copying the project from Windows.
    exec sudo --preserve-env=KIOSK_USER,INSTALL_DIR,SONGKIOSK_REPO,SONGKIOSK_REF,SONGKIOSK_RUNTIME_URL,FPP_URL,FPP_USERNAME,FPP_PASSWORD,ADMIN_PIN,TUYA_API_URL,TUYA_ACCESS_ID,TUYA_ACCESS_SECRET,TUYA_DEVICE_ID,TUYA_SWITCH_CODE,DJ_HOST,DJ_PORT,DJ_MAX_AUDIO_MB -- bash "$SCRIPT_PATH" "$@"
}

init_logging() {
    [[ $EUID -eq 0 ]] || die "setup.sh must run as root."
    command -v tee >/dev/null 2>&1 || die "tee is required."
    mkdir -p "$(dirname "$LOG_FILE")"
    touch "$LOG_FILE"
    chown root:root "$LOG_FILE" 2>/dev/null || true
    chmod 600 "$LOG_FILE"
    exec > >(tee -a "$LOG_FILE") 2>&1
}

load_state() {
    [[ -f "$STATE_FILE" ]] || return 0
    # shellcheck disable=SC1090
    source "$STATE_FILE"
}

save_state() {
    local tmp
    mkdir -p "$STATE_DIR"
    chmod 700 "$STATE_DIR"
    tmp="$STATE_FILE.tmp.$$"
    {
        printf 'KIOSK_USER=%q\n' "$KIOSK_USER"
        printf 'INSTALL_DIR=%q\n' "$INSTALL_DIR"
        printf 'BACKUP_DIR=%q\n' "$BACKUP_DIR"
    } >"$tmp"
    chmod 600 "$tmp"
    mv -f "$tmp" "$STATE_FILE"
}

prepare_state() {
    mkdir -p "$STATE_DIR"
    chmod 700 "$STATE_DIR"
    if [[ -z "${BACKUP_DIR:-}" || ! -d "$BACKUP_DIR" ]]; then
        BACKUP_DIR="$STATE_DIR/backups/initial-$(date +%Y%m%d-%H%M%S)"
        mkdir -p "$BACKUP_DIR"
        chmod 700 "$BACKUP_DIR"
    fi
    save_state
}

detect_existing_install() {
    local file user dir
    for file in "$DROPIN_PATH" "$UNIT_PATH"; do
        [[ -f "$file" ]] || continue
        user="$(sed -n 's/^User=//p' "$file" | tail -n 1)"
        dir="$(sed -n 's/^WorkingDirectory=//p' "$file" | tail -n 1)"
        # Ignore a stale unit that names a user who no longer exists, so a
        # leftover "User=kiosk" unit cannot block a fresh install for the
        # current desktop account.
        if [[ -n "$user" ]] && ! id "$user" >/dev/null 2>&1; then
            continue
        fi
        if [[ -z "$EXPLICIT_KIOSK_USER" && -n "$user" ]]; then
            KIOSK_USER="$user"
        fi
        if [[ -z "$EXPLICIT_INSTALL_DIR" && -n "$dir" ]]; then
            INSTALL_DIR="$dir"
        fi
        if [[ -n "${KIOSK_USER:-}" ]]; then
            return 0
        fi
    done
    return 0
}

resolve_kiosk_user() {
    if [[ -z "${KIOSK_USER:-}" ]]; then
        detect_existing_install
    fi
    if [[ -z "${KIOSK_USER:-}" ]]; then
        KIOSK_USER="${SUDO_USER:-}"
    fi
    if [[ -z "${KIOSK_USER:-}" || "$KIOSK_USER" == "root" ]]; then
        KIOSK_USER="$(getent passwd 1000 | cut -d: -f1)"
    fi
    [[ -n "${KIOSK_USER:-}" ]] || die "Could not determine the desktop user. Set KIOSK_USER or run this from the desktop account with sudo."
    id "$KIOSK_USER" >/dev/null 2>&1 || die "The user '$KIOSK_USER' does not exist."
    KIOSK_USER="$(id -un "$KIOSK_USER")"
    KIOSK_GROUP="$(id -gn "$KIOSK_USER")"
    KIOSK_HOME="$(getent passwd "$KIOSK_USER" | cut -d: -f6)"
    [[ -n "$KIOSK_HOME" && -d "$KIOSK_HOME" ]] || die "Could not find the home directory for '$KIOSK_USER'."

    if [[ -z "${INSTALL_DIR:-}" ]]; then
        INSTALL_DIR="$KIOSK_HOME/songkiosk"
    fi
    [[ "$INSTALL_DIR" == /* ]] || die "INSTALL_DIR must be an absolute path."
    INSTALL_DIR="$(realpath -m -- "$INSTALL_DIR")"
    [[ "$INSTALL_DIR" != "/" ]] || die "INSTALL_DIR cannot be /."
    [[ "$INSTALL_DIR" != "$KIOSK_HOME" ]] || die "INSTALL_DIR cannot be the user's home directory."
    if [[ "$INSTALL_DIR" == *[!A-Za-z0-9/._-]* ]]; then
        die "INSTALL_DIR may only contain letters, digits, '/', '.', '_' and '-' (no spaces or shell metacharacters)."
    fi
}

validate_runtime_source() {
    [[ "$RUNTIME_REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || \
        die "Invalid repository '$RUNTIME_REPO'. Use OWNER/REPO, for example asherE7/song_kiosk."
    [[ -n "$RUNTIME_REF" ]] || die "--ref may not be empty."
    [[ "$RUNTIME_REF" =~ ^[A-Za-z0-9._/-]+$ ]] || \
        die "Invalid ref '$RUNTIME_REF'. Use a branch, tag, or commit SHA."
    [[ "$RUNTIME_REF" != *..* && "$RUNTIME_REF" != -* ]] || die "Invalid ref '$RUNTIME_REF'."
    if [[ -z "$RUNTIME_ARCHIVE_URL" ]]; then
        RUNTIME_ARCHIVE_URL="https://github.com/$RUNTIME_REPO/archive/$RUNTIME_REF.tar.gz"
    fi
    [[ "$RUNTIME_ARCHIVE_URL" =~ ^https?://[^[:space:]]+$ ]] || die "Invalid runtime archive URL."
    case "$RUNTIME_ARCHIVE_URL" in
        https://*) ;;
        http://127.0.0.1[:/]*|http://localhost[:/]*) warn "Downloading runtime files over plain HTTP from a local test server." ;;
        *) die "The runtime archive URL must use HTTPS." ;;
    esac
    command -v curl >/dev/null 2>&1 || die "curl is required to download the runtime files."
    command -v tar >/dev/null 2>&1 || die "tar is required to unpack the runtime files."
    command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required to verify the runtime files."
    command -v od >/dev/null 2>&1 || die "od is required to verify the runtime files."
}

log_runtime_source() {
    local json="" line
    RUNTIME_COMMIT=""
    [[ "$RUNTIME_REF" =~ ^[A-Za-z0-9._-]+$ ]] || return 0
    json="$(curl -fsSL --connect-timeout 3 --max-time 5 \
        "https://api.github.com/repos/$RUNTIME_REPO/commits/$RUNTIME_REF" 2>/dev/null || true)"
    [[ -n "$json" ]] || return 0
    while IFS= read -r line; do
        if [[ "$line" =~ \"sha\":[[:space:]]*\"([0-9a-f]{40})\" ]]; then
            RUNTIME_COMMIT="${BASH_REMATCH[1]}"
            break
        fi
    done <<<"$json"
}

validate_runtime_files() {
    local file logo_magic
    [[ -n "$RUNTIME_DIR" && -d "$RUNTIME_DIR" ]] || die "Internal error: the runtime files were not unpacked."
    for file in "${RUNTIME_FILES[@]}"; do
        [[ -f "$RUNTIME_DIR/$file" ]] || die "The downloaded archive is missing '$file'."
        [[ -s "$RUNTIME_DIR/$file" ]] || die "The downloaded '$file' is empty."
    done

    python3 -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$RUNTIME_DIR/server.py" || \
        die "The downloaded server.py failed the Python syntax check."
    python3 -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$RUNTIME_DIR/songkiosk_time_control.py" || \
        die "The downloaded songkiosk_time_control.py failed the Python syntax check."
    bash -n "$RUNTIME_DIR/kiosk-start.sh" || die "The downloaded kiosk-start.sh failed the shell syntax check."

    if [[ -f "$RUNTIME_DIR/setup.sh" && -s "$RUNTIME_DIR/setup.sh" ]]; then
        bash -n "$RUNTIME_DIR/setup.sh" || die "The downloaded setup.sh failed the shell syntax check."
        RUNTIME_SETUP_SOURCE="$RUNTIME_DIR/setup.sh"
        RUNTIME_SETUP_FROM_ARCHIVE=1
    else
        warn "The downloaded archive does not contain setup.sh; installing the running setup.sh instead."
        bash -n "$SCRIPT_PATH" || die "The running setup.sh failed the shell syntax check."
        RUNTIME_SETUP_SOURCE="$SCRIPT_PATH"
        RUNTIME_SETUP_FROM_ARCHIVE=0
    fi

    grep -qi '<html' "$RUNTIME_DIR/index.html" || die "The downloaded index.html does not look like an HTML page."
    grep -qi '<html' "$RUNTIME_DIR/dj.html" || die "The downloaded dj.html does not look like an HTML page."
    grep -qi '<html' "$RUNTIME_DIR/startup.html" || die "The downloaded startup.html does not look like an HTML page."
    grep -q '^\[Service\]' "$RUNTIME_DIR/songkiosk.service" && \
        grep -q '^ExecStart=' "$RUNTIME_DIR/songkiosk.service" || \
        die "The downloaded songkiosk.service does not look like a systemd service."
    logo_magic="$(od -An -tx1 -N8 "$RUNTIME_DIR/Site Logo Transparent 4.png" | tr -d ' \n')"
    [[ "$logo_magic" == "89504e470d0a1a0a" ]] || die "The downloaded logo is not a PNG file."
}

fetch_runtime() {
    local archive magic
    validate_runtime_source

    info "Downloading runtime files from $RUNTIME_ARCHIVE_URL"
    RUNTIME_STAGE="$(mktemp -d "${TMPDIR:-/var/tmp}/songkiosk-runtime.XXXXXX")"
    chmod 700 "$RUNTIME_STAGE"
    archive="$RUNTIME_STAGE/runtime.tar.gz"

    if ! curl -fsSL --retry 3 --retry-delay 2 --connect-timeout 10 --max-time 300 \
        --output "$archive" -- "$RUNTIME_ARCHIVE_URL"; then
        die "Could not download the runtime files from $RUNTIME_ARCHIVE_URL. Confirm https://github.com/$RUNTIME_REPO is public and the ref '$RUNTIME_REF' exists, then check the Pi's network connection."
    fi
    [[ -s "$archive" ]] || die "The downloaded runtime archive is empty."
    magic="$(od -An -tx1 -N2 "$archive" | tr -d ' \n')"
    [[ "$magic" == "1f8b" ]] || \
        die "The downloaded runtime archive is not a gzip file. The repository or ref may not be public."
    RUNTIME_SHA256="$(sha256sum "$archive" | awk '{print $1}')"
    [[ -n "$RUNTIME_SHA256" ]] || die "Could not checksum the downloaded runtime archive."

    mkdir -p "$RUNTIME_STAGE/runtime"
    chmod 700 "$RUNTIME_STAGE/runtime"
    if ! tar -xzf "$archive" -C "$RUNTIME_STAGE/runtime" \
        --strip-components=1 --no-same-owner --no-same-permissions; then
        die "Could not unpack the runtime archive."
    fi
    RUNTIME_DIR="$RUNTIME_STAGE/runtime"
    validate_runtime_files
    log_runtime_source

    info "Verified runtime files: $RUNTIME_REPO@$RUNTIME_REF (sha256 $RUNTIME_SHA256)"
    if [[ -n "$RUNTIME_COMMIT" ]]; then
        info "Resolved commit: $RUNTIME_COMMIT"
    fi
}

detect_os() {
    if [[ ! -f /etc/rpi-issue ]] && ! grep -qi '^ID=raspbian' /etc/os-release 2>/dev/null; then
        die "This installer targets Raspberry Pi OS."
    fi
    if ! grep -Eq '^VERSION_CODENAME=trixie' /etc/os-release 2>/dev/null && \
       [[ "$(cut -d. -f1 /etc/debian_version 2>/dev/null || true)" != "13" ]]; then
        die "Raspberry Pi OS Trixie Desktop is required. Older Bookworm/X11 installs are not supported by this script."
    fi
    [[ -e /etc/init.d/lightdm ]] || die "lightdm was not found. Use a Raspberry Pi OS Desktop image, not Lite."
    command -v labwc >/dev/null 2>&1 || die "labwc was not found. Use Raspberry Pi OS Trixie Desktop."
    command -v pcmanfm >/dev/null 2>&1 || die "pcmanfm was not found. Use Raspberry Pi OS Trixie Desktop."
    command -v raspi-config >/dev/null 2>&1 || die "raspi-config was not found."
    [[ -x /usr/bin/systemctl ]] || die "/usr/bin/systemctl was not found. server.py expects that path."
    [[ -x /usr/bin/timedatectl ]] || die "/usr/bin/timedatectl was not found. The clock helper expects that path."
    [[ -x /usr/bin/python3 ]] || die "/usr/bin/python3 was not found."
    command -v sudo >/dev/null 2>&1 || die "sudo was not found."
    command -v visudo >/dev/null 2>&1 || die "visudo was not found."
}

install_packages() {
    export DEBIAN_FRONTEND=noninteractive
    info "Updating package lists..."
    apt-get update
    info "Installing required packages..."
    apt-get install -y curl ca-certificates tar gzip python3 iproute2 systemd-timesyncd
    if ! command -v chromium >/dev/null 2>&1 && ! command -v chromium-browser >/dev/null 2>&1; then
        info "Installing Chromium..."
        apt-get install -y chromium || apt-get install -y chromium-browser || die "Could not install Chromium."
    fi
    command -v chromium >/dev/null 2>&1 || command -v chromium-browser >/dev/null 2>&1 || \
        die "Chromium is not installed after package installation."
    command -v curl >/dev/null 2>&1 || die "curl is missing after package installation."
    command -v tar >/dev/null 2>&1 || die "tar is missing after package installation."
    command -v gzip >/dev/null 2>&1 || die "gzip is missing after package installation."
    command -v ss >/dev/null 2>&1 || die "ss is missing after package installation."
    systemctl enable --now systemd-timesyncd >/dev/null 2>&1 || warn "Could not enable systemd-timesyncd; clock synchronization may be unavailable."
}

read_env_value() {
    local key=$1 line value
    [[ -f "$ENV_FILE" ]] || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" == "$key="* ]] || continue
        value="${line#*=}"
        if [[ ${#value} -ge 2 && "$value" == \"*\" && "$value" == *\" ]]; then
            value="${value:1:${#value}-2}"
            value="${value//\\\\/\\}"
            value="${value//\\\"/\"}"
            value="${value//\\\$/\$}"
            value="${value//\\\`/\`}"
        elif [[ ${#value} -ge 2 && "$value" == \'*\' && "$value" == *\' ]]; then
            value="${value:1:${#value}-2}"
        fi
        printf '%s' "$value"
        return 0
    done <"$ENV_FILE"
    return 1
}

load_env_values() {
    CUR_FPP_URL="$(read_env_value FPP_URL || true)"
    CUR_FPP_USERNAME="$(read_env_value FPP_USERNAME || true)"
    CUR_FPP_PASSWORD="$(read_env_value FPP_PASSWORD || true)"
    CUR_ADMIN_PIN="$(read_env_value ADMIN_PIN || true)"
    CUR_TUYA_API_URL="$(read_env_value TUYA_API_URL || true)"
    CUR_TUYA_ACCESS_ID="$(read_env_value TUYA_ACCESS_ID || true)"
    CUR_TUYA_ACCESS_SECRET="$(read_env_value TUYA_ACCESS_SECRET || true)"
    CUR_TUYA_DEVICE_ID="$(read_env_value TUYA_DEVICE_ID || true)"
    CUR_TUYA_SWITCH_CODE="$(read_env_value TUYA_SWITCH_CODE || true)"
    CUR_DJ_HOST="$(read_env_value DJ_HOST || true)"
    CUR_DJ_PORT="$(read_env_value DJ_PORT || true)"
    CUR_DJ_MAX_AUDIO_MB="$(read_env_value DJ_MAX_AUDIO_MB || true)"
}

env_complete() {
    [[ -n "${CUR_FPP_USERNAME:-}" && -n "${CUR_FPP_PASSWORD:-}" ]] || return 1
    if [[ -z "${CUR_ADMIN_PIN:-}" && ! -f "$INSTALL_DIR/admin_pin.json" ]]; then
        return 1
    fi
    return 0
}

env_quote() {
    local value=$1
    if [[ "$value" == *$'\n'* || "$value" == *$'\r'* ]]; then
        die "Environment values may not contain newlines."
    fi
    if [[ "$value" != *"'"* ]]; then
        printf "'%s'" "$value"
        return 0
    fi
    value="${value//\\/\\\\}"
    value="${value//\"/\\\"}"
    value="${value//\$/\\$}"
    value="${value//\`/\\\`}"
    printf '"%s"' "$value"
}

normalize_url() {
    local __var=$1 url
    url="${!__var}"
    url="${url%/}"
    [[ "$url" =~ ^https?://[^/[:space:]]+(/[^[:space:]]*)?$ ]] || die "Invalid URL: $url"
    printf -v "$__var" '%s' "$url"
}

validate_pin() {
    local pin=$1
    [[ "$pin" =~ ^[0-9]{6}$ ]] || die "The admin PIN must be exactly six digits."
    case "$pin" in
        100713|123456|000000)
            die "That admin PIN is a known default. Choose a private six-digit PIN."
            ;;
    esac
}

prompt_value() {
    local __var=$1 text=$2 default=${3:-} input
    if [[ ! -t 0 ]]; then
        [[ -n "$default" ]] || die "No terminal is available for '$text'. Set the matching environment variable."
        printf -v "$__var" '%s' "$default"
        return 0
    fi
    if [[ -n "$default" ]]; then
        read -r -p "$text [$default]: " input || die "Input cancelled."
        input="${input:-$default}"
    else
        read -r -p "$text: " input || die "Input cancelled."
        [[ -n "$input" ]] || die "$text is required."
    fi
    printf -v "$__var" '%s' "$input"
}

prompt_optional() {
    local __var=$1 text=$2 default=${3:-} input
    if [[ ! -t 0 ]]; then
        printf -v "$__var" '%s' "$default"
        return 0
    fi
    read -r -p "$text [$default]: " input || die "Input cancelled."
    printf -v "$__var" '%s' "${input:-$default}"
}

prompt_secret() {
    local __var=$1 text=$2 input
    [[ -t 0 ]] || die "No terminal is available for '$text'. Set the matching environment variable."
    read -rs -p "$text: " input || die "Input cancelled."
    printf '\n'
    [[ -n "$input" ]] || die "$text is required."
    printf -v "$__var" '%s' "$input"
}

prompt_keep_secret() {
    local __var=$1 text=$2 current=$3 answer
    if [[ -n "$current" ]]; then
        if [[ ! -t 0 ]]; then
            printf -v "$__var" '%s' "$current"
            return 0
        fi
        read -r -p "Keep the existing $text? [Y/n]: " answer || die "Input cancelled."
        if [[ ! "$answer" =~ ^[Nn] ]]; then
            printf -v "$__var" '%s' "$current"
            return 0
        fi
    fi
    prompt_secret "$__var" "$text"
}

prompt_yes_no() {
    local text=$1 default=${2:-n} answer
    if [[ ! -t 0 ]]; then
        [[ "$default" == "y" ]]
        return
    fi
    if [[ "$default" == "y" ]]; then
        read -r -p "$text [Y/n]: " answer || die "Input cancelled."
        answer="${answer:-y}"
    else
        read -r -p "$text [y/N]: " answer || die "Input cancelled."
        answer="${answer:-n}"
    fi
    [[ "$answer" =~ ^[Yy] ]]
}

collect_config() {
    local mode=$1 prefer_env=${2:-0} pin_confirm pin_entered=0

    # Reload from disk so repeated menu actions never reuse stale values.
    load_env_values

    if ((prefer_env)); then
        # "Setup / Change credentials" lets explicit environment values win.
        CFG_FPP_URL="${FPP_URL-${CUR_FPP_URL:-$DEFAULT_FPP_URL}}"
        CFG_FPP_USERNAME="${FPP_USERNAME-${CUR_FPP_USERNAME:-}}"
        CFG_FPP_PASSWORD="${FPP_PASSWORD-${CUR_FPP_PASSWORD:-}}"
        CFG_ADMIN_PIN="${ADMIN_PIN-${CUR_ADMIN_PIN:-}}"
        CFG_TUYA_API_URL="${TUYA_API_URL-${CUR_TUYA_API_URL:-}}"
        CFG_TUYA_ACCESS_ID="${TUYA_ACCESS_ID-${CUR_TUYA_ACCESS_ID:-}}"
        CFG_TUYA_ACCESS_SECRET="${TUYA_ACCESS_SECRET-${CUR_TUYA_ACCESS_SECRET:-}}"
        CFG_TUYA_DEVICE_ID="${TUYA_DEVICE_ID-${CUR_TUYA_DEVICE_ID:-}}"
        CFG_TUYA_SWITCH_CODE="${TUYA_SWITCH_CODE-${CUR_TUYA_SWITCH_CODE:-}}"
        CFG_DJ_HOST="${DJ_HOST-${CUR_DJ_HOST:-}}"
        CFG_DJ_PORT="${DJ_PORT-${CUR_DJ_PORT:-}}"
        CFG_DJ_MAX_AUDIO_MB="${DJ_MAX_AUDIO_MB-${CUR_DJ_MAX_AUDIO_MB:-}}"
    else
        # Install/update preserves the existing file and only fills blanks.
        CFG_FPP_URL="${CUR_FPP_URL:-${FPP_URL:-$DEFAULT_FPP_URL}}"
        CFG_FPP_USERNAME="${CUR_FPP_USERNAME:-${FPP_USERNAME:-}}"
        CFG_FPP_PASSWORD="${CUR_FPP_PASSWORD:-${FPP_PASSWORD:-}}"
        CFG_ADMIN_PIN="${CUR_ADMIN_PIN:-${ADMIN_PIN:-}}"
        CFG_TUYA_API_URL="${CUR_TUYA_API_URL:-${TUYA_API_URL:-}}"
        CFG_TUYA_ACCESS_ID="${CUR_TUYA_ACCESS_ID:-${TUYA_ACCESS_ID:-}}"
        CFG_TUYA_ACCESS_SECRET="${CUR_TUYA_ACCESS_SECRET:-${TUYA_ACCESS_SECRET:-}}"
        CFG_TUYA_DEVICE_ID="${CUR_TUYA_DEVICE_ID:-${TUYA_DEVICE_ID:-}}"
        CFG_TUYA_SWITCH_CODE="${CUR_TUYA_SWITCH_CODE:-${TUYA_SWITCH_CODE:-}}"
        CFG_DJ_HOST="${CUR_DJ_HOST:-${DJ_HOST:-}}"
        CFG_DJ_PORT="${CUR_DJ_PORT:-${DJ_PORT:-}}"
        CFG_DJ_MAX_AUDIO_MB="${CUR_DJ_MAX_AUDIO_MB:-${DJ_MAX_AUDIO_MB:-}}"
    fi

    if [[ "$mode" == "fresh" || "$mode" == "edit" ]]; then
        if [[ -t 0 ]]; then
            prompt_value CFG_FPP_URL "FPP controller URL" "$CFG_FPP_URL"
            prompt_value CFG_FPP_USERNAME "FPP username" "$CFG_FPP_USERNAME"
            prompt_keep_secret CFG_FPP_PASSWORD "FPP password" "$CFG_FPP_PASSWORD"
            if [[ -n "${CUR_ADMIN_PIN:-}" ]]; then
                prompt_keep_secret CFG_ADMIN_PIN "admin PIN (six digits)" "$CFG_ADMIN_PIN"
                if [[ "$CFG_ADMIN_PIN" != "$CUR_ADMIN_PIN" ]]; then
                    pin_entered=1
                fi
            elif [[ -n "$CFG_ADMIN_PIN" ]]; then
                # Use ADMIN_PIN from the environment without prompting again.
                :
            elif [[ -f "$INSTALL_DIR/admin_pin.json" ]]; then
                info "Keeping the PIN stored in $INSTALL_DIR/admin_pin.json."
            else
                prompt_secret CFG_ADMIN_PIN "admin PIN (six digits)"
                pin_entered=1
            fi
            if ((pin_entered)); then
                prompt_secret pin_confirm "Confirm admin PIN"
                [[ "$pin_confirm" == "$CFG_ADMIN_PIN" ]] || die "The PIN entries did not match."
            fi

            if [[ -n "$CFG_TUYA_DEVICE_ID" ]]; then
                if ! prompt_yes_no "Keep the existing Tuya smart-outlet settings?" y; then
                    if prompt_yes_no "Configure new Tuya credentials? Answer no to disable outlet controls." n; then
                        prompt_value CFG_TUYA_API_URL "Tuya API URL" "${CFG_TUYA_API_URL:-$DEFAULT_TUYA_URL}"
                        prompt_value CFG_TUYA_ACCESS_ID "Tuya Access ID" "$CFG_TUYA_ACCESS_ID"
                        prompt_keep_secret CFG_TUYA_ACCESS_SECRET "Tuya Access Secret" "$CFG_TUYA_ACCESS_SECRET"
                        prompt_value CFG_TUYA_DEVICE_ID "Tuya device ID" "$CFG_TUYA_DEVICE_ID"
                        prompt_optional CFG_TUYA_SWITCH_CODE "Tuya switch code (optional)" "$CFG_TUYA_SWITCH_CODE"
                    else
                        CFG_TUYA_API_URL=""
                        CFG_TUYA_ACCESS_ID=""
                        CFG_TUYA_ACCESS_SECRET=""
                        CFG_TUYA_DEVICE_ID=""
                        CFG_TUYA_SWITCH_CODE=""
                    fi
                fi
            elif prompt_yes_no "Configure Tuya smart-outlet credentials now?" n; then
                prompt_value CFG_TUYA_API_URL "Tuya API URL" "$DEFAULT_TUYA_URL"
                prompt_value CFG_TUYA_ACCESS_ID "Tuya Access ID" ""
                prompt_secret CFG_TUYA_ACCESS_SECRET "Tuya Access Secret"
                prompt_value CFG_TUYA_DEVICE_ID "Tuya device ID" ""
                prompt_optional CFG_TUYA_SWITCH_CODE "Tuya switch code (optional)" ""
            else
                CFG_TUYA_API_URL=""
                CFG_TUYA_ACCESS_ID=""
                CFG_TUYA_ACCESS_SECRET=""
                CFG_TUYA_DEVICE_ID=""
                CFG_TUYA_SWITCH_CODE=""
            fi
        fi
    fi

    normalize_url CFG_FPP_URL
    [[ -n "$CFG_FPP_USERNAME" ]] || die "FPP username is required."
    [[ -n "$CFG_FPP_PASSWORD" ]] || die "FPP password is required."
    if [[ -n "$CFG_ADMIN_PIN" ]]; then
        validate_pin "$CFG_ADMIN_PIN"
    elif [[ ! -f "$INSTALL_DIR/admin_pin.json" ]]; then
        die "An admin PIN is required."
    fi

    if [[ -n "$CFG_TUYA_API_URL" || -n "$CFG_TUYA_ACCESS_ID" || -n "$CFG_TUYA_ACCESS_SECRET" || -n "$CFG_TUYA_DEVICE_ID" ]]; then
        CFG_TUYA_API_URL="${CFG_TUYA_API_URL:-$DEFAULT_TUYA_URL}"
        normalize_url CFG_TUYA_API_URL
        [[ -n "$CFG_TUYA_ACCESS_ID" ]] || die "Tuya Access ID is required when Tuya is configured."
        [[ -n "$CFG_TUYA_ACCESS_SECRET" ]] || die "Tuya Access Secret is required when Tuya is configured."
        [[ -n "$CFG_TUYA_DEVICE_ID" ]] || die "Tuya device ID is required when Tuya is configured."
    fi

    if [[ -n "$CFG_DJ_HOST" ]]; then
        [[ "$CFG_DJ_HOST" =~ ^[A-Za-z0-9.:-]+$ ]] || die "DJ_HOST must be a bind address such as 0.0.0.0 or 127.0.0.1."
    fi
    if [[ -n "$CFG_DJ_PORT" ]]; then
        [[ "$CFG_DJ_PORT" =~ ^(0|[1-9][0-9]{0,4})$ ]] || die "DJ_PORT must be a whole number between 0 and 65535."
        (( CFG_DJ_PORT == 0 || (CFG_DJ_PORT >= 1 && CFG_DJ_PORT <= 65535) )) || die "DJ_PORT must be a whole number between 0 and 65535."
        (( CFG_DJ_PORT != 8080 )) || die "DJ_PORT cannot be 8080 because the kiosk already uses that port."
    fi
    if [[ -n "$CFG_DJ_MAX_AUDIO_MB" ]]; then
        [[ "$CFG_DJ_MAX_AUDIO_MB" =~ ^[0-9]{1,4}$ ]] || die "DJ_MAX_AUDIO_MB must be a whole number between 1 and 2048."
        (( CFG_DJ_MAX_AUDIO_MB >= 1 && CFG_DJ_MAX_AUDIO_MB <= 2048 )) || die "DJ_MAX_AUDIO_MB must be a whole number between 1 and 2048."
    fi
}

write_env_file() {
    local tmp
    if [[ -n "${BACKUP_DIR:-}" && -f "$ENV_FILE" ]]; then
        backup_path_once "$ENV_FILE"
    fi
    tmp="$(umask 077; mktemp "$ENV_FILE.XXXXXX")"
    {
        printf '# Song Kiosk environment. Managed by setup.sh; keep this file private.\n'
        printf 'FPP_URL=%s\n' "$(env_quote "$CFG_FPP_URL")"
        printf 'FPP_USERNAME=%s\n' "$(env_quote "$CFG_FPP_USERNAME")"
        printf 'FPP_PASSWORD=%s\n' "$(env_quote "$CFG_FPP_PASSWORD")"
        if [[ -n "$CFG_ADMIN_PIN" ]]; then
            printf 'ADMIN_PIN=%s\n' "$(env_quote "$CFG_ADMIN_PIN")"
        fi
        if [[ -n "$CFG_TUYA_API_URL" ]]; then
            printf 'TUYA_API_URL=%s\n' "$(env_quote "$CFG_TUYA_API_URL")"
            printf 'TUYA_ACCESS_ID=%s\n' "$(env_quote "$CFG_TUYA_ACCESS_ID")"
            printf 'TUYA_ACCESS_SECRET=%s\n' "$(env_quote "$CFG_TUYA_ACCESS_SECRET")"
            printf 'TUYA_DEVICE_ID=%s\n' "$(env_quote "$CFG_TUYA_DEVICE_ID")"
            if [[ -n "$CFG_TUYA_SWITCH_CODE" ]]; then
                printf 'TUYA_SWITCH_CODE=%s\n' "$(env_quote "$CFG_TUYA_SWITCH_CODE")"
            fi
        fi
        if [[ -n "$CFG_DJ_HOST" ]]; then
            printf 'DJ_HOST=%s\n' "$(env_quote "$CFG_DJ_HOST")"
        fi
        if [[ -n "$CFG_DJ_PORT" ]]; then
            printf 'DJ_PORT=%s\n' "$(env_quote "$CFG_DJ_PORT")"
        fi
        if [[ -n "$CFG_DJ_MAX_AUDIO_MB" ]]; then
            printf 'DJ_MAX_AUDIO_MB=%s\n' "$(env_quote "$CFG_DJ_MAX_AUDIO_MB")"
        fi
    } >"$tmp"
    chown root:root "$tmp"
    chmod 600 "$tmp"
    mv -f "$tmp" "$ENV_FILE"
    info "Wrote $ENV_FILE (root:root, 0600)."
}

ensure_fpp_url() {
    if [[ -f "$ENV_FILE" && -n "$(read_env_value FPP_URL || true)" ]]; then
        return 0
    fi
    local url="${FPP_URL:-}"
    if [[ -z "$url" ]]; then
        if [[ -t 0 ]]; then
            prompt_value url "FPP controller URL" "$DEFAULT_FPP_URL"
        else
            die "FPP_URL is missing from $ENV_FILE. Set the FPP_URL environment variable and re-run."
        fi
    fi
    normalize_url url
    if [[ -n "${BACKUP_DIR:-}" && -f "$ENV_FILE" ]]; then
        backup_path_once "$ENV_FILE"
    fi
    if [[ -s "$ENV_FILE" ]]; then
        printf '\n' >>"$ENV_FILE"
    fi
    printf 'FPP_URL=%s\n' "$(env_quote "$url")" >>"$ENV_FILE"
    chown root:root "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    info "Added FPP_URL to $ENV_FILE."
}

backup_path_once() {
    local path=$1 rel dest
    [[ -n "${BACKUP_DIR:-}" ]] || die "Internal error: backup directory was not prepared."
    [[ -e "$path" ]] || return 0
    rel="${path#/}"
    dest="$BACKUP_DIR/$rel"
    [[ -e "$dest" ]] && return 0
    mkdir -p "$(dirname "$dest")"
    cp -a -- "$path" "$dest"
}

restore_path() {
    local path=$1 rel src
    if [[ -z "${BACKUP_DIR:-}" ]]; then
        rm -rf -- "$path"
        return 0
    fi
    rel="${path#/}"
    src="$BACKUP_DIR/$rel"
    if [[ -e "$src" ]]; then
        mkdir -p "$(dirname "$path")"
        cp -a -- "$src" "$path"
    else
        rm -rf -- "$path"
    fi
}

install_runtime_files() {
    local file src dst mode tmp
    [[ -n "$RUNTIME_DIR" && -d "$RUNTIME_DIR" ]] || die "Internal error: the runtime files were not downloaded."

    install -d -o "$KIOSK_USER" -g "$KIOSK_GROUP" -m 755 "$INSTALL_DIR"
    chown "$KIOSK_USER:$KIOSK_GROUP" "$INSTALL_DIR"
    chmod 755 "$INSTALL_DIR"
    {
        printf 'Installed by setup.sh on %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')"
        printf 'Source: https://github.com/%s\n' "$RUNTIME_REPO"
        printf 'Ref: %s\n' "$RUNTIME_REF"
        if [[ -n "$RUNTIME_COMMIT" ]]; then
            printf 'Commit: %s\n' "$RUNTIME_COMMIT"
        fi
        if ((RUNTIME_SETUP_FROM_ARCHIVE)); then
            printf 'Setup script: downloaded\n'
        else
            printf 'Setup script: running copy\n'
        fi
        printf 'Archive sha256: %s\n' "$RUNTIME_SHA256"
    } >"$INSTALL_DIR/$MARKER_NAME"
    chown "$KIOSK_USER:$KIOSK_GROUP" "$INSTALL_DIR/$MARKER_NAME"
    chmod 644 "$INSTALL_DIR/$MARKER_NAME"

    for file in "${RUNTIME_FILES[@]}"; do
        src="$RUNTIME_DIR/$file"
        dst="$INSTALL_DIR/$file"
        mode=644
        [[ "$file" == "kiosk-start.sh" ]] && mode=755
        install -o "$KIOSK_USER" -g "$KIOSK_GROUP" -m "$mode" -- "$src" "$dst"
        if [[ "$file" != *.png ]]; then
            sed -i 's/\r$//' "$dst"
        fi
        # sed -i replaces the file, so restore ownership and mode afterwards.
        chown "$KIOSK_USER:$KIOSK_GROUP" "$dst"
        chmod "$mode" "$dst"
    done

    # Install the setup.sh used by future kioskconfig runs. Prefer the
    # downloaded copy; fall back to the running script when the archive does
    # not contain one (for example, an older branch that predates setup.sh).
    src="$RUNTIME_SETUP_SOURCE"
    dst="$INSTALL_DIR/setup.sh"
    [[ -n "$src" && -f "$src" ]] || die "Internal error: no setup.sh is available to install."
    if [[ "$(realpath -m -- "$src")" != "$(realpath -m -- "$dst")" ]]; then
        # This file may be the running copy when invoked through kioskconfig.
        # Write a replacement and rename it into place so the running bash
        # process keeps its original inode.
        if [[ -f "$dst" ]]; then
            backup_path_once "$dst"
        fi
        tmp="$(mktemp "$INSTALL_DIR/.setup.sh.XXXXXX")"
        install -o "$KIOSK_USER" -g "$KIOSK_GROUP" -m 755 -- "$src" "$tmp"
        sed -i 's/\r$//' "$tmp"
        chown "$KIOSK_USER:$KIOSK_GROUP" "$tmp"
        chmod 755 "$tmp"
        mv -f -- "$tmp" "$dst"
    fi
    if ((RUNTIME_SETUP_FROM_ARCHIVE)); then
        info "Installed setup.sh from $RUNTIME_REPO@$RUNTIME_REF."
    else
        info "Installed the running setup.sh for kioskconfig."
    fi

    chmod 755 "$INSTALL_DIR/kiosk-start.sh"
    chown "$KIOSK_USER:$KIOSK_GROUP" "$INSTALL_DIR/kiosk-start.sh"

    python3 -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$INSTALL_DIR/server.py"
    python3 -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$INSTALL_DIR/songkiosk_time_control.py"
    bash -n "$INSTALL_DIR/kiosk-start.sh"
    bash -n "$INSTALL_DIR/setup.sh"

    for file in playlist_config.json lights_config.json settings.json admin_pin.json dj_data.json; do
        if [[ -f "$INSTALL_DIR/$file" ]]; then
            python3 -c 'import json, sys; json.load(open(sys.argv[1], encoding="utf-8"))' "$INSTALL_DIR/$file" || \
                die "Existing $INSTALL_DIR/$file is not valid JSON. Fix or remove it before re-running."
            chown "$KIOSK_USER:$KIOSK_GROUP" "$INSTALL_DIR/$file"
        fi
    done
}

install_launcher() {
    local target="$INSTALL_DIR/setup.sh"
    local bin_dir
    [[ -f "$target" ]] || return 0
    [[ -x "$target" ]] || chmod 755 "$target"
    backup_path_once "$KIOSKCONFIG_PATH"
    bin_dir="$(dirname "$KIOSKCONFIG_PATH")"
    [[ -d "$bin_dir" ]] || install -d -o root -g root -m 755 "$bin_dir"
    ln -sfn -- "$target" "$KIOSKCONFIG_PATH"
    chown -h root:root "$KIOSKCONFIG_PATH"
    if [[ ! -x "$KIOSKCONFIG_PATH" ]]; then
        warn "Could not verify $KIOSKCONFIG_PATH. Run 'sudo $target' instead."
        return 0
    fi
    info "Installed command: sudo kioskconfig"
}

remove_launcher() {
    local target=""
    if [[ -L "$KIOSKCONFIG_PATH" ]]; then
        target="$(readlink -- "$KIOSKCONFIG_PATH" || true)"
    fi
    if [[ "$target" == "$INSTALL_DIR"/* ]]; then
        rm -f -- "$KIOSKCONFIG_PATH"
    else
        restore_path "$KIOSKCONFIG_PATH"
    fi
}

install_service() {
    local src="$INSTALL_DIR/songkiosk.service"
    [[ -f "$src" ]] || die "songkiosk.service was not found in $INSTALL_DIR."
    backup_path_once "$UNIT_PATH"
    backup_path_once "$DROPIN_PATH"
    install -o root -g root -m 644 "$src" "$UNIT_PATH"
    install -d -o root -g root -m 755 "$DROPIN_DIR"
    {
        printf '[Service]\n'
        printf 'User=%s\n' "$KIOSK_USER"
        printf 'Group=%s\n' "$KIOSK_GROUP"
        printf 'WorkingDirectory=%s\n' "$INSTALL_DIR"
        printf 'ExecStart=\n'
        printf 'ExecStart=/usr/bin/python3 %s/server.py\n' "$INSTALL_DIR"
    } >"$DROPIN_PATH"
    chown root:root "$DROPIN_PATH"
    chmod 644 "$DROPIN_PATH"
    systemctl daemon-reload
    systemctl enable "$SERVICE_NAME" >/dev/null
}

install_privileged() {
    local src="$INSTALL_DIR/songkiosk_time_control.py"
    local tmp_power tmp_time
    [[ -f "$src" ]] || die "songkiosk_time_control.py was not found in $INSTALL_DIR."

    backup_path_once "$TIME_HELPER_DST"
    install -o root -g root -m 755 "$src" "$TIME_HELPER_DST"

    backup_path_once "$SUDOERS_POWER"
    backup_path_once "$SUDOERS_TIME"
    tmp_power="$(mktemp)"
    tmp_time="$(mktemp)"
    printf '%s ALL=(root) NOPASSWD: /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff\n' "$KIOSK_USER" >"$tmp_power"
    printf '%s ALL=(root) NOPASSWD: %s ""\n' "$KIOSK_USER" "$TIME_HELPER_DST" >"$tmp_time"
    visudo -cf "$tmp_power" >/dev/null || { rm -f "$tmp_power" "$tmp_time"; die "The generated power sudoers rule is invalid."; }
    visudo -cf "$tmp_time" >/dev/null || { rm -f "$tmp_power" "$tmp_time"; die "The generated time sudoers rule is invalid."; }
    install -o root -g root -m 0440 "$tmp_power" "$SUDOERS_POWER"
    install -o root -g root -m 0440 "$tmp_time" "$SUDOERS_TIME"
    rm -f "$tmp_power" "$tmp_time"
    visudo -c >/dev/null || die "Sudoers validation failed. Check /etc/sudoers.d/songkiosk-power and /etc/sudoers.d/songkiosk-time."
}

configure_autologin() {
    export SUDO_USER="$KIOSK_USER"
    info "Configuring desktop autologin for $KIOSK_USER..."
    [[ -f /etc/lightdm/lightdm.conf ]] || \
        die "/etc/lightdm/lightdm.conf was not found, so desktop autologin cannot be configured."
    backup_path_once /etc/lightdm/lightdm.conf
    raspi-config nonint do_boot_behaviour B3 || die "Could not set the desktop boot target."
    # B3 selects the desktop but disables autologin. GUI-only autologin avoids
    # adding an unattended console login on tty1.
    if ! raspi-config nonint do_autologin 2; then
        warn "The GUI-only autologin option was unavailable; falling back to desktop autologin."
        raspi-config nonint do_boot_behaviour B4 || die "Could not enable desktop autologin."
    fi
    if ! grep -Fxq "autologin-user=$KIOSK_USER" /etc/lightdm/lightdm.conf; then
        warn "GUI-only autologin did not take effect; trying the full desktop autologin option."
        raspi-config nonint do_boot_behaviour B4 || die "Could not enable desktop autologin."
        grep -Fxq "autologin-user=$KIOSK_USER" /etc/lightdm/lightdm.conf || \
            die "Could not verify desktop autologin in /etc/lightdm/lightdm.conf."
    fi
}

configure_labwc() {
    local dir="$KIOSK_HOME/.config/labwc"
    local file="$dir/autostart"
    local tmp launcher
    launcher="$INSTALL_DIR/kiosk-start.sh"
    install -d -o "$KIOSK_USER" -g "$KIOSK_GROUP" -m 755 "$dir"
    backup_path_once "$file"
    if [[ ! -f "$file" ]]; then
        : >"$file"
        chown "$KIOSK_USER:$KIOSK_GROUP" "$file"
    fi
    tmp="$(mktemp)"
    grep -viE 'chromium|kiosk-start|127\.0\.0\.1:8080|startup\.html|swayidle' "$file" >"$tmp" || true
    if command -v lwrespawn >/dev/null 2>&1; then
        # lwrespawn restarts Chromium if it exits, which keeps the kiosk up.
        printf '\n# Song Kiosk Chromium launcher\n"%s" "%s" &\n' "$(command -v lwrespawn)" "$launcher" >>"$tmp"
    else
        printf '\n# Song Kiosk Chromium launcher\n"%s" &\n' "$launcher" >>"$tmp"
    fi
    install -o "$KIOSK_USER" -g "$KIOSK_GROUP" -m 644 "$tmp" "$file"
    rm -f "$tmp"
}

configure_wallpaper() {
    local logo="$INSTALL_DIR/Site Logo Transparent 4.png"
    local profiles=(default LXDE-pi)
    local profile dir file index
    [[ -f "$logo" ]] || { warn "Logo not found at $logo; skipping wallpaper setup."; return 0; }

    for profile in "${profiles[@]}"; do
        dir="$KIOSK_HOME/.config/pcmanfm/$profile"
        install -d -o "$KIOSK_USER" -g "$KIOSK_GROUP" -m 755 "$dir"
        for index in 0 1; do
            file="$dir/desktop-items-$index.conf"
            backup_path_once "$file"
            if [[ -f "$file" ]]; then
                sed -i -E "s|^wallpaper=.*|wallpaper=$logo|; s|^wallpaper_mode=.*|wallpaper_mode=fit|; s|^desktop_bg=.*|desktop_bg=#10251b|" "$file"
                grep -q '^wallpaper=' "$file" || printf 'wallpaper=%s\n' "$logo" >>"$file"
                grep -q '^wallpaper_mode=' "$file" || printf 'wallpaper_mode=fit\n' >>"$file"
                grep -q '^desktop_bg=' "$file" || printf 'desktop_bg=#10251b\n' >>"$file"
            else
                {
                    printf '[*]\n'
                    printf 'wallpaper_mode=fit\n'
                    printf 'wallpaper_common=1\n'
                    printf 'wallpaper=%s\n' "$logo"
                    printf 'desktop_bg=#10251b\n'
                } >"$file"
            fi
            chown "$KIOSK_USER:$KIOSK_GROUP" "$file"
            chmod 644 "$file"
        done
    done
}

configure_desktop() {
    configure_autologin
    configure_labwc
    configure_wallpaper
    REBOOT_REQUIRED=1
}

start_service() {
    systemctl daemon-reload
    systemctl enable "$SERVICE_NAME" >/dev/null
    if ! systemctl restart "$SERVICE_NAME"; then
        systemctl --no-pager --full status "$SERVICE_NAME" || true
        journalctl -u "$SERVICE_NAME" -n 100 --no-pager || true
        die "Could not start $SERVICE_NAME. See $LOG_FILE."
    fi
}

verify_service() {
    local attempt ready=0 dj_port
    for ((attempt = 0; attempt < 30; attempt++)); do
        if curl -fsS --connect-timeout 2 --max-time 5 -o /dev/null "http://127.0.0.1:8080/startup-logo.png"; then
            ready=1
            break
        fi
        sleep 1
    done
    if ((!ready)); then
        systemctl --no-pager --full status "$SERVICE_NAME" || true
        journalctl -u "$SERVICE_NAME" -n 100 --no-pager || true
        die "$SERVICE_NAME did not become ready. See $LOG_FILE."
    fi
    grep -q '127\.0\.0\.1:8080' <<<"$(ss -ltn 2>/dev/null)" || die "The server is not listening on 127.0.0.1:8080."
    dj_port="$(read_env_value DJ_PORT 2>/dev/null || true)"
    dj_port="${dj_port:-8081}"
    if [[ "$dj_port" != "0" ]]; then
        grep -Eq "[:.]${dj_port}[[:space:]]" <<<"$(ss -ltn 2>/dev/null)" || \
            die "The DJ interface is not listening on port ${dj_port}. Check DJ_PORT and the service log."
    fi
    systemctl is-enabled --quiet "$SERVICE_NAME" || die "$SERVICE_NAME is not enabled."
}

verify_sudoers() {
    if ! sudo -u "$KIOSK_USER" sudo -n -l /usr/bin/systemctl reboot >/dev/null 2>&1; then
        warn "Could not verify the reboot permission for $KIOSK_USER. Check $SUDOERS_POWER."
    fi
    if ! sudo -u "$KIOSK_USER" sudo -n -l /usr/bin/systemctl poweroff >/dev/null 2>&1; then
        warn "Could not verify the shutdown permission for $KIOSK_USER. Check $SUDOERS_POWER."
    fi
    if ! sudo -u "$KIOSK_USER" sudo -n -l "$TIME_HELPER_DST" >/dev/null 2>&1; then
        warn "Could not verify the clock-helper permission for $KIOSK_USER. Check $SUDOERS_TIME."
    fi
}

print_summary() {
    local service_state dj_port dj_line
    service_state="$(systemctl is-active "$SERVICE_NAME" 2>/dev/null || true)"
    dj_port="$(read_env_value DJ_PORT 2>/dev/null || true)"
    dj_port="${dj_port:-8081}"
    if [[ "$dj_port" == "0" ]]; then
        dj_line="disabled (DJ_PORT=0)"
    else
        dj_line="http://<Pi-IP>:${dj_port}/ (sign in with the admin PIN)"
    fi
    info ""
    info "Song Kiosk installation summary"
    info "  Desktop user:      $KIOSK_USER"
    info "  Install directory: $INSTALL_DIR"
    info "  Environment file:  $ENV_FILE (root:root, 0600)"
    info "  Service:           ${service_state:-unknown}"
    info "  Local kiosk URL:   http://127.0.0.1:8080/"
    info "  DJ interface:      $dj_line"
    info "  Autostart file:    $KIOSK_HOME/.config/labwc/autostart"
    info "  Setup script:      $INSTALL_DIR/setup.sh"
    info "  Config command:    sudo kioskconfig"
    info "  Runtime source:    $RUNTIME_REPO@$RUNTIME_REF"
    if ((RUNTIME_SETUP_FROM_ARCHIVE)); then
        info "  Setup.sh source:   downloaded"
    else
        info "  Setup.sh source:   running copy"
    fi
    if [[ -n "$RUNTIME_COMMIT" ]]; then
        info "  Source commit:     $RUNTIME_COMMIT"
    fi
    info "  Archive sha256:    $RUNTIME_SHA256"
    info "  Install log:       $LOG_FILE"
    info ""
    info "Reboot the Pi to apply autologin and desktop changes."
}

install_or_update() {
    detect_os
    resolve_kiosk_user
    info "Installing Song Kiosk for $KIOSK_USER in $INSTALL_DIR"
    prepare_state
    install_packages
    fetch_runtime

    if [[ -f "$ENV_FILE" ]]; then
        load_env_values
        if env_complete; then
            info "Existing $ENV_FILE will be preserved."
        else
            warn "The existing $ENV_FILE is incomplete; prompting for missing values."
            collect_config edit
            write_env_file
        fi
    else
        collect_config fresh
        write_env_file
    fi

    systemctl stop "$SERVICE_NAME" >/dev/null 2>&1 || true
    install_runtime_files
    install_launcher
    ensure_fpp_url
    install_service
    install_privileged
    configure_desktop
    start_service
    verify_service
    verify_sudoers
    save_state
    print_summary
    REBOOT_REQUIRED=1
}

repair_installation() {
    detect_os
    resolve_kiosk_user
    info "Repairing Song Kiosk for $KIOSK_USER in $INSTALL_DIR"
    prepare_state
    install_packages
    fetch_runtime

    systemctl stop "$SERVICE_NAME" >/dev/null 2>&1 || true
    install_runtime_files
    install_launcher

    if [[ -f "$ENV_FILE" ]]; then
        load_env_values
        if ! env_complete; then
            warn "The existing $ENV_FILE is incomplete; prompting for missing values."
            collect_config edit
            write_env_file
        fi
    else
        collect_config fresh
        write_env_file
    fi

    ensure_fpp_url
    install_service
    install_privileged
    configure_desktop
    start_service
    verify_service
    verify_sudoers
    save_state
    print_summary
    REBOOT_REQUIRED=1
}

change_credentials() {
    local pin_changed=0
    detect_os
    resolve_kiosk_user
    prepare_state
    install_launcher
    if [[ -f "$ENV_FILE" ]]; then
        load_env_values
        collect_config edit 1
    else
        warn "$ENV_FILE does not exist; creating it now."
        collect_config fresh 1
    fi
    if [[ -n "${CFG_ADMIN_PIN:-}" && "$CFG_ADMIN_PIN" != "${CUR_ADMIN_PIN:-}" ]]; then
        pin_changed=1
    fi
    write_env_file

    if ((pin_changed)) && [[ -f "$INSTALL_DIR/admin_pin.json" ]]; then
        warn "A saved hashed PIN exists at $INSTALL_DIR/admin_pin.json. It overrides ADMIN_PIN from the environment file."
        if prompt_yes_no "Reset the saved PIN hash so the new environment PIN takes effect?" n; then
            mv "$INSTALL_DIR/admin_pin.json" "$INSTALL_DIR/admin_pin.json.songkiosk.bak.$(date +%Y%m%d-%H%M%S)"
            chown "$KIOSK_USER:$KIOSK_GROUP" "$INSTALL_DIR"/admin_pin.json.songkiosk.bak.* 2>/dev/null || true
            info "Saved PIN hash reset. The environment PIN will be used after restart."
        else
            warn "The saved PIN hash was kept. Change the PIN from the kiosk Settings screen if needed."
        fi
    fi

    if [[ -f "$UNIT_PATH" ]]; then
        start_service
        verify_service
        info "Credentials and settings updated."
    else
        warn "$SERVICE_NAME is not installed. Run 'Setup / Reconfigure -> Repair installation' after saving credentials."
    fi
}

reapply_desktop() {
    detect_os
    resolve_kiosk_user
    [[ -d "$INSTALL_DIR" ]] || die "Install directory not found at $INSTALL_DIR. Run Install / Update first."
    [[ -f "$INSTALL_DIR/kiosk-start.sh" ]] || die "$INSTALL_DIR/kiosk-start.sh is missing. Run Install / Update or Repair first."
    prepare_state
    install_launcher
    configure_desktop
    save_state
    info "Desktop settings reapplied. Reboot to apply autologin and wallpaper changes."
}

remove_kiosk_autostart() {
    local file="$KIOSK_HOME/.config/labwc/autostart"
    local tmp
    [[ -f "$file" ]] || return 0
    tmp="$(mktemp)"
    grep -viE 'chromium|kiosk-start|127\.0\.0\.1:8080|startup\.html' "$file" >"$tmp" || true
    if grep -q '[^[:space:]]' "$tmp"; then
        install -o "$KIOSK_USER" -g "$KIOSK_GROUP" -m 644 "$tmp" "$file"
    else
        # The installer created this file, so removing it restores the stock
        # desktop autostart. labwc merges the system-wide autostart file.
        rm -f -- "$file"
        rmdir "$(dirname "$file")" 2>/dev/null || true
    fi
    rm -f "$tmp"
}

restore_wallpaper() {
    local profiles=(default LXDE-pi)
    local profile dir file index rel src
    for profile in "${profiles[@]}"; do
        dir="$KIOSK_HOME/.config/pcmanfm/$profile"
        for index in 0 1; do
            file="$dir/desktop-items-$index.conf"
            rel="${file#/}"
            src="${BACKUP_DIR:-}/$rel"
            if [[ -n "${BACKUP_DIR:-}" && -e "$src" ]]; then
                mkdir -p "$dir"
                cp -a -- "$src" "$file"
            elif [[ -f "$file" ]] && grep -q 'Site Logo Transparent 4.png' "$file"; then
                # No backup means the installer created this profile. Remove the
                # kiosk wallpaper reference instead of leaving a dead path behind.
                rm -f -- "$file"
            fi
        done
        rmdir "$dir" 2>/dev/null || true
    done
}

disable_autologin() {
    export SUDO_USER="$KIOSK_USER"
    info "Disabling desktop autologin and restoring the graphical login screen..."
    if command -v raspi-config >/dev/null 2>&1; then
        raspi-config nonint do_boot_behaviour B3 >/dev/null 2>&1 || warn "Could not set the desktop boot target."
        raspi-config nonint do_autologin 0 >/dev/null 2>&1 || warn "Could not disable desktop autologin through raspi-config."
    fi
    if [[ -f /etc/lightdm/lightdm.conf ]]; then
        sed -i 's/^autologin-user=.*/#autologin-user=/' /etc/lightdm/lightdm.conf
    fi
}

safe_rm_install_dir() {
    local dir components home
    dir="$(realpath -m -- "$INSTALL_DIR")"
    [[ -n "$dir" && "$dir" != "/" ]] || die "Refusing to delete an unsafe install path."
    [[ -e "$dir" ]] || return 0
    if [[ ! -f "$dir/$MARKER_NAME" ]]; then
        if [[ -f "$dir/server.py" && -f "$dir/index.html" && -f "$dir/kiosk-start.sh" ]]; then
            warn "$dir has no install marker, but it contains the kiosk runtime files; deleting it."
        else
            die "Refusing to delete $dir because it does not contain $MARKER_NAME. Remove it manually only if you are sure."
        fi
    fi
    case "$dir" in
        /home|/etc|/usr|/var|/opt|/root|/srv|/mnt|/media|/boot|/bin|/sbin|/lib|/lib64|/sys|/proc|/dev|/run|/tmp|"$KIOSK_HOME")
            die "Refusing to delete $dir."
            ;;
    esac
    case "$dir" in
        /usr/*|/etc/*|/bin/*|/sbin/*|/lib/*|/lib64/*|/boot/*|/sys/*|/proc/*|/dev/*|/run/*|/var/*)
            die "Refusing to delete the system path $dir."
            ;;
    esac
    while IFS= read -r home; do
        [[ -n "$home" ]] || continue
        [[ "$dir" != "$home" ]] || die "Refusing to delete the home directory $home."
    done < <(getent passwd | cut -d: -f6)
    components="$(awk -F/ '{print NF-1}' <<<"$dir")"
    ((components >= 2)) || die "Refusing to delete $dir because it is too close to the filesystem root."
    cd /
    rm -rf -- "$dir"
}

print_uninstall_summary() {
    info ""
    info "Uninstall will remove:"
    info "  Service:       $UNIT_PATH and $DROPIN_PATH"
    info "  Sudoers:       $SUDOERS_POWER and $SUDOERS_TIME"
    info "  Clock helper:  $TIME_HELPER_DST"
    info "  Command:       $KIOSKCONFIG_PATH"
    info "  Environment:   $ENV_FILE"
    info "  Install dir:   $INSTALL_DIR"
    info "  Log/state:     $LOG_FILE and $STATE_DIR"
    info "  Desktop:       kiosk launcher and wallpaper; autologin will be disabled"
    if [[ "$SCRIPT_PATH" == "$INSTALL_DIR"/* ]]; then
        info ""
        info "  NOTE: this setup.sh is inside the install dir and will be deleted too."
    fi
    info ""
}

uninstall_kiosk() {
    local answer
    resolve_kiosk_user
    print_uninstall_summary
    read -r -p "Type UNINSTALL to continue: " answer || die "Input cancelled."
    [[ "$answer" == "UNINSTALL" ]] || { info "Uninstall cancelled."; return 2; }

    systemctl stop "$SERVICE_NAME" >/dev/null 2>&1 || true
    systemctl disable "$SERVICE_NAME" >/dev/null 2>&1 || true

    restore_path "$UNIT_PATH"
    restore_path "$DROPIN_PATH"
    rmdir "$DROPIN_DIR" 2>/dev/null || true
    restore_path "$SUDOERS_POWER"
    restore_path "$SUDOERS_TIME"
    restore_path "$TIME_HELPER_DST"
    remove_launcher
    rm -f "$TIMESYNCD_DROPIN"
    rmdir "$(dirname "$TIMESYNCD_DROPIN")" 2>/dev/null || true
    systemctl try-restart systemd-timesyncd >/dev/null 2>&1 || true

    if [[ -n "${BACKUP_DIR:-}" && -e "$BACKUP_DIR/${KIOSK_HOME#/}/.config/labwc/autostart" ]]; then
        restore_path "$KIOSK_HOME/.config/labwc/autostart"
    else
        remove_kiosk_autostart
    fi
    restore_wallpaper
    disable_autologin

    rm -f "$ENV_FILE"
    safe_rm_install_dir
    rm -f "$LOG_FILE"
    rm -rf "$STATE_DIR"
    systemctl daemon-reload
    if command -v visudo >/dev/null 2>&1; then
        visudo -c >/dev/null 2>&1 || warn "Sudoers validation reported an issue. Run 'sudo visudo -c'."
    fi

    info "Uninstall complete. Reboot to return to the desktop login screen."
    REBOOT_REQUIRED=1
    return 0
}

menu_header() {
    local service_state
    service_state="$(systemctl is-active "$SERVICE_NAME" 2>/dev/null || true)"
    printf '\n'
    printf 'Song Kiosk Setup\n'
    printf '  Service: %s\n' "${service_state:-unknown}"
    if [[ -n "${INSTALL_DIR:-}" ]]; then
        printf '  Install: %s\n' "$INSTALL_DIR"
    fi
    printf '\n'
    printf '  1) Install / Update\n'
    printf '  2) Setup / Reconfigure\n'
    printf '  3) Uninstall\n'
    printf '  4) Quit\n'
    printf '\n'
}

setup_menu() {
    local choice
    while true; do
        printf '\nSetup / Reconfigure\n'
        printf '  1) Change credentials and settings\n'
        printf '  2) Repair installation\n'
        printf '  3) Reapply desktop settings\n'
        printf '  4) Back\n'
        printf '\n'
        read -r -p "Select an option [1-4]: " choice || return 0
        case "$choice" in
            1) change_credentials ;;
            2) repair_installation ;;
            3) reapply_desktop ;;
            4|b|B) return 0 ;;
            *) warn "Enter 1-4." ;;
        esac
    done
}

interactive_menu() {
    local choice
    while true; do
        menu_header
        read -r -p "Select an option [1-4]: " choice || exit 0
        case "$choice" in
            1) install_or_update ;;
            2) setup_menu ;;
            3)
                if uninstall_kiosk; then
                    finish_after_command
                fi
                ;;
            4|q|Q) finish_after_command ;;
            *) warn "Enter 1-4." ;;
        esac
    done
}

finish_after_command() {
    local answer
    if ((REBOOT_REQUIRED)) && ((NO_REBOOT == 0)); then
        if [[ -t 0 ]]; then
            read -r -p "Reboot now to apply changes? [Y/n]: " answer || answer="n"
            if [[ "$answer" =~ ^[Nn] ]]; then
                info "Reboot later with: sudo reboot"
            else
                info "Rebooting..."
                sync
                systemctl reboot
                exit 0
            fi
        else
            info "Reboot required: sudo reboot"
        fi
    elif ((REBOOT_REQUIRED)); then
        info "Reboot required: sudo reboot"
    fi
    exit 0
}

main() {
    ORIGINAL_ARGS=("$@")
    parse_args "$@"
    ensure_root "${ORIGINAL_ARGS[@]}"
    init_logging
    info "Song Kiosk setup started at $(date '+%Y-%m-%d %H:%M:%S')."

    load_state
    if [[ -n "$EXPLICIT_KIOSK_USER" ]]; then
        KIOSK_USER="$EXPLICIT_KIOSK_USER"
    fi
    if [[ -n "$EXPLICIT_INSTALL_DIR" ]]; then
        INSTALL_DIR="$EXPLICIT_INSTALL_DIR"
    fi

    case "$COMMAND" in
        install)
            install_or_update
            finish_after_command
            ;;
        setup)
            case "$SETUP_ACTION" in
                credentials) change_credentials ;;
                repair) repair_installation ;;
                desktop) reapply_desktop ;;
                "")
                    [[ -t 0 ]] || die "Specify 'setup credentials', 'setup repair', or 'setup desktop' when running without a terminal."
                    setup_menu
                    ;;
            esac
            finish_after_command
            ;;
        uninstall)
            if uninstall_kiosk; then
                finish_after_command
            else
                info "Nothing was changed."
                exit 1
            fi
            ;;
        "")
            [[ -t 0 ]] || { usage; exit 1; }
            interactive_menu
            ;;
    esac
}

main "$@"

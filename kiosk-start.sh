#!/bin/sh
set -eu

KIOSK_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
if command -v chromium >/dev/null 2>&1; then
    BROWSER="$(command -v chromium)"
elif command -v chromium-browser >/dev/null 2>&1; then
    BROWSER="$(command -v chromium-browser)"
else
    echo "Chromium was not found in PATH" >&2
    exit 1
fi

exec "$BROWSER" \
    --kiosk \
    --no-first-run \
    --noerrdialogs \
    --disable-infobars \
    --disable-session-crashed-bubble \
    --password-store=basic \
    "file://${KIOSK_DIR}/startup.html"

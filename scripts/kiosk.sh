#!/bin/bash
# Open the station screen (Chromium full screen on http://localhost:8080).
# If it is already open (for example after Minimize), bring it back instead of opening a second one.
#   At login (labwc autostart):     bash scripts/kiosk.sh --boot
#   From the menu / a terminal:     bash scripts/kiosk.sh
APP_ID=book-inspector-kiosk

if command -v wlrctl > /dev/null && wlrctl toplevel focus "app_id:$APP_ID" 2> /dev/null; then
  exit 0
fi

[ "$1" = "--boot" ] && sleep 6   # give the station service time to start

# Newer Raspberry Pi OS names the browser "chromium", older "chromium-browser".
BROWSER="$(command -v chromium-browser || command -v chromium || echo chromium)"
# Its own profile folder keeps the kiosk apart from any normal browser window, and --class names
# the window so the Minimize button and this script can find it.
exec "$BROWSER" --kiosk --class="$APP_ID" --user-data-dir="$HOME/.config/$APP_ID" \
  --no-first-run --no-default-browser-check --noerrdialogs --disable-infobars --incognito --password-store=basic http://localhost:8080

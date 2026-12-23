#!/bin/bash
# Install or update rackscreen on the machine the screen is plugged into. Run as root.
#   bash install.sh              install or update (never overwrites your config)
#   bash install.sh --uninstall  remove (leaves your config)
set -euo pipefail
cd "$(dirname "$0")"
CONF=/etc/rackscreen.toml
[ "$(id -u)" = 0 ] || { echo "Run this as root." >&2; exit 1; }
if [ "${1:-}" = --uninstall ]; then
  systemctl disable --now rackscreen 2>/dev/null || true
  rm -f /usr/local/lib/rackscreen.py /etc/systemd/system/rackscreen.service
  systemctl daemon-reload
  echo "Removed. $CONF is still there and holds your tokens: delete it if you are done."
  exit 0
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "Needs Python 3.11 or newer." >&2; exit 1; }
install -m 644 rackscreen.py /usr/local/lib/rackscreen.py
install -m 644 rackscreen.service /etc/systemd/system/rackscreen.service
systemctl daemon-reload
if [ ! -f "$CONF" ]; then
  install -m 600 config.example.toml "$CONF"
  echo "Now edit $CONF, then run this again."
  exit 0
fi
if grep -Eq '^[^#]*"CHANGE-ME"' "$CONF"; then
  echo "$CONF still has CHANGE-ME values. Fill them in, then run this again." >&2
  exit 1
fi
systemctl enable rackscreen
systemctl restart rackscreen
echo "Checking every source..."
python3 /usr/local/lib/rackscreen.py --check

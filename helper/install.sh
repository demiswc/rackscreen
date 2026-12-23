#!/bin/bash
# Optional. Lets one machine read this host's CPU temperature over the network.
# Run as root on the host whose temperature you want.
#   bash install.sh CLIENT-IP [PORT]   CLIENT-IP is the machine running rackscreen
#   bash install.sh --uninstall
set -euo pipefail
BIN=/usr/local/bin/rack-temp; U=/etc/systemd/system
die() { echo "ERROR: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run this as root"
if [ "${1:-}" = --uninstall ]; then
  systemctl disable --now rack-temp.socket 2>/dev/null || true
  rm -f "$BIN" "$U/rack-temp.socket" "$U/rack-temp@.service"; systemctl daemon-reload
  echo Removed.; exit 0
fi
CLIENT=${1:-}; PORT=${2:-9177}
[[ "$CLIENT" =~ ^[0-9a-fA-F.:]+$ ]] || die "usage: bash install.sh CLIENT-IP [PORT]"
[[ "$PORT" =~ ^[0-9]+$ ]] || die "the port must be a number"

cat > "$BIN" <<'SCRIPT'
#!/bin/sh
# Print the hottest CPU reading in C (all processors)
max=0
for n in /sys/class/hwmon/hwmon*/name; do
  case "$(cat "$n")" in coretemp|k10temp) ;; *) continue ;; esac
  for t in "${n%/name}"/temp*_input; do
    v=$(cat "$t" 2>/dev/null) || continue
    [ -n "$v" ] || continue
    [ "$v" -gt "$max" ] && max=$v
  done
done
[ "$max" -gt 0 ] || exit 1
echo $((max / 1000))
SCRIPT
chmod 755 "$BIN"
T=$("$BIN") || die "no CPU temperature sensor found. Try: modprobe coretemp, then run this again"

cat > "$U/rack-temp.socket" <<UNIT
[Unit]
Description=CPU temperature for the rack screen

[Socket]
ListenStream=$PORT
Accept=yes
MaxConnections=8
IPAddressDeny=any
IPAddressAllow=$CLIENT

[Install]
WantedBy=sockets.target
UNIT
cat > "$U/rack-temp@.service" <<UNIT
[Unit]
Description=CPU temperature reading
CollectMode=inactive-or-failed

[Service]
ExecStart=$BIN
StandardInput=null
StandardOutput=socket
DynamicUser=yes
NoNewPrivileges=yes
ProtectHome=yes
IPAddressDeny=any
IPAddressAllow=$CLIENT
LogLevelMax=notice
UNIT
systemctl daemon-reload
systemctl enable rack-temp.socket >/dev/null 2>&1
systemctl restart rack-temp.socket
echo "CPU is ${T}C. $CLIENT can now read it on port $PORT."
echo "If this host has a firewall, allow TCP $PORT from $CLIENT."

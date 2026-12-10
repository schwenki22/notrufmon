#!/usr/bin/env bash
# Install / update the notrufmon probe on Raspberry Pi OS (Bookworm/Trixie) or Debian/Ubuntu.
# Runs from the unpacked package (releases/notrufmon-probe-<version>.tar.gz) or from the git checkout.
#   sudo ./install.sh --server https://notruf.example.net --token <TOKEN> [--ca ca.crt]
#        [--no-wireguard | --wireguard-renew]
# Running it again updates the code and keeps the configuration (a given --server/--token/--ca replaces the stored one).
set -euo pipefail

SERVER="" TOKEN="" CA="" WG="yes"
while [ $# -gt 0 ]; do
  case "$1" in
    --server) SERVER="$2"; shift 2 ;;
    --token)  TOKEN="$2"; shift 2 ;;
    --ca)     CA="$2"; shift 2 ;;
    --no-wireguard)    WG="no"; shift ;;
    --wireguard-renew) WG="renew"; shift ;;
    *) echo "unknown option $1"; exit 1 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "please run with sudo"; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$HERE/notrufmon"
[ -d "$SRC" ] || SRC="$HERE/../../notrufmon"          # running from the git checkout
[ -f "$SRC/ua.py" ] || { echo "notrufmon package not found next to install.sh"; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || { echo "Python >= 3.11 required"; exit 1; }

id notrufmon >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin notrufmon

# code (the probe needs only the core modules and probe/, not the server part)
rm -rf /opt/notrufmon.new
install -d /opt/notrufmon.new/notrufmon/probe
cp "$SRC"/*.py /opt/notrufmon.new/notrufmon/
cp "$SRC"/probe/*.py /opt/notrufmon.new/notrufmon/probe/
rm -rf /opt/notrufmon.old
[ -d /opt/notrufmon ] && mv /opt/notrufmon /opt/notrufmon.old
mv /opt/notrufmon.new /opt/notrufmon
chown -R root:root /opt/notrufmon

install -d -m 0750 -o root -g notrufmon /etc/notrufmon
if [ ! -f /etc/notrufmon/probe.toml ]; then
  [ -n "$SERVER" ] && [ -n "$TOKEN" ] || { echo "first install needs --server and --token"; exit 1; }
  {
    echo "server_url = \"$SERVER\""
    echo "token = \"$TOKEN\""
    if [ -n "$CA" ]; then
      install -m 0640 -o root -g notrufmon "$CA" /etc/notrufmon/ca.crt
      echo 'ca_file = "/etc/notrufmon/ca.crt"'
    fi
  } > /etc/notrufmon/probe.toml
else
  # existing configuration: a given option replaces the stored value
  if [ -n "$SERVER" ]; then
    sed -i "s|^server_url = .*|server_url = \"$SERVER\"|" /etc/notrufmon/probe.toml
    echo "server in /etc/notrufmon/probe.toml updated"
  fi
  if [ -n "$TOKEN" ]; then
    sed -i "s|^token = .*|token = \"$TOKEN\"|" /etc/notrufmon/probe.toml
    echo "token in /etc/notrufmon/probe.toml updated"
  fi
  if [ -n "$CA" ]; then
    install -m 0640 -o root -g notrufmon "$CA" /etc/notrufmon/ca.crt
    grep -q '^ca_file' /etc/notrufmon/probe.toml || echo 'ca_file = "/etc/notrufmon/ca.crt"' >> /etc/notrufmon/probe.toml
    echo "CA in /etc/notrufmon/ca.crt updated"
  fi
fi
echo "server: $(sed -n 's/^server_url = "\(.*\)"/\1/p' /etc/notrufmon/probe.toml)"
# the server must resolve, otherwise the probe can neither fetch its configuration nor call
HOST="$(sed -n 's|^server_url = "https\?://\([^/:"]*\).*|\1|p' /etc/notrufmon/probe.toml)"
if [ -n "$HOST" ] && ! getent ahosts "$HOST" >/dev/null; then
  echo "WARN: $HOST cannot be resolved (DNS) - check the name and the DNS server of this site (/etc/resolv.conf)"
fi
chown root:notrufmon /etc/notrufmon/probe.toml
chmod 0640 /etc/notrufmon/probe.toml

install -m 0644 "$HERE/notrufmon-probe.service" /etc/systemd/system/notrufmon-probe.service 2>/dev/null \
  || install -m 0644 "$HERE/../probe/notrufmon-probe.service" /etc/systemd/system/notrufmon-probe.service
systemctl daemon-reload
systemctl enable notrufmon-probe >/dev/null
systemctl restart notrufmon-probe

# --- WireGuard tunnel for remote maintenance (only the server's tunnel address is routed,
#     the 112 test calls keep using the site's normal network path) ---
if [ "$WG" != "no" ]; then
  if ! command -v wg-quick >/dev/null; then
    apt-get install -y -qq wireguard-tools >/dev/null || echo "WARN: wireguard-tools could not be installed"
  fi
  if command -v wg-quick >/dev/null; then
    install -d -m 0700 /etc/wireguard
    if [ ! -f /etc/wireguard/wg-notruf.conf ] || [ "$WG" = "renew" ]; then
      # renew = new key pair: the old public key may still be registered for another site
      [ "$WG" = "renew" ] && rm -f /etc/wireguard/notrufmon.key
      if PYTHONPATH=/opt/notrufmon python3 -m notrufmon.probe.wgenroll --config /etc/notrufmon/probe.toml \
           --key /etc/wireguard/notrufmon.key --out /etc/wireguard/wg-notruf.conf; then
        systemctl enable wg-quick@wg-notruf >/dev/null
        systemctl restart wg-quick@wg-notruf
      else
        echo "WARN: WireGuard tunnel not set up - the probe works without it (run again with --wireguard-renew later)"
      fi
    else
      systemctl enable wg-quick@wg-notruf >/dev/null
      systemctl restart wg-quick@wg-notruf || true
    fi
  fi
fi

sleep 2
systemctl --no-pager --lines=5 status notrufmon-probe || true
if [ -f /etc/wireguard/wg-notruf.conf ]; then
  echo
  wg show wg-notruf 2>/dev/null | sed -n '1,12p' || true
fi
echo
echo "installed: notrufmon probe $(sed -n 's/^__version__ = "\(.*\)"/\1/p' /opt/notrufmon/notrufmon/__init__.py)"
echo "Logs: journalctl -u notrufmon-probe -f"

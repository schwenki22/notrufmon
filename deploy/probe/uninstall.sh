#!/usr/bin/env bash
# Remove the notrufmon probe from this Raspberry Pi: service, code, configuration, tunnel.
#   sudo ./uninstall.sh            asks before deleting
#   sudo ./uninstall.sh --yes      without asking
# The site stays on the server; delete it in the web UI if it is not reinstalled.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "please run with sudo"; exit 1; }
if [ "${1:-}" != "--yes" ]; then
  read -r -p "Probe, Konfiguration (Token) und Fernwartungstunnel entfernen? [j/N] " a
  case "$a" in j|J|y|Y) ;; *) echo "abgebrochen"; exit 1 ;; esac
fi
systemctl disable --now notrufmon-probe 2>/dev/null || true
systemctl disable --now wg-quick@wg-notruf 2>/dev/null || true
rm -f /etc/systemd/system/notrufmon-probe.service
systemctl daemon-reload
rm -rf /opt/notrufmon /opt/notrufmon.old /opt/notrufmon.new /etc/notrufmon /var/lib/notrufmon
rm -f /etc/wireguard/wg-notruf.conf /etc/wireguard/notrufmon.key
id notrufmon >/dev/null 2>&1 && userdel notrufmon || true
echo "notrufmon probe removed"

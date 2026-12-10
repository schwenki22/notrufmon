#!/usr/bin/env bash
# Build the probe installation package releases/notrufmon-probe-<version>.tar.gz (+ .sha256).
# The package holds only what the Raspberry Pi needs: install.sh, the systemd unit and the
# probe code (core modules + probe/, no server part). Run from anywhere in the git checkout.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
VER="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$ROOT/notrufmon/__init__.py")"
[ -n "$VER" ] || { echo "version not found in notrufmon/__init__.py"; exit 1; }
NAME="notrufmon-probe-$VER"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
D="$TMP/$NAME"
install -d "$D/notrufmon/probe"
install -m 0755 "$ROOT/deploy/probe/install.sh" "$ROOT/deploy/probe/uninstall.sh" "$D/"
install -m 0644 "$ROOT/deploy/probe/notrufmon-probe.service" "$D/"
install -m 0644 "$ROOT"/notrufmon/*.py "$D/notrufmon/"
install -m 0644 "$ROOT"/notrufmon/probe/*.py "$D/notrufmon/probe/"
cat > "$D/LIESMICH.txt" <<TXT
notrufmon Probe $VER

Anleitung: docs/PROBE-INSTALLATION.md im Repository (github.com/schwenki22/notrufmon).

Erstinstallation:  sudo ./install.sh --server https://<domain> --token <TOKEN>
Update:            sudo ./install.sh
Entfernen:         sudo ./uninstall.sh
TXT
# CRLF line endings (file edited or copied as text on Windows) break the shell scripts
if grep -lq $'\r' "$D"/*.sh "$D"/*.service; then echo "CRLF line endings found - aborting"; exit 1; fi
install -d "$ROOT/releases"
# reproducible archive: fixed owner, order and timestamps
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime="@0" -C "$TMP" -cf - "$NAME" \
  | gzip -n -9 > "$ROOT/releases/$NAME.tar.gz"
(cd "$ROOT/releases" && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256")
echo "releases/$NAME.tar.gz"
cat "$ROOT/releases/$NAME.tar.gz.sha256"

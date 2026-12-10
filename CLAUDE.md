# Hinweise für die Arbeit an diesem Repository

- Bei jeder neuen Version (`notrufmon/__init__.py`): Probe-Paket mit `deploy/probe/release.sh`
  bauen und `releases/notrufmon-probe-<VERSION>.tar.gz` samt `.sha256` mitcommitten und pushen.
  Der Nutzer lädt das Paket von GitHub auf ein Laufwerk und kopiert es per WinSCP auf die
  Raspberry Pis (GitHub-Releases sind aus Claude-Sitzungen nicht möglich).
- Anleitung für die Probe: `docs/PROBE-INSTALLATION.md` bei Änderungen an `install.sh`,
  Weboberfläche (Beschriftungen) oder Protokollmeldungen der Probe mitpflegen.
- Tests: `python3 -m pytest -q` (Systemtests brauchen PostgreSQL über `NOTRUFMON_TEST_DSN`).
- Keine Zugangsdaten, Passwörter oder Tokens committen (`.env`, `config.yaml` sind ausgeschlossen).
- Antworten auf Deutsch.

# notrufmon – Verfügbarkeitsüberwachung Notruf 112

Messstellen (Raspberry Pi + Yeastar LTE-Gateway) rufen in festen Abständen aus dem
VoIP-Festnetz und den drei Mobilfunknetzen die 112 an. Die Leitstelle leitet die
bekannten Testrufnummern auf das Prüfsystem um, das jeden Anruf annimmt und bewertet:
zugestellt? Rufnummer korrekt? Ton in beide Richtungen? Fällt die Verfügbarkeit unter
einen Schwellwert, wird alarmiert.

Basis ist der SIP/RTP-Kern von voipmon (reine Python-Standardbibliothek).

## Stand

| Teil | Status |
|---|---|
| SIP-UA, RTP/RTCP (aus voipmon) | übernommen |
| Tonprüfung, die Mobilfunk-Umkodierung übersteht (`notrufmon/tones.py`) | fertig, getestet |
| Terminierung als SIP-Trunk, Zuordnung, Ergebnisklassen (`notrufmon/server/`) | fertig, lokal Ende zu Ende getestet |
| Probe-Ablauf (SIP-Leitungen, Ankündigung, Zwischenspeicher) | fertig, Ende zu Ende getestet |
| Anbindung Yeastar TG200: Port-Status, Netz, Signal über die TG-API (`notrufmon/probe/yeastar.py`) | fertig gegen nachgebautes Gateway getestet, Test am echten Gerät offen |
| Server: Datenbank, Probe-API, Weboberfläche, Docker-Compose | fertig, Ende zu Ende getestet |
| Dashboards: eigenes Grafana im Compose, Lagebild und Verlauf (`deploy/server/grafana/`) | fertig, gegen Grafana 11.3 mit Testdaten geprüft |
| Alarmierung per Mail: Leitung, Netzstörung, Verfügbarkeit, Technik; Wartungsfenster, Erinnerung (`notrufmon/server/alerter.py`) | fertig, getestet (ohne echten Mailserver) |
| Verfügbarkeitsberichte je Netz, Standort, Zeitraum: Seite, PDF, CSV, Monatsbericht per Mail (`notrufmon/server/reports.py`) | fertig, getestet |
| Mehrere Notrufnummern (112, 113) getrennt in Alarmen, Berichten und Grafana; andere Nummern als Testziel | fertig, getestet |
| Benutzerverwaltung mit Rollen Admin, Bediener, Leser; Grafana übernimmt Benutzer und Rolle; Protokoll | fertig, getestet (auch über Caddy und Grafana) |
| Prüfplan in der Weboberfläche, Standorte dynamisch gleichmäßig über das Intervall verteilt | fertig, getestet |
| Terminierung wahlweise als registrierte Rufnummer statt SIP-Trunk (Weboberfläche „Terminierung“), mit eigenem Alarm | fertig, gegen nachgebauten Registrar getestet |
| Fernwartung der Probes per WireGuard (`server/wgsync.py`, `probe/wgenroll.py`) | fertig, Tunnel mit wireguard-go Ende zu Ende getestet |

Installation: [docs/SERVER-INSTALLATION.md](docs/SERVER-INSTALLATION.md) (Server, Schritt für Schritt),
[docs/INSTALLATION.md](docs/INSTALLATION.md) (Überblick, Probe, TG200, Fernwartung),
[docs/PROBE-INSTALLATION.md](docs/PROBE-INSTALLATION.md) (Probe Schritt für Schritt mit WinSCP)

## Tests

```bash
python3 -m pytest -q
```

Die Systemtests brauchen PostgreSQL (`NOTRUFMON_TEST_DSN`), sonst werden sie übersprungen.

---

© artelis s.a. · Luxembourg

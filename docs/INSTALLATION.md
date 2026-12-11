# notrufmon – Installation (Laborstand)

Stand: Prototyp für die Laborphase. Getestet ist der komplette Ablauf auf einem
Rechner (Probe → Terminierung → Bewertung → Weboberfläche). Echte Netze, das
LTE-Gateway und die Umleitung der Leitstelle folgen im Labor.

## Server (Ubuntu 24.04, Docker)

Ausführliche Anleitung mit Zertifikat, Firewall, Datensicherung und Updates:
[SERVER-INSTALLATION.md](SERVER-INSTALLATION.md). Hier die Kurzfassung.

```bash
git clone git@github.com:schwenki22/notrufmon.git /opt/notrufmon
```

```bash
cd /opt/notrufmon/deploy/server && cp .env.example .env && cp config.example.yaml config.yaml
```

- `.env`: Domain, Datenbank-Passwort, Benutzer und Passwort-Hash für die Weboberfläche,
  zwei Passwörter für Grafana (Datenbank-Zugang nur lesend, internes Admin-Passwort).
  Alle Passwörter lang und zufällig, z. B. `openssl rand -hex 24`.
- `config.yaml`: unter `termination:` die Adresse(n), von denen die umgeleiteten
  Anrufe kommen (`peer`, `allowed_sources`), dazu Prüfintervall und Gesprächsdauer.
- `config.yaml`: für die Fernwartung den Abschnitt `wireguard:` einkommentieren und
  `endpoint` auf den öffentlichen Namen des Servers mit Port setzen (siehe unten).
- Zertifikat als `certs/fullchain.pem` und `certs/privkey.pem`.

```bash
sudo chgrp 991 config.yaml && chmod 640 config.yaml && docker compose up -d --build
```

Firewall der VM: TCP 443 (Probes, Browser); UDP 51820 (WireGuard, von den Probes);
von den `allowed_sources` UDP 5060 (SIP) und UDP 21000–21999 (RTP). Die Datenbank lauscht nur auf 127.0.0.1:5433
(nicht 5432, damit sie mit keiner anderen PostgreSQL-Instanz auf der VM kollidiert).
Der Server ist eigenständig und braucht keine weitere Software.

Weboberfläche: `https://<domain>/admin/`
Dashboards (Grafana): `https://<domain>/grafana/`, mit derselben Anmeldung

Der Server ist eine eigene Instanz, unabhängig von voipmon: eigene VM, eigene Datenbank,
eigenes Grafana.

## Alarmierung

Eigener Dienst `alerter` im Compose. Einstellungen in der Weboberfläche unter
**Alarmierung**: Empfänger, Schwellwerte, Mailserver (mit „Testmail senden“ prüfen),
Wartungsfenster. Firewall: ausgehend TCP 587, 465 oder 25 zum Mailserver.

| Meldung | Auslöser (Standard) | Art |
|---|---|---|
| 112 nicht erreichbar (je Netz) | die letzten 2 Tests eines Netzes nicht OK, von mindestens 2 Standorten – z. B. Probe 1 POST, dann Probe 2 POST; ein OK-Test dazwischen setzt zurück | Notruf 112 |
| Notruf 112 nicht erreichbar | dasselbe über alle Netze, mit mindestens 2 Netzen (deutet auf die Leitstelle oder ihre Anbindung) | Notruf 112 |
| Leitung gestört | 2 Tests in Folge nicht OK („Probe gestört“ zählt nicht) | Notruf 112 |
| Netzstörung | dasselbe Netz an ≥ 2 Standorten gestört – eine Meldung statt vieler | Notruf 112 |
| Verfügbarkeit | Netz über 24 h unter 99 % (ab 20 Tests) | Notruf 112 |
| Messung gestört | 2 Tests in Folge „Probe gestört“ | Technik |
| Probe offline | 15 min ohne Lebenszeichen | Technik |
| Probe ohne Testergebnisse | Probe online, aber kein Test seit 3 Prüfintervallen | Technik |
| Prüfsystem | gar keine Testergebnisse mehr (Server, Terminierung, alle Probes) | Technik |
| Erinnerung | Störung länger offen als eingestellt → zweiter Empfängerkreis (aus) | |

- Zu jeder Störung kommt eine Mail, wenn sie behoben ist, mit der Dauer.
- Was im selben Moment passiert, kommt in **einer** Mail.
- Wartungsfenster für alle, einen Standort und/oder ein Netz: In dieser Zeit wird nicht
  alarmiert; besteht die Störung danach fort, kommt der Alarm sofort.
- Ohne Mailserver erscheinen die Störungen nur in der Weboberfläche und im Lagebild.

## Mehrere Notrufnummern (112, 113)

Jede Leitung wählt eine Nummer („Gewählte Nummer“). **112** und **113** werden als
Notrufnummern ausgewertet, jede andere Nummer (z. B. eine Labornummer) gilt als
**Testziel**. Für 112 und 113 an einem Standort je eine Leitung anlegen (gleiches SIP-Konto
bzw. gleiche SIM, andere gewählte Nummer); die Probe prüft sie nacheinander.

- Alarme zählen je Notrufnummer und nennen sie („Netz POST · 113: 113 nicht erreichbar“).
- Berichte zeigen standardmäßig 112 und 113 getrennt; Testziele nur, wenn im Filter gewählt.
- Lagebild und Verlauf in Grafana haben einen Filter „Notrufnummer“.
- Die 113 landet bei der Polizei, nicht beim CGDIS: Die Umleitung der Testnummern auf das
  Prüfsystem muss dort eigens eingerichtet werden.

## Verfügbarkeitsberichte

Weboberfläche → **Berichte**: Zeitraum frei wählbar (Vorgaben: letzter Monat, dieser
Monat, letzte 7 Tage), Filter nach Standort und Netz. Als Seite, als **PDF** (für die
Leitstelle und als Nachweis gegenüber den Netzbetreibern) und als **CSV** mit allen
Testanrufen (Semikolon, öffnet direkt in Excel).

Inhalt: Verfügbarkeit je Netz und je Standort und Netz, jeweils gesamt und **ohne
Wartungsfenster**; Ausfälle mit Beginn, Ende, Dauer, Ursache und ob sie in eine Wartung
fielen; Einzelausfälle; Wartungsfenster; Störungen der Messtechnik; gemeldete Alarme.

- Verfügbarkeit = OK / gezählte Testanrufe; „Probe gestört“ zählt nicht.
- Ausfall = so viele Testanrufe einer Leitung in Folge nicht OK, wie unter Alarmierung
  eingestellt (Standard 2), vom ersten fehlgeschlagenen bis zum nächsten erfolgreichen
  Testanruf. Berechnet aus den Testergebnissen, unabhängig davon, ob alarmiert wurde.
- **Monatsbericht per Mail:** unter Alarmierung „Monatsbericht an“ eintragen; am
  Monatsanfang kommt das PDF des Vormonats.

## Dashboards (Grafana)

Grafana läuft im selben Compose (nur auf 127.0.0.1:3000, von außen nur über Caddy).

- **Anmeldung:** dieselbe wie für die Weboberfläche. Caddy fragt vor jedem Aufruf die App,
  wer angemeldet ist, und gibt Benutzer und Rolle an Grafana weiter (Admin → Admin,
  Bediener und Leser → nur ansehen); ein zweiter Login entfällt.
- **Datenbank:** Grafana liest mit dem Benutzer `grafana_ro`. Die App legt ihn bei jedem
  Start an bzw. setzt sein Passwort aus `GRAFANA_DB_PASSWORD`. Er darf nur lesen und sieht
  keine SIP-Passwörter, kein API-Passwort des Gateways und keine Probe-Tokens.
- **Dashboards:** „Notruf 112 – Lagebild“ (Startseite: Verfügbarkeit je Netz, Zustand je
  Leitung, Probes, Fehlschläge) und „Notruf 112 – Verlauf“ (Verfügbarkeit je Netz und
  Standort, Ergebnisse, Tabelle je Standort und Netz, Aufbauzeit, Signal). Filter nach Netz
  und Standort.
- **Änderungen** an den Dashboards nicht in Grafana speichern (wird nicht übernommen),
  sondern in `deploy/server/grafana/make_dashboards.py` und danach
  `python3 deploy/server/grafana/make_dashboards.py` ausführen.

## Standort und Leitungen anlegen

1. *Neuer Standort* → Token und Installationsbefehl notieren (nur einmal angezeigt).
2. Beim Standort *Leitung hinzufügen*, je Netz eine:
   - **Mobilfunk:** SIP-Server = IP-Adresse des Yeastar-Gateways, Benutzer/Passwort
     des SIP-Kontos auf dem Gateway, das auf den GSM-Port der jeweiligen SIM routet,
     dazu der GSM-Port (siehe „Yeastar TG200 einrichten“).
     Registriert sich die Probe nicht am Gateway (IP-Trunk), „registrieren“ abwählen.
   - **VoIP:** SIP-Server, Benutzer und Passwort des Anschlusses beim Anbieter.
   - **Testrufnummer:** die Nummer, die bei der Leitstelle ankommen muss und dort
     für die Umleitung hinterlegt ist (bei Mobilfunk die Nummer der SIM).
   - **Gewählte Nummer:** ist bewusst nicht vorbelegt. Zuerst eine normale Testnummer, die auf
     den Server zeigt; **112/113 erst nach Ankündigung bei der Leitstelle** und mit eingerichteter
     Umleitung (beim Speichern fragt die Weboberfläche noch einmal nach).

## Yeastar TG200 einrichten

Ein TG200 hat zwei SIM-Steckplätze (GSM-Port 1 und 2), also zwei Mobilfunknetze je
Standort. Die Probe nutzt das Gateway auf zwei Wegen:

- **Anrufe:** per SIP, wie eine VoIP-Leitung. Für jede SIM ein eigenes SIP-Konto bzw.
  einen eigenen VoIP-Trunk auf dem Gateway anlegen und per Wegleitung (VoIP → Mobilfunk)
  fest auf den GSM-Port dieser SIM legen. Sonst wählt das Gateway einen beliebigen
  freien Port und es wird das falsche Netz geprüft.
- **Status:** über die TG-API (TCP 5038): Ist der Port bereit, in welchem Netz ist die
  SIM eingebucht, wie stark ist das Signal.

Am Gateway (Menüs laut Yeastar-Anleitung, Firmware 91.3; nach jedem *Save* oben rechts
**Apply Changes** klicken, sonst wird nichts wirksam):

1. Anmelden: ab Werk `http://192.168.5.150`, Benutzer `admin`, Passwort `password` –
   sofort ändern. Feste IP-Adresse im Netz der Probe (**System → Network**).
2. PIN-Abfrage der SIMs vorher im Handy abschalten (am Gateway nicht möglich).
3. Je SIM ein SIP-Konto: **Gateway → VoIP Settings → VoIP Trunk** → *Add VoIP Trunk*,
   **Trunk Type: Account**, Type SIP, Name / Account / Password (z. B. `post`, `orange`).
4. Feste Wegleitung je Konto: **Gateway → Routes Settings → IP to Mobile** → *Add IP to Mobile
   Route*, Call Source = das SIP-Konto, Call Destination = **ein einzelner** 4G-Trunk (keine
   Mobile-Gruppe – sonst wählt das Gateway irgendeinen Port und es wird das falsche Netz geprüft).
5. Rufnummernunterdrückung (CLIR) aus: **Gateway → Mobile List → Mobile List** → Modul
   bearbeiten → Reiter **Call Control**. VoLTE an derselben Stelle unter *Advanced Settings*
   (verlangt *LTE Only* – dann kein Ausweichen auf 2G/3G; nur einschalten, wenn nötig).
6. API: **SMS → SMS → API Settings** → *Enable API*, User Name, Password, als Permitted IP
   nur die Probe. Port 5038. (Yeastar nennt sie SMS-API; die Probe liest darüber nur den
   Port-Status.) Kommt die Probe nicht durch: **System → Security Center → Firewall Rules**.
7. Kontrolle: **Status → System Status → Trunk Status** zeigt die angemeldeten Konten.

In der Weboberfläche:

- **Standort → Einstellungen:** Gateway-IP, API-Port (5038), API-Benutzer und -Passwort.
- **Leitung (Mobilfunk):** SIP-Server = Gateway-IP, SIP-Konto der SIM,
  **GSM-Port** = Steckplatz der SIM.

Verhalten der Probe bei Mobilfunk-Leitungen: Nach der Ankündigung fragt sie den Port
ab. Ist der Port nicht bereit (keine SIM, Modul aus), wählt sie nicht und meldet
„Probe gestört“. Ist die SIM nur nicht eingebucht, wählt sie trotzdem: Ein Notruf kann
auch ohne Einbuchung durchgehen, und wenn nicht, ist genau das der Ausfall. Ist die API
nicht erreichbar, wird normal gewählt; Netz und Signal fehlen dann beim Ergebnis.

Prüfen von der Probe aus (Ausgabe bitte bei Abweichungen an die Entwicklung; geht auch ohne SIM):

```bash
printf 'Action: Login\r\nUsername: API-BENUTZER\r\nSecret: API-PASSWORT\r\n\r\nAction: smscommand\r\ncommand: gsm show span 2\r\n\r\nAction: Logoff\r\n\r\n' | nc -q 3 GATEWAY-IP 5038
```

`gsm show span 2` ist GSM-Port 1, `gsm show span 3` ist GSM-Port 2.

Was die Probe daraus macht:

```bash
PYTHONPATH=/opt/notrufmon python3 -c "import asyncio; from notrufmon.probe.yeastar import TGClient; print(asyncio.run(TGClient('GATEWAY-IP', 'API-BENUTZER', 'API-PASSWORT').ports([1, 2])))"
```

Ohne SIM muss je Port `'up': False` erscheinen (Status `Undetected SIM Card`), mit
eingebuchter SIM `'up': True`, `'registered': True`, Netzname und Signal.

## Probe (Raspberry Pi 4, Raspberry Pi OS Lite 64-bit)

Ausführliche Anleitung (SD-Karte, WinSCP, Installation, Update, Fehlersuche):
**[PROBE-INSTALLATION.md](PROBE-INSTALLATION.md)**.

Kurzfassung: Paket `releases/notrufmon-probe-<VERSION>.tar.gz` auf den Pi kopieren, dann

```bash
tar xzf notrufmon-probe-<VERSION>.tar.gz && cd notrufmon-probe-<VERSION>
```

```bash
sudo ./install.sh --server https://<domain> --token <TOKEN>
```

Die Probe holt Leitungen und Zeitplan vom Server, kündigt jeden Test an, ruft an
und meldet das Ergebnis. Ohne Verbindung zum Server ruft sie **nicht** an – ein
Anruf zur 112, den das Prüfsystem nicht auswerten kann, würde nur belasten.

`install.sh` richtet auch den **WireGuard-Tunnel** zur Fernwartung ein. Am Standort sind
nur ausgehende Verbindungen nötig (TCP 443 und UDP 51820 zum Server).

Update: neues Paket entpacken, `sudo ./install.sh` (Konfiguration und Tunnel bleiben
erhalten). Ein neues Paket baut `deploy/probe/release.sh` (im Repository unter `releases/`).

## Fernwartung der Probes (WireGuard)

Jede Probe baut einen Tunnel zum Server auf und hat darin eine feste Adresse
(`10.112.0.2`, `.3`, …). Sie steht in der Weboberfläche beim Standort, zusammen mit
der letzten Verbindung. Durch den Tunnel läuft **nur** der Verkehr zur Adresse des
Servers (`10.112.0.1`); die Testanrufe nehmen weiter den normalen Weg des Standorts,
die Messung wird also nicht verfälscht.

Vom Server aus:

```bash
ssh BENUTZER@10.112.0.2
```

Vom eigenen Rechner über den Server als Sprungpunkt:

```bash
ssh -J BENUTZER@notruf.example.net BENUTZER@10.112.0.2
```

Weboberfläche des Yeastar-Gateways am Standort (hier `192.168.5.150`) über die Probe,
danach im Browser `https://localhost:8443`:

```bash
ssh -J BENUTZER@notruf.example.net -L 8443:192.168.5.150:443 BENUTZER@10.112.0.2
```

Tunnel neu einrichten (z. B. nach Neuinstallation des Pi oder Umzug an einen anderen
Standort): beim Standort *Tunnel zurücksetzen*, dann auf dem Pi
im Ordner des Pakets `sudo ./install.sh --wireguard-renew`. Die Adresse bleibt beim
Standort, solange er nicht zurückgesetzt wird.

## Ergebnisse

| Ergebnis | Bedeutung |
|---|---|
| OK | angekommen, Rufnummer korrekt, Ton in beide Richtungen |
| Ohne Ton | angekommen, aber Ton fehlt (Richtung steht im Grund) |
| Rufnummer falsch | angekommen, aber Rufnummer fehlt oder weicht ab |
| Nicht zugestellt | abgewiesen (SIP-Code) oder kein Anruf innerhalb der Frist |
| Fehlgeleitet | angenommen, aber nicht vom Prüfsystem – möglicherweise von einem Disponenten |
| Probe gestört | Messung fehlgeschlagen; zählt nicht zur Verfügbarkeit der 112 |

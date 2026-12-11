# notrufmon – Server einrichten

Schritt für Schritt vom leeren Ubuntu-Server bis zur laufenden Überwachung, mit
Zertifikat, Firewall, Datensicherung und Updates. Der Server ist eigenständig: eigene
VM, eigene Datenbank, eigenes Grafana, keine Verbindung zu voipmon.

Platzhalter in dieser Anleitung:

| Platzhalter | Bedeutung | Beispiel |
|---|---|---|
| `notruf.example.lu` | öffentlicher DNS-Name des Servers | `notruf.leitstelle.lu` |
| `<SBC-IP>` | SBC der Leitstelle bzw. des Carriers (oder Registrar/Proxy der SIP-Plattform), von dem die umgeleiteten Testanrufe kommen | Adresse, die der Betreiber der Plattform nennt |
| `<VERWALTUNGSNETZ>` | öffentliche IP bzw. Netz, aus dem ihr den Server per SSH verwaltet | feste Büro-Adresse (`a.b.c.d`) oder Netz mit Präfix (`a.b.c.d/29`) |

Platzhalter in spitzen Klammern **immer ersetzen** – unverändert eingefügt bricht die Shell
den Befehl mit einem Fehler ab, statt eine falsche Regel anzulegen.

---

## 1. Was auf dem Server läuft

Alles läuft per Docker Compose in `/opt/notrufmon/deploy/server`, mit Host-Netzwerk
(die Terminierung braucht echte UDP-Ports für SIP und RTP).

| Dienst | Aufgabe | erreichbar |
|---|---|---|
| `caddy` | HTTPS, Anmeldung für Weboberfläche und Grafana | TCP 443 (und 80 für die Umleitung) |
| `app` | Probe-API, Terminierung der umgeleiteten Testanrufe, Weboberfläche | SIP UDP 5060, RTP UDP 21000–21999; HTTP nur 127.0.0.1:8080 |
| `db` | PostgreSQL | nur 127.0.0.1:5433 |
| `alerter` | Alarmierung per Mail, Monatsbericht | – |
| `grafana` | Dashboards Lagebild und Verlauf | nur 127.0.0.1:3000, von außen über Caddy |
| `wireguard` | Fernwartungs-Tunnel zu den Probes | UDP 51820 |

## 2. Voraussetzungen

- VM mit **Ubuntu 24.04 LTS**, 2 vCPU, 4 GB RAM, 40 GB Platte.
- **Feste öffentliche IP** und ein **DNS-Eintrag** (A-Record) `notruf.example.lu` auf diese IP.
- Der Server muss erreichbar sein:
  - für die Probes auf TCP 443 und UDP 51820, von überall (die Probes stehen in fremden Netzen),
  - für den SBC auf UDP 5060 und UDP 21000–21999.
  
  Steht der Server hinter einer Firewall mit NAT, diese Ports 1:1 weiterleiten und in
  `config.yaml` die `public_ip` setzen (Schritt 7).
- Ausgehend: TCP 443 (Docker-Images, GitHub), TCP 587/465/25 zum Mailserver, UDP 123 (NTP).
- Ein Mailserver, über den der Server Alarme verschicken darf.

## 3. Grundeinrichtung

```bash
sudo apt-get update && sudo apt-get -y full-upgrade
```

Zeitzone und Zeitabgleich (die Zuordnung der Testanrufe hängt an richtigen Uhren):

```bash
sudo timedatectl set-timezone Europe/Luxembourg && sudo timedatectl set-ntp true && timedatectl
```

In der Ausgabe muss `System clock synchronized: yes` stehen.

## 4. Docker installieren

Aus dem offiziellen Docker-Repository (nicht das Ubuntu-Paket `docker.io`, dem fehlt das
Compose-Plugin in der passenden Fassung):

```bash
sudo apt-get install -y ca-certificates curl git
```

```bash
sudo install -m 0755 -d /etc/apt/keyrings && sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc && sudo chmod a+r /etc/apt/keyrings/docker.asc
```

```bash
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
```

```bash
sudo apt-get update && sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

```bash
sudo docker run --rm hello-world
```

## 5. Code holen

```bash
sudo git clone https://github.com/schwenki22/notrufmon.git /opt/notrufmon
```

```bash
cd /opt/notrufmon/deploy/server && sudo cp .env.example .env && sudo cp config.example.yaml config.yaml && sudo mkdir -p certs
```

Alle weiteren Befehle laufen in `/opt/notrufmon/deploy/server`.

## 6. Zertifikat

Caddy erwartet das Zertifikat als zwei Dateien:

| Datei | Inhalt |
|---|---|
| `certs/fullchain.pem` | Server-Zertifikat **zuerst**, danach die Zwischenzertifikate der CA (ohne Root) |
| `certs/privkey.pem` | privater Schlüssel, unverschlüsselt |

Drei Wege, je nachdem, woher das Zertifikat kommt. Für den Betrieb ist **A** der übliche.

### A. Zertifikat einer CA (eigene CA des Auftraggebers oder gekauft)

1. Schlüssel und Zertifikatsanfrage (CSR) direkt auf dem Server erzeugen – der Schlüssel
   verlässt den Server so nie:

   ```bash
   sudo openssl req -new -newkey rsa:3072 -nodes -keyout certs/privkey.pem -out certs/notruf.csr -subj "/CN=notruf.example.lu/O=Name des Auftraggebers/C=LU" -addext "subjectAltName=DNS:notruf.example.lu"
   ```

   ```bash
   sudo chmod 600 certs/privkey.pem && sudo cat certs/notruf.csr
   ```

2. Den Text ab `-----BEGIN CERTIFICATE REQUEST-----` bis einschließlich
   `-----END CERTIFICATE REQUEST-----` an die CA geben. Wichtig: Der DNS-Name muss als
   **Subject Alternative Name** im Zertifikat stehen, nur der CN reicht Browsern nicht.

3. Von der CA kommen das Server-Zertifikat und die Zwischenzertifikate. Zu einer Datei
   zusammensetzen, Server-Zertifikat zuerst:

   ```bash
   cat server.crt zwischen-ca.crt | sudo tee certs/fullchain.pem > /dev/null
   ```

   Kommt die CA-Antwort als `.p7b` (PKCS#7), vorher umwandeln:

   ```bash
   openssl pkcs7 -print_certs -in antwort.p7b -out kette.pem
   ```

   In `kette.pem` stehen dann alle Zertifikate; das Server-Zertifikat nach vorne
   stellen und ein eventuell enthaltenes Root-Zertifikat weglassen.

4. Prüfen, ob Schlüssel und Zertifikat zusammenpassen (beide Zeilen müssen gleich sein):

   ```bash
   sudo openssl x509 -in certs/fullchain.pem -noout -pubkey | openssl sha256 && sudo openssl pkey -in certs/privkey.pem -pubout | openssl sha256
   ```

   Name und Ablaufdatum anzeigen:

   ```bash
   openssl x509 -in certs/fullchain.pem -noout -subject -enddate -ext subjectAltName
   ```

5. **Interne CA** (nicht öffentlich vertrauenswürdig, z. B. die Firmen-CA): Die Probes
   müssen ihr vertrauen. Das Root-Zertifikat der CA als `ca.crt` auf jede Probe kopieren
   und bei der Installation mitgeben:

   ```bash
   sudo deploy/probe/install.sh --server https://notruf.example.lu --token <TOKEN> --ca ca.crt
   ```

   Die Browser der Leitstelle vertrauen einer Firmen-CA meist schon, weil die
   IT sie verteilt hat.

### B. Let's Encrypt (kostenlos, automatisch verlängert)

Geht nur, wenn `notruf.example.lu` öffentlich auflöst und der Server aus dem Internet auf
**TCP 80 und 443** erreichbar ist. Dann in `Caddyfile` die Zeile

```
	tls /certs/fullchain.pem /certs/privkey.pem
```

ersetzen durch (Mailadresse für Hinweise von Let's Encrypt):

```
	tls technik@example.lu
```

Caddy holt und verlängert das Zertifikat dann selbst; der Ordner `certs/` wird nicht
gebraucht. Die Änderung am `Caddyfile` ist eine lokale Änderung: bei `git pull` darauf
achten, dass sie erhalten bleibt (`git stash` vor dem Pull, `git stash pop` danach).

### C. Selbst signiert (nur Labor)

```bash
sudo openssl req -x509 -newkey rsa:3072 -nodes -days 365 -keyout certs/privkey.pem -out certs/fullchain.pem -subj "/CN=notruf.example.lu" -addext "subjectAltName=DNS:notruf.example.lu"
```

Die Probes brauchen dann `--ca certs/fullchain.pem` (die Datei auf die Probe kopieren),
der Browser zeigt eine Warnung.

### Zertifikat erneuern

Neue Dateien nach `certs/` legen (wie oben, Schritt 4 prüfen), dann Caddy neu starten:

```bash
sudo docker compose up -d --force-recreate caddy
```

Das Ablaufdatum überwacht notrufmon **nicht**. Erinnerung im Kalender eintragen,
etwa einen Monat vor `notAfter`. Läuft das Zertifikat ab, lehnen die Probes die
Verbindung ab: keine Ankündigung, also auch keine Testanrufe, und die Alarmierung meldet
„Prüfsystem: keine Testergebnisse“.

## 7. Konfiguration

### `.env` – Zugangsdaten

Drei lange Zufallswerte erzeugen (für `DB_PASSWORD`, `GRAFANA_DB_PASSWORD`,
`GRAFANA_ADMIN_PASSWORD`):

```bash
openssl rand -hex 24
```

```bash
sudo nano .env
```

| Eintrag | Wert |
|---|---|
| `NOTRUFMON_DOMAIN` | `notruf.example.lu` |
| `DB_PASSWORD` | Zufallswert |
| `GRAFANA_DB_PASSWORD` | anderer Zufallswert |
| `GRAFANA_ADMIN_PASSWORD` | dritter Zufallswert (wird im Alltag nicht gebraucht) |
| `SMTP_PASSWORD` | leer lassen; der Mailserver wird in der Weboberfläche eingetragen |
| `TERM_SIP_PASSWORD` | leer lassen; nur nötig, wenn die registrierte Rufnummer in `config.yaml` statt in der Weboberfläche steht |

```bash
sudo chmod 600 .env
```

`DB_PASSWORD` nach dem ersten Start nicht mehr ändern: Die Datenbank übernimmt es nur
beim allerersten Start.

### `config.yaml` – Terminierung, Prüfplan, Fernwartung

```bash
sudo nano config.yaml
```

- `termination:` – wie die umgeleiteten Testanrufe ankommen, eine der beiden Arten:
  - **SIP-Trunk mit fester IP:** `peer` und `allowed_sources` = Adresse(n) des SBC der
    Leitstelle bzw. des Carriers. Andere Absender werden abgewiesen.
  - **Registrierte Rufnummer:** Der Server meldet eine Rufnummer bei einer SIP-Plattform an,
    die Leitstelle leitet die Testnummern auf diese Rufnummer um. Einzutragen in der
    Weboberfläche unter **Terminierung** (Rufnummer, Domain, Passwort; wirkt sofort, ohne
    Neustart). Alternativ in `config.yaml` der Block `register:` mit dem Passwort in `.env`
    als `TERM_SIP_PASSWORD`; die Weboberfläche hat Vorrang, sobald dort gespeichert wurde.
    Anrufe vom Registrar bzw. Proxy werden automatisch angenommen. Der Stand der Registrierung steht auf der Startseite; schlägt
    sie fehl, zählen die Tests als „Probe gestört“ (nicht als Ausfall der 112), und nach
    5 Minuten kommt der Alarm „Prüfsystem – Terminierung“.
  
  Steht der Server hinter NAT: `public_ip:` auf die öffentliche IP setzen, bei
  registrierter Rufnummer geht auch `public_ip: auto`.
- `schedule:` Prüfintervall und Gesprächsdauer als Startwert. Im Betrieb in der Weboberfläche
  unter **Prüfplan** einstellen (wirkt ohne Neustart); dort steht auch, welcher Standort wann
  startet. Die Standorte werden automatisch gleichmäßig über das Intervall verteilt.
- `wireguard:` den Block einkommentieren, `endpoint: notruf.example.lu:51820`.
- `web:` `public_url: https://notruf.example.lu` (für Links in den Alarm-Mails).

Einrückung: genau zwei Leerzeichen je Ebene, keine Tabulatoren. Die App läuft im Container
als Benutzer 991 und muss die Datei lesen dürfen:

```bash
sudo chgrp 991 config.yaml && sudo chmod 640 config.yaml
```

## 8. Firewall

Mit `ufw` (die Dienste nutzen das Host-Netzwerk, `ufw` greift also direkt).

> **Aussperren vermeiden:** Eine falsche SSH-Regel sperrt den Server für SSH, sobald die
> Firewall aktiv ist (eine schon offene Sitzung bleibt bestehen – der Fehler fällt oft erst
> beim nächsten Anmelden auf). Diesen Abschnitt nur mit Zugang zur Konsole (KVM bzw.
> Konsole des Hosters) ausführen und die Schritte unten zum Prüfen einhalten.

**Eigene Adressen herausfinden:**

- `<VERWALTUNGSNETZ>`: die öffentliche Adresse, mit der ihr gerade per SSH verbunden seid:

  ```bash
  echo "$SSH_CLIENT" | cut -d' ' -f1
  ```

  Ist das eine feste Adresse des Büros, diese nehmen; wechselnde Adressen (Homeoffice,
  Mobilfunk) sperren euch später aus – dann das ganze Netz mit Präfix oder ein VPN.
- `<SBC-IP>`: Adresse des SBC bzw. bei registrierter Rufnummer des Registrars/Proxys
  (*Terminierung* in der Weboberfläche). Aus dem Namen wird die Adresse mit
  `getent hosts <NAME>`. RTP (Ton) kommt bei manchen Plattformen von anderen Adressen
  als SIP – im Zweifel beim Betreiber nach den Adressbereichen fragen und für jede
  Adresse eine eigene Regel anlegen.

**Regeln anlegen** (Platzhalter ersetzen):

```bash
sudo ufw default deny incoming && sudo ufw default allow outgoing
```

```bash
sudo ufw allow from <VERWALTUNGSNETZ> to any port 22 proto tcp
```

```bash
sudo ufw allow 443/tcp && sudo ufw allow 80/tcp && sudo ufw allow 51820/udp
```

```bash
sudo ufw allow from <SBC-IP> to any port 5060 proto udp && sudo ufw allow from <SBC-IP> to any port 21000:21999 proto udp
```

Port 80 dient nur der Umleitung auf HTTPS (bei Let's Encrypt zusätzlich der Prüfung);
ohne Let's Encrypt kann die Regel entfallen.

**Vor dem Einschalten prüfen:** Die Liste muss die SSH-Regel mit eurer Adresse enthalten
und darf keine Beispieladresse aus Dokumentationen enthalten (`192.0.2.x`, `198.51.100.x`,
`203.0.113.x`):

```bash
sudo ufw show added
```

```bash
sudo ufw show added | grep -E "192\.0\.2\.|198\.51\.100\.|203\.0\.113\.|<" && echo "STOPP: Beispieladresse oder Platzhalter - Regel korrigieren" || echo "ok: keine Beispieladressen"
```

**Mit Rückfallschutz einschalten:** Der erste Befehl schaltet die Firewall in 5 Minuten
automatisch wieder aus – falls ihr euch doch aussperrt, ist SSH danach wieder offen.

```bash
sudo systemd-run --on-active=300 --unit=ufw-rueckfall /usr/sbin/ufw disable
```

```bash
sudo ufw enable && sudo ufw status verbose
```

Jetzt in einem **zweiten** Fenster eine **neue** SSH-Verbindung aufbauen (die alte offen
lassen). Klappt sie, den Rückfallschutz abbrechen:

```bash
sudo systemctl stop ufw-rueckfall.timer
```

Klappt sie nicht: nichts tun – nach 5 Minuten ist die Firewall aus. Regeln korrigieren
(`sudo ufw status numbered`, falsche Regel mit `sudo ufw delete <NUMMER>` löschen) und
den Abschnitt „Mit Rückfallschutz einschalten“ wiederholen.

**Später ändern** (z. B. neue Büro-Adresse): immer erst die neue Regel anlegen, dann die
alte löschen, und mit einer neuen SSH-Verbindung prüfen, bevor die alte geschlossen wird.

## 9. Starten

```bash
sudo docker compose up -d --build
```

Der erste Start dauert einige Minuten (Images laden, App bauen).

```bash
sudo docker compose ps
```

Alle sechs Dienste müssen `running` sein, `db` zusätzlich `healthy`. Die wichtigsten
Zeilen in den Logs:

```bash
sudo docker compose logs app alerter wireguard | grep -E "ready|running|hub|Grafana|ERROR"
```

Erwartet: `notrufmon <Version> ready: termination on UDP 5060`, `read-only database login
for Grafana is up to date`, `alerter running` und, wenn `wireguard:` eingetragen ist,
`WireGuard hub wg-notruf on 10.112.0.1:51820`.

Von außen prüfen (von einem anderen Rechner):

```bash
curl -s https://notruf.example.lu/healthz
```

## 10. Erste Schritte in der Weboberfläche

Zuerst den ersten Admin anlegen (fragt zweimal nach dem Passwort, mindestens 10 Zeichen):

```bash
cd /opt/notrufmon/deploy/server && sudo docker compose exec app python -m notrufmon.server.users create-admin BENUTZERNAME
```

Dann `https://notruf.example.lu/admin/` öffnen und mit diesem Benutzer anmelden. Weitere
Benutzer legt ein Admin unter **Benutzer** an:

| Rolle | darf |
|---|---|
| Admin | alles: Standorte, Leitungen, Terminierung, Prüfplan, Alarmierung, Mailserver, Benutzer |
| Bediener | alles ansehen, „Testdurchlauf jetzt“, Wartungsfenster eintragen |
| Leser | nur ansehen: Standorte, Testanrufe, Berichte, Grafana |

Nach 5 falschen Passwörtern ist ein Benutzer 5 Minuten gesperrt. Anmeldungen und jede
Änderung stehen unter **Protokoll**. Hat kein Admin mehr Zugang:
`sudo docker compose exec app python -m notrufmon.server.users reset-password BENUTZERNAME`.

1. **Terminierung** (nur bei registrierter Rufnummer): Rufnummer, Domain, Passwort
   eintragen, speichern; oben muss nach einigen Sekunden „registriert“ stehen.
2. **Alarmierung → Mailserver:** Server, Verschlüsselung, Absender, Benutzer, Passwort
   eintragen, speichern, dann **Testmail senden**. Kommt sie nicht an, steht der Grund
   in der Meldung oben auf der Seite.
3. **Alarmierung → E-Mail-Alarmierung:** Empfänger, Schwellwerte, „Monatsbericht an“.
4. **Neuer Standort:** Token und Installationsbefehl notieren (wird nur einmal angezeigt).
5. **Beim Standort Leitungen anlegen** (je Netz eine), bei Mobilfunk mit Gateway-IP und
   GSM-Port.
6. **Probe installieren** (siehe [INSTALLATION.md](INSTALLATION.md), Abschnitt Probe).
   Danach erscheint sie beim Standort als „online“ mit Tunnel-Adresse.
7. **Dashboards:** `https://notruf.example.lu/grafana/` (gleiche Anmeldung; Admin ist dort
   Admin, Bediener und Leser sehen nur).

Solange die Leitstelle die Umleitung nicht eingerichtet hat: bei den Leitungen als
gewählte Nummer eine normale Testnummer eintragen, die auf den Server zeigt – **nicht 112**.

## 11. Datensicherung

Täglich ein Abzug der Datenbank, 14 Tage aufbewahrt:

```bash
sudo mkdir -p /var/backups/notrufmon && sudo chmod 700 /var/backups/notrufmon
```

```bash
echo '15 2 * * * root cd /opt/notrufmon/deploy/server && docker compose exec -T db pg_dump -p 5433 -U notrufmon -Fc notrufmon > /var/backups/notrufmon/notrufmon-$(date +\%F).dump && find /var/backups/notrufmon -name "*.dump" -mtime +14 -delete' | sudo tee /etc/cron.d/notrufmon-backup
```

Zusätzlich sichern, am besten auf einen anderen Rechner:

| Was | Wo | Warum |
|---|---|---|
| Datenbank-Abzüge | `/var/backups/notrufmon/` | Ergebnisse, Standorte, Leitungen, Einstellungen |
| `.env`, `config.yaml`, `Caddyfile` | `/opt/notrufmon/deploy/server/` | Zugangsdaten und Konfiguration |
| Zertifikat | `/opt/notrufmon/deploy/server/certs/` | sonst neues Zertifikat nötig |
| WireGuard-Schlüssel des Servers | `/var/lib/docker/volumes/notrufmon_wg-data/_data/server.key` | geht er verloren, müssen **alle** Probes den Tunnel neu anmelden |

Wiederherstellen (bei laufendem Stack):

```bash
sudo docker compose exec -T db pg_restore -p 5433 -U notrufmon -d notrufmon --clean --if-exists < /var/backups/notrufmon/notrufmon-DATUM.dump
```

```bash
sudo docker compose restart app alerter
```

## 12. Updates

```bash
cd /opt/notrufmon && sudo git pull && cd deploy/server && sudo docker compose up -d --build
```

Das Datenbankschema wird beim Start der App automatisch ergänzt. Während des Neustarts
(etwa eine Minute) lassen die Probes ihre Tests aus, weil sie keinen Test ankündigen
können; ein gerade laufender Testanruf wird nicht gewertet. Dauert das Update länger als
drei Prüfintervalle, meldet die Alarmierung „Prüfsystem: keine Testergebnisse“ – für
geplante Updates vorher ein **Wartungsfenster** (alle Standorte, alle Netze) eintragen.

Neue Einträge in `.env.example` oder `config.example.yaml` stehen in der
Änderungsbeschreibung. Fehlt ein Pflichteintrag in `.env`, bricht
`docker compose up` mit einer Meldung ab, welcher es ist.

## 13. Fehlersuche

| Beobachtung | Prüfen |
|---|---|
| Browser: Zertifikatsfehler | `openssl x509 -in certs/fullchain.pem -noout -enddate -ext subjectAltName`; Name und Ablauf. Zwischenzertifikat in `fullchain.pem`? |
| Probe: „config fetch failed … CERTIFICATE_VERIFY_FAILED“ | interne CA: Probe mit `--ca ca.crt` installieren |
| `docker compose up`: „set … in .env“ | Eintrag in `.env` fehlt |
| App startet nicht, „permission denied“ für `config.yaml` | Schritt 7: `chgrp 991` und `chmod 640` |
| Startseite: „Terminierung nicht registriert“ | Fehlercode auf der Seite Terminierung (401/403: Benutzer, Anmeldename, Passwort; keiner: Domain, Proxy, ausgehend UDP 5060 zur Plattform); `sudo docker compose logs app \| grep -i regist` |
| „Rufnummer falsch“, übermittelt `anonymous` oder eine fremde Nummer | Welche Rufnummern-Header ankamen: `sudo docker compose exec -T db psql -p 5433 -U notrufmon -d notrufmon -c "SELECT time, raw->'identity_headers' FROM calls_in ORDER BY time DESC LIMIT 3"`. Kommt `anonymous`: bei der Leitung die **Absenderkennung** (P-Preferred-Identity) auf ein anderes Format stellen – die Probe übernimmt es innerhalb von 20 s |
| Testanrufe kommen nicht an („Nicht zugestellt“) | `sudo docker compose logs app \| grep "incoming call"`; kommt nichts an: Firewall UDP 5060 für den SBC, `allowed_sources`, Umleitung der Leitstelle |
| Ton fehlt („Ohne Ton“) trotz Annahme | UDP 21000–21999 für den SBC offen? Hinter NAT: `public_ip` gesetzt? |
| Keine Alarm-Mails | Alarmierung → Testmail; ausgehender Port zum Mailserver offen? `sudo docker compose logs alerter` |
| Probe ohne Tunnel | UDP 51820 von außen erreichbar? `sudo docker compose logs wireguard`; beim Standort „Tunnel zurücksetzen“, auf der Probe `install.sh --wireguard-renew` |
| Grafana zeigt „permission denied for table“ | `sudo docker compose restart app` (setzt die Leserechte neu) |

Logs eines Dienstes laufend ansehen:

```bash
sudo docker compose logs -f app
```

## Anhang: Umstieg auf die Benutzerverwaltung (ab Version 0.11)

Bis 0.10 gab es einen gemeinsamen Login in Caddy (`WEB_USER`, `WEB_PASSWORD_HASH` in `.env`).
Ab 0.11 verwaltet die App die Benutzer selbst. Beim Update:

1. `git pull` und `sudo docker compose up -d --build` wie bei jedem Update.
2. Den ersten Admin anlegen:
   `sudo docker compose exec app python -m notrufmon.server.users create-admin BENUTZERNAME`
3. Anmelden und die übrigen Benutzer anlegen.

`WEB_USER` und `WEB_PASSWORD_HASH` in `.env` werden nicht mehr gebraucht und können
gelöscht werden. Zwischen Schritt 1 und 2 kommt niemand in die Weboberfläche – die
Anmeldeseite zeigt dann den Befehl aus Schritt 2.

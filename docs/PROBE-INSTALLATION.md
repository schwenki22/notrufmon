# Probe installieren (Raspberry Pi)

Schritt-für-Schritt-Anleitung für eine Messstelle: Raspberry Pi vorbereiten, das
Installationspaket vom Laufwerk mit **WinSCP** auf den Pi kopieren, installieren,
prüfen, aktualisieren und entfernen.

Auf dem Pi ist **kein git** nötig. Alles, was die Probe braucht, steckt in einem Paket:

| Datei | Inhalt |
|---|---|
| `notrufmon-probe-<VERSION>.tar.gz` | `install.sh`, `uninstall.sh`, systemd-Dienst, Programmcode der Probe |
| `notrufmon-probe-<VERSION>.tar.gz.sha256` | Prüfsumme, um zu prüfen, ob die Datei vollständig ist |

Die Pakete liegen im Repository unter `releases/` und werden von dort auf das
Laufwerk kopiert (auf GitHub die Datei öffnen → *Download raw file*). Die Version einer laufenden
Probe steht in der Weboberfläche beim Standort; Server und Probe müssen nicht dieselbe
Version haben.

## Übersicht

1. [Voraussetzungen](#1-voraussetzungen)
2. [Standort in der Weboberfläche anlegen](#2-standort-in-der-weboberfläche-anlegen)
3. [SD-Karte vorbereiten](#3-sd-karte-vorbereiten)
4. [Erste Verbindung, Netzwerk einstellen](#4-erste-verbindung-netzwerk-einstellen)
5. [Paket mit WinSCP auf den Pi kopieren](#5-paket-mit-winscp-auf-den-pi-kopieren)
6. [Installieren](#6-installieren)
7. [Prüfen](#7-prüfen)
8. [Update](#8-update)
9. [Entfernen, Pi tauschen, Token erneuern](#9-entfernen-pi-tauschen-token-erneuern)
10. [Fehlersuche](#10-fehlersuche)

## 1. Voraussetzungen

**Hardware**

- Raspberry Pi 4 (2 GB reichen) mit original Netzteil (5,1 V / 3 A). Ein schwaches
  Netzteil führt zu Abstürzen und kaputten SD-Karten.
- microSD-Karte 16–32 GB, Markenware (Endurance-/High-Endurance-Typ hält länger).
- Netzwerkkabel. WLAN nicht verwenden – die Messung soll nicht vom Funk abhängen.
- Am Standort mit Mobilfunk: Yeastar TG200 im selben Netz (siehe
  [INSTALLATION.md, „Yeastar TG200 einrichten“](INSTALLATION.md#yeastar-tg200-einrichten)).

**Auf dem Windows-Rechner**

- [Raspberry Pi Imager](https://www.raspberrypi.com/software/)
- [WinSCP](https://winscp.net/) (enthält auf Wunsch PuTTY für die Konsole)
- Zugriff auf das Laufwerk mit den Installationspaketen

**Netzwerk am Standort**

Die Probe baut nur **ausgehende** Verbindungen auf, eingehend ist nichts freizugeben:

| Ziel | Port | Wofür |
|---|---|---|
| Server (`https://<domain>`) | TCP 443 | Konfiguration holen, Tests ankündigen, Ergebnisse melden |
| Server | UDP 51820 | Fernwartungstunnel (WireGuard), optional |
| VoIP-Anbieter | UDP 5060 (bzw. laut Anbieter) + RTP | VoIP-Leitungen |
| Yeastar-Gateway (lokal) | UDP 5060, RTP, TCP 5038 | Mobilfunk-Leitungen, Status der SIMs |
| Paketquellen von Raspberry Pi OS | TCP 80/443 | Updates, einmalig `wireguard-tools` |
| Zeitserver | UDP 123 | richtige Uhrzeit |

## 2. Standort in der Weboberfläche anlegen

Vor der Installation am Server (als Admin):

1. **Neuer Standort**: Standort-ID (klein, ohne Leerzeichen, z. B. `ettelbruck`), Name, Region.
2. Es erscheinen der **Token** und der fertige Installationsbefehl, z. B.
   ```
   sudo ./install.sh --server https://notruf.example.net --token AbC123...
   ```
   **Den Befehl jetzt kopieren und sicher ablegen** (z. B. Passwortmanager) – der Token
   wird nur dieses eine Mal angezeigt. Er ist das Passwort der Probe gegenüber dem
   Server und gehört nicht auf das gemeinsame Laufwerk.
3. Beim Standort die **Leitungen** anlegen (je Netz eine, siehe
   [INSTALLATION.md, „Standort und Leitungen anlegen“](INSTALLATION.md#standort-und-leitungen-anlegen)).
   Das geht auch nach der Installation; die Probe übernimmt Änderungen innerhalb von
   20 Sekunden.

Token verloren? Beim Standort *Neuer Probe-Token* – der alte ist dann ungültig
(siehe [Abschnitt 9](#token-erneuern)).

## 3. SD-Karte vorbereiten

1. Raspberry Pi Imager starten.
2. **Gerät:** Raspberry Pi 4. **Betriebssystem:** *Raspberry Pi OS (other)* →
   **Raspberry Pi OS Lite (64-bit)** (ohne Desktop). **SD-Karte** auswählen.
3. *Weiter* → **Einstellungen bearbeiten** (OS-Anpassung):
   - Reiter *Allgemein*:
     - **Hostname:** sprechend, z. B. `probe-ettelbruck`
     - **Benutzername und Passwort:** eigener Benutzer (nicht `pi`), starkes Passwort
     - **WLAN:** nicht einrichten
     - **Spracheinstellungen:** Zeitzone `Europe/Luxembourg`, Tastaturlayout passend zur
       Tastatur bzw. KVM-Konsole (`de` oder `ch`/`fr`; bei falschem Layout stimmen Sonderzeichen
       im Passwort nicht)
   - Reiter *Dienste*: **SSH aktivieren**, *Passwort zur Authentifizierung verwenden*
4. *Speichern* → *Ja* → Karte beschreiben lassen.
5. Karte in den Pi stecken, Netzwerkkabel anschließen, Strom einstecken. Der erste Start
   dauert 1–2 Minuten (Dateisystem wird vergrößert, Pi startet einmal neu).

## 4. Erste Verbindung, Netzwerk einstellen

**IP-Adresse herausfinden:** im DHCP-Server bzw. Router des Standorts nach dem Hostnamen
suchen. Alternativ `ping probe-ettelbruck.local` am Windows-Rechner im selben Netz.
Anmelden per SSH bzw. PuTTY (siehe [Abschnitt 5](#konsole-öffnen)).

**Feste Adresse:** Die Probe braucht eine Adresse, die sich nicht ändert (für die Freigabe
der Gateway-API und für die Fehlersuche). Am einfachsten ist eine **DHCP-Reservierung** im
Router – dann bleibt der Pi auf DHCP und hier ist nichts zu tun. Sonst die Adresse auf dem
Pi mit `nmtui` einstellen.

### Netzwerk mit nmtui einstellen

`nmtui` ist eine Menüoberfläche für das Netzwerk (LAN, WLAN, DHCP, statische Adresse, DNS).
Bedienung nur mit der Tastatur: **Pfeiltasten** bzw. **Tab** zum Wechseln,
**Enter** zum Auswählen, **Leertaste** für Ankreuzfelder, **Esc** zurück.

> **Vorsicht bei Änderungen aus der Ferne** (SSH über das Netz oder den Tunnel): Mit einer
> falschen Adresse, Maske oder einem falschen Gateway ist der Pi danach nicht mehr erreichbar,
> auch nicht über den Tunnel – dann hilft nur jemand vor Ort mit Bildschirm und Tastatur.
> Werte vorher mit dem Netzwerk des Standorts abgleichen und, wenn möglich, vor Ort ändern.

```bash
sudo nmtui
```

Fehlt der Befehl (`command not found`): `sudo apt install -y network-manager`.
Die Menüs erscheinen in der Sprache des Systems; hier stehen die englischen Bezeichnungen,
in Klammern die deutschen.

#### LAN: statische Adresse

1. **Edit a connection** (*Verbindung bearbeiten*) → die kabelgebundene Verbindung wählen
   (`Wired connection 1`, `netplan-eth0` o. ä., Gerät `eth0`) → **Edit...**
2. Bei **IPv4 CONFIGURATION** auf `<Automatic>` gehen, Enter, **Manual** wählen,
   dann rechts daneben **Show** (*Anzeigen*).
3. Eintragen (Beispielwerte durch die des Standorts ersetzen):

   | Feld | Beispiel | Hinweis |
   |---|---|---|
   | Addresses (*Adressen*) | `192.168.5.20/24` | Adresse **mit** Präfix: `/24` = Maske 255.255.255.0 |
   | Gateway | `192.168.5.1` | Router des Standorts |
   | DNS servers (*DNS-Server*) | `192.168.5.1` | mit **Add...** weitere hinzufügen |
   | Search domains | leer | |

   *Never use this network for default route* **nicht** ankreuzen.
   *Automatically connect* (*Automatisch verbinden*) muss angekreuzt bleiben.
4. Ganz unten **OK**, dann **Back** und **Quit** (*Beenden*).
5. Übernehmen durch Neustart – zuverlässiger als die Verbindung im Menü aus- und wieder
   einzuschalten (über SSH würde *Deactivate* die eigene Sitzung trennen, bevor das
   Wiedereinschalten ankommt):

   ```bash
   sudo reboot
   ```

6. Nach etwa einer Minute mit der **neuen** Adresse per SSH bzw. WinSCP verbinden.
   WinSCP fragt danach evtl. erneut nach dem Schlüssel des Rechners – beim eigenen Pi
   mit *Ja* bestätigen.

#### LAN: zurück auf DHCP

Wie oben, bei **IPv4 CONFIGURATION** **Automatic** wählen, die eingetragenen Adressen
mit **Remove** entfernen, **OK**, `sudo reboot`. Die neue Adresse steht dann im Router.

#### WLAN (nur als Wartungszugang)

Die Testanrufe sollen über LAN laufen – eine Messung über WLAN hängt vom Funk ab.
WLAN eignet sich als zweiter Weg für die Wartung. Sind LAN und WLAN verbunden, bevorzugt
der Pi das LAN.

1. Einmalig das WLAN-Land setzen, sonst bleibt WLAN gesperrt:
   `sudo raspi-config` → *Localisation Options* → *WLAN Country* → `LU`.
2. `sudo nmtui` → **Activate a connection** (*Verbindung aktivieren*) → unter *Wi-Fi* das
   Netz wählen → **Activate** → Passwort eingeben.
3. Für eine feste WLAN-Adresse anschließend unter **Edit a connection** die neue
   WLAN-Verbindung wie beim LAN bearbeiten.

#### Hostname ändern

`sudo nmtui` → **Set system hostname** (*Rechnernamen setzen*) → z. B. `probe-ettelbruck`
→ **OK**, dann `sudo reboot`.

### Netzwerk prüfen

```bash
ip -br addr
```

zeigt je Schnittstelle Zustand und Adresse (`eth0 UP 192.168.5.20/24`).

```bash
ip route
```

Die Zeile `default via 192.168.5.1 dev eth0` muss vorhanden sein (Gateway über LAN).

```bash
getent hosts <domain-des-servers>
```

muss eine Adresse ausgeben (DNS funktioniert).

**System aktualisieren** (einmalig, braucht Internet):

```bash
sudo apt update && sudo apt full-upgrade -y && sudo reboot
```

## 5. Paket mit WinSCP auf den Pi kopieren

### Verbindung anlegen

1. WinSCP starten → **Neues Verbindungsziel**:
   - **Übertragungsprotokoll:** SFTP
   - **Rechnername:** IP-Adresse des Pi
   - **Portnummer:** 22
   - **Benutzername / Kennwort:** wie im Imager vergeben
2. **Speichern** (Kennwort nicht speichern) → **Anmelden**.
3. Beim ersten Mal fragt WinSCP, ob es dem Schlüssel des Rechners vertrauen soll:
   **Ja/Akzeptieren**. Kommt diese Frage später erneut für denselben Pi, wurde er neu
   aufgesetzt – oder es stimmt etwas nicht.

### Dateien kopieren

1. Links (lokal) den Ordner mit den Paketen auf dem Laufwerk öffnen.
2. Rechts (Pi) bleibt das Heimatverzeichnis `/home/<benutzer>` geöffnet.
3. `notrufmon-probe-<VERSION>.tar.gz` und `notrufmon-probe-<VERSION>.tar.gz.sha256`
   nach rechts ziehen.
4. Nur bei einem Server mit eigenem, nicht öffentlichem Zertifikat (in der Regel
   **nicht** nötig): die CA-Datei `ca.crt` ebenfalls kopieren.

Das `.tar.gz` ist eine Binärdatei und wird unverändert übertragen. **Das Paket nicht auf
Windows entpacken und die Einzeldateien kopieren** – dabei können Zeilenenden und
Ausführungsrechte verloren gehen, und `install.sh` bricht mit Meldungen wie
`$'\r': command not found` ab.

### Konsole öffnen

In WinSCP **Befehle → In PuTTY öffnen** (Strg+P). Ist PuTTY nicht installiert, geht auch
die Windows-Eingabeaufforderung:

```bash
ssh <benutzer>@<IP-des-Pi>
```

## 6. Installieren

Alle Befehle in der Konsole auf dem Pi. `<VERSION>` durch die kopierte Version ersetzen
(Tab-Taste vervollständigt Dateinamen).

**Prüfsumme kontrollieren** – muss `OK` ausgeben:

```bash
sha256sum -c notrufmon-probe-<VERSION>.tar.gz.sha256
```

**Entpacken** und in den Ordner wechseln:

```bash
tar xzf notrufmon-probe-<VERSION>.tar.gz
```

```bash
cd notrufmon-probe-<VERSION>
```

**Installieren** mit dem in Abschnitt 2 notierten Befehl:

```bash
sudo ./install.sh --server https://notruf.example.net --token <TOKEN>
```

Mit eigener CA (nur falls in Abschnitt 5 kopiert): `--ca ~/ca.crt` anhängen.
War die Probe schon einmal installiert, ersetzen `--server`, `--token` und `--ca` die
gespeicherten Werte; ohne diese Angaben bleibt die Konfiguration unverändert.
Ohne Fernwartungstunnel: `--no-wireguard` anhängen.

Was `install.sh` macht:

| Schritt | Ergebnis |
|---|---|
| Systembenutzer `notrufmon` anlegen | Dienst läuft ohne Root-Rechte |
| Programmcode nach `/opt/notrufmon` | vorherige Version bleibt als `/opt/notrufmon.old` |
| Konfiguration `/etc/notrufmon/probe.toml` | Server-Adresse und Token, nur für root und den Dienst lesbar |
| systemd-Dienst `notrufmon-probe` | startet automatisch, auch nach Stromausfall |
| `wireguard-tools` installieren, Probe am Server anmelden | Tunnel `wg-notruf` mit fester Adresse `10.112.0.x` |

Am Ende stehen der Status des Dienstes, der Tunnel und die installierte Version, z. B.:

```
● notrufmon-probe.service - notrufmon probe (112 availability test calls)
     Active: active (running) since ...
...
installed: notrufmon probe 0.13.5
```

Den Ordner und das Paket im Heimatverzeichnis kann man danach löschen – oder für ein
schnelles Zurückgehen bis zum nächsten Update behalten.

## 7. Prüfen

**Protokoll der Probe live ansehen** (beenden mit Strg+C):

```bash
journalctl -u notrufmon-probe -f
```

Erwartet wird innerhalb einiger Sekunden:

```
config for ettelbruck: lines POST->112, Orange->112, VoIP A->112, every 900s
```

Fehlt die Zeile, siehe [Fehlersuche](#10-fehlersuche).

**In der Weboberfläche** beim Standort:

- Oben steht **Probe online** mit Version und IP-Adresse der Probe.
- *Fernwartung (WireGuard):* Tunneladresse `10.112.0.x` in Grün und „letzte Verbindung“.
- Bei *Leitungen* zeigt die Spalte *Funk* für Mobilfunk-Leitungen Netz und Signal der SIM.
- Mit **Testdurchlauf jetzt** einen Test sofort auslösen (statt auf den Zeitplan zu warten).
  Im Protokoll erscheinen `calling ...` und `result: success=True`; unter *Testanrufe*
  steht das Ergebnis mit Klasse **OK**.

Erster Test einer neuen Leitung: als *Gewählte Nummer* zunächst eine normale Testnummer
statt 112 eintragen. Erst wenn das funktioniert, auf 112 umstellen – und nur nach
Ankündigung bei der Leitstelle.

**Tunnel vom Server aus testen:**

```bash
ssh <benutzer>@10.112.0.x
```

## 8. Update

Die Konfiguration (Server, Token) und der Tunnel bleiben erhalten; es wird nur der
Programmcode ersetzt. Ein laufender Testanruf wird vorher regulär beendet.

1. Neues Paket mit WinSCP kopieren (Abschnitt 5).
2. In der Konsole:

```bash
sha256sum -c notrufmon-probe-<VERSION>.tar.gz.sha256
```

```bash
tar xzf notrufmon-probe-<VERSION>.tar.gz && cd notrufmon-probe-<VERSION>
```

```bash
sudo ./install.sh
```

3. Am Ende muss `installed: notrufmon probe <VERSION>` stehen; danach Abschnitt 7.

**Zurück zur vorherigen Version:** im Ordner des alten Pakets erneut `sudo ./install.sh`.

**Umstieg von einer Installation per git** (Probes, die mit `git clone` eingerichtet
wurden): einfach wie oben das Paket installieren. Konfiguration und Tunnel bleiben, der
Ordner `~/notrufmon` wird danach nicht mehr gebraucht:

```bash
rm -rf ~/notrufmon
```

Ob eine Probe aktualisiert werden muss, steht in der Beschreibung der jeweiligen
Version – viele Versionen ändern nur den Server.

## 9. Entfernen, Pi tauschen, Token erneuern

### Entfernen

Im Ordner des Pakets:

```bash
sudo ./uninstall.sh
```

Entfernt Dienst, Programm, Konfiguration samt Token, nicht gemeldete Ergebnisse und den
Tunnel. Der Standort bleibt am Server bestehen und wird dort bei Bedarf gelöscht.

### Pi tauschen (defekt, neue SD-Karte)

1. In der Weboberfläche beim Standort **Neuer Probe-Token** und **Tunnel zurücksetzen**
   (der neue Pi hat einen neuen Tunnelschlüssel).
2. Neuen Pi nach Abschnitt 3–6 mit dem neuen Token installieren.

Die Leitungen und die bisherigen Ergebnisse bleiben beim Standort erhalten.

### Token erneuern

Nach *Neuer Probe-Token* in der Weboberfläche ist der alte sofort ungültig. Auf der Probe im
Ordner des Pakets:

```bash
sudo ./install.sh --token <NEUER-TOKEN>
```

### Tunnel neu anmelden

Nach *Tunnel zurücksetzen* in der Weboberfläche:

```bash
sudo ./install.sh --wireguard-renew
```

## 10. Fehlersuche

Protokoll der letzten Stunde:

```bash
journalctl -u notrufmon-probe --since "1 hour ago" --no-pager
```

| Meldung / Symptom | Ursache und Abhilfe |
|---|---|
| `$'\r': command not found`, `bad interpreter` | Paket unter Windows entpackt oder als Text übertragen. Das `.tar.gz` erneut kopieren und auf dem Pi entpacken. |
| `sha256sum: WARNING: 1 computed checksum did NOT match` | Datei unvollständig oder verändert. Erneut vom Laufwerk kopieren. |
| `please run with sudo` | `sudo` vor `./install.sh` vergessen. |
| `first install needs --server and --token` | Bei der Erstinstallation `--server` und `--token` angeben. |
| `Python >= 3.11 required` | Zu altes Betriebssystem. Aktuelles Raspberry Pi OS (Bookworm oder neuer) verwenden. |
| `config fetch failed: HTTP Error 401` | Token falsch oder erneuert. `sudo ./install.sh --token <TOKEN>` |
| `config fetch failed: <urlopen error [Errno -2] Name or service not known>` oder `[Errno -5] No address associated with hostname` | DNS am Standort löst den Server nicht auf. Adresse prüfen: `grep server_url /etc/notrufmon/probe.toml`, dann `getent hosts <domain>` – keine Ausgabe heißt: Name falsch oder der DNS-Server des Standorts (`cat /etc/resolv.conf`) kennt ihn nicht. Falsche Adresse korrigieren: `sudo ./install.sh --server https://<domain>`. |
| `config fetch failed: ... timed out` / `Connection refused` | TCP 443 zum Server gesperrt. Firewall des Standorts prüfen. |
| `CERTIFICATE_VERIFY_FAILED` | Uhrzeit des Pi falsch (`timedatectl`) oder Server mit eigener CA → mit `--ca` installieren. |
| `WARN: wireguard-tools could not be installed` | Kein Zugriff auf die Paketquellen. Später mit Internet `sudo ./install.sh --wireguard-renew`; die Probe misst auch ohne Tunnel. |
| `WARN: WireGuard tunnel not set up` | Server nicht erreichbar oder Tunnel beim Standort noch angemeldet (Pi getauscht). *Tunnel zurücksetzen*, dann `--wireguard-renew`. |
| Tunnel steht, aber kein `ssh 10.112.0.x` | UDP 51820 ausgehend gesperrt. `sudo wg show wg-notruf`: „latest handshake“ fehlt. |
| `registration failed: 401 Unauthorized` | SIP-Benutzer/Passwort der Leitung falsch (Weboberfläche → Leitung). |
| `test skipped - server did not accept the announcement` | Server kurz nicht erreichbar. Die Probe ruft dann absichtlich **nicht** an. |
| `GSM port 1 not ready ... not dialling` | SIM fehlt, PIN aktiv oder Modul aus. Weboberfläche des Gateways prüfen. |
| `gateway status not available` | API des TG200 nicht erreichbar (IP, Port 5038, Benutzer, erlaubte IP). Anrufe laufen trotzdem. |
| Nach einer Netzwerkänderung nicht mehr erreichbar | Vor Ort Bildschirm und Tastatur anschließen, anmelden, `sudo nmtui` → Werte korrigieren oder auf *Automatic* (DHCP) zurück, `sudo reboot`. |
| Kein WLAN in `nmtui` | WLAN-Land nicht gesetzt: `sudo raspi-config` → *Localisation Options* → *WLAN Country*. |
| Dienst startet immer wieder neu | `systemctl status notrufmon-probe` und Protokoll an die Entwicklung schicken. |

Dienst von Hand neu starten bzw. Status ansehen:

```bash
sudo systemctl restart notrufmon-probe
```

```bash
systemctl status notrufmon-probe
```

Für Rückfragen an die Entwicklung: Ausgabe der Protokoll-Befehle oben und die installierte
Version:

```bash
grep __version__ /opt/notrufmon/notrufmon/__init__.py
```

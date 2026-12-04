"""E-mail alerting for the 112 tests, with maintenance windows.

Evaluated every minute from the database (stateless apart from alert_state, so a
restart loses nothing). Deliberately not on every single failure (defaults, all
adjustable in the web UI under "Alarmierung"):

  112 (counted towards availability)
    line:<id>        the last 2 counted tests of a line were not OK
    all112           the last 2 counted tests of ALL lines failed, from at least 2 sites
                     and 2 networks: the 112 is not reachable (centre, its access or
                     everything at once); replaces all other 112 messages
    net112:<name>    the same within one network (e.g. probe 1 POST failed, then
                     probe 2 POST): replaces that network's line messages
                     Both are the fast ones: with the sites spread over the interval a
                     second site tests a few minutes after the first. An OK test of any
                     site in between resets them - the 112 was reachable then.
    network:<name>   lines of one network are down at >= 2 sites: ONE message
                     "Netzstörung"; the single lines of that network are not
                     reported separately while it lasts
    avail:<name>     availability of a network over 24 h below 99 %
  technical (the measurement, not the 112)
    measure:<id>     the last 2 tests of a line were "Probe gestört"
    probe:<site>     no sign of life of the probe for 15 min
    results:<site>   the probe is online but sends no test results
    system           no test result at all any more (server, termination or
                     every probe down); replaces the single probe messages
    termreg          the termination's registration (if it registers a number)
                     failed for 5 min; replaces the line, network, availability
                     and measurement messages it causes

A recovery message follows when the condition is gone. Everything that changes in
one run goes into one mail. During a maintenance window (all, one site and/or one
network) no alarm is raised; if the fault is still there when the window ends, the
alarm follows right away. Optional reminder to a second group of recipients when a
fault stays open longer than set.

Runs as its own process (docker compose service "alerter"), so that a failure of
the app itself is noticed ("system": no more results):
  python -m notrufmon.server.alerter
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import re
import logging
import os
import signal
import smtplib
import ssl
import threading
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .config import Config
from .db import Database
from .results import CLASSES, TERMREG_REASON, service_of, service_short
from .store import Store

log = logging.getLogger("notrufmon.alerter")
INTERVAL_S = 60
UTC = dt.timezone.utc
PREFIX = "[Notruf 112]"

SETTINGS = {  # key: (default, label, help)
    "alert_enabled": ("1", "Alarmierung aktiv", ""),
    "alert_to": ("", "Empfänger", "E-Mail-Adressen, durch Komma getrennt"),
    "alert_fail_tests": ("2", "Leitung gestört: Tests in Folge nicht OK",
                         "Standard 2 – bei 15 min Prüfintervall eine Viertelstunde; „Probe gestört“ zählt nicht"),
    "alert_fail_min": ("0", "Leitung gestört: Mindestdauer (min)", "0 = sofort nach der eingestellten Zahl Tests"),
    "alert_cross_tests": ("2", "112 nicht erreichbar: Tests in Folge",
                          "nicht OK, von mindestens 2 Standorten, je Netz und netzübergreifend – schnellster "
                          "Alarm; ein OK-Test dazwischen setzt zurück; 0 = aus"),
    "alert_network_sites": ("2", "Netzstörung ab Standorten",
                            "Ist dasselbe Netz an so vielen Standorten gestört, kommt eine Meldung „Netzstörung“"),
    "alert_avail_pct": ("99", "Verfügbarkeit je Netz unter (%)", "0 = aus. Gleitend über den Zeitraum darunter"),
    "alert_avail_hours": ("24", "Verfügbarkeit: Zeitraum (h)", "Standard 24; länger = unempfindlicher"),
    "alert_avail_min_tests": ("20", "Verfügbarkeit: mindestens Tests",
                              "weniger gezählte Tests im Zeitraum (z. B. neues Netz): kein Alarm"),
    "alert_offline_min": ("15", "Probe offline nach (min)", "ohne Lebenszeichen der Probe"),
    "alert_stale_min": ("0", "Keine Testergebnisse nach (min)", "0 = automatisch: dreimal das Prüfintervall"),
    "alert_escalate_to": ("", "Erinnerung an", "zweiter Empfängerkreis, leer = keine Erinnerung"),
    "alert_escalate_min": ("0", "Erinnerung nach (min)", "Störung so lange offen → eine Erinnerung; 0 = aus"),
    "report_to": ("", "Monatsbericht an", "PDF des Vormonats am Monatsanfang; leer = kein Versand"),
}
OPTIONAL_ADDRESSES = ("alert_to", "alert_escalate_to", "report_to")
TERMREG_MIN = 5                          # registration of the termination down this long -> alarm
MIN_AVAIL_TESTS = 20                     # default: fewer counted tests in the window -> no availability alarm

SMTP_KEYS = ("smtp_host", "smtp_port", "smtp_security", "smtp_username", "smtp_password", "smtp_from")


# ----------------------------------------------------------------------------- settings
def smtp_settings(cfg: Config, store: Store | None) -> dict:
    """Mail server: from the web UI if a host is set there, otherwise from config.yaml/.env."""
    vals = {k: (store.get_setting(k) if store else None) or "" for k in SMTP_KEYS}
    if vals["smtp_host"]:
        sec = vals["smtp_security"] or "starttls"
        return {"host": vals["smtp_host"], "port": int(vals["smtp_port"] or (465 if sec == "ssl" else 587)),
                "ssl": sec == "ssl", "starttls": sec == "starttls", "username": vals["smtp_username"] or None,
                "password": vals["smtp_password"] or None, "from": vals["smtp_from"] or None,
                "ca_file": cfg.alerting["smtp"].get("ca_file"), "source": "web"}
    s = dict(cfg.alerting["smtp"])
    s["password"] = os.environ.get("SMTP_PASSWORD") or s.get("password")
    s["source"] = "config.yaml" if s.get("host") else None
    return s


def parse_smtp(form: dict) -> dict:
    """Validate the mail server form. Empty password = keep the stored one (key omitted)."""
    host = (form.get("smtp_host") or "").strip()
    out = {"smtp_host": host}
    if not host:            # cleared: fall back to config.yaml
        return {k: "" for k in SMTP_KEYS}
    if " " in host or len(host) > 253:
        raise ValueError("ungültiger Mailserver")
    sec = form.get("smtp_security") or "starttls"
    if sec not in ("starttls", "ssl", "none"):
        raise ValueError("ungültige Verschlüsselung")
    port = (form.get("smtp_port") or "").strip()
    if port and not (port.isdigit() and 1 <= int(port) <= 65535):
        raise ValueError("Port: 1 bis 65535")
    sender = (form.get("smtp_from") or "").strip()
    if "@" not in sender:
        raise ValueError("Absender: E-Mail-Adresse fehlt, z. B. Notruf-Monitor <notruf@example.net>")
    out.update(smtp_security=sec, smtp_port=port, smtp_from=sender,
               smtp_username=(form.get("smtp_username") or "").strip())
    if form.get("smtp_password"):
        out["smtp_password"] = form["smtp_password"]
    if form.get("smtp_password_clear") == "1":
        out["smtp_password"] = ""
    return out


def load_settings(store: Store) -> dict:
    out = {}
    for k, (default, _, _) in SETTINGS.items():
        v = store.get_setting(k)
        out[k] = default if v is None or (v == "" and k not in OPTIONAL_ADDRESSES) else v
    return out


def _addresses(raw: str, label: str) -> str:
    to = [a.strip() for a in (raw or "").replace(";", ",").split(",") if a.strip()]
    for a in to:
        if "@" not in a or " " in a or len(a) > 200:
            raise ValueError(f"{label}: ungültige E-Mail-Adresse: {a}")
    return ", ".join(to)


def parse_settings(form: dict) -> dict:
    """Validate the web form; raises ValueError with a German message."""
    out = {"alert_enabled": "1" if form.get("alert_enabled") == "1" else "0",
           "alert_to": _addresses(form.get("alert_to"), "Empfänger"),
           "alert_escalate_to": _addresses(form.get("alert_escalate_to"), "Erinnerung an"),
           "report_to": _addresses(form.get("report_to"), "Monatsbericht an")}
    for k, lo, hi, typ in (("alert_fail_tests", 1, 20, int), ("alert_fail_min", 0, 1440, int),
                           ("alert_cross_tests", 0, 20, int),
                           ("alert_network_sites", 2, 100, int), ("alert_avail_pct", 0, 100, float),
                           ("alert_avail_hours", 1, 24 * 31, int), ("alert_avail_min_tests", 1, 100000, int),
                           ("alert_offline_min", 5, 1440, int),
                           ("alert_stale_min", 0, 1440, int), ("alert_escalate_min", 0, 7 * 1440, int)):
        raw = str(form.get(k) or SETTINGS[k][0]).replace(",", ".").strip()
        try:
            v = float(raw)
        except ValueError:
            raise ValueError(f"{SETTINGS[k][1]}: keine Zahl") from None
        if not lo <= v <= hi:
            raise ValueError(f"{SETTINGS[k][1]}: erlaubt {lo:g} bis {hi:g}")
        out[k] = str(int(v)) if typ is int else f"{v:g}"
    if out["alert_cross_tests"] == "1":
        raise ValueError(f"{SETTINGS['alert_cross_tests'][1]}: 0 (aus) oder mindestens 2")
    return out


def availability_effect(lines_per_network: dict[str, int], hours: float, interval_s: float) -> list[dict]:
    """How much one failed test weighs in the availability window, per network - shown next to
    the threshold so that a too sensitive setting is visible when it is made."""
    out = []
    for net, n_lines in sorted(lines_per_network.items()):
        tests = int(n_lines * hours * 3600 / interval_s)
        if tests:
            out.append({"network": net, "lines": n_lines, "tests": tests, "one_fail": 100.0 / tests})
    return out


def recipients(raw: str) -> list[str]:
    return [a.strip() for a in (raw or "").split(",") if a.strip()]


# ----------------------------------------------------------------------------- conditions (pure)
@dataclasses.dataclass
class Obs:
    key: str
    title: str             # "Ettelbruck – POST Mobil", "Netz POST", "Prüfsystem"
    active: bool
    since: dt.datetime | None = None
    detail: str = ""
    site_id: str | None = None
    network: str | None = None
    technical: bool = False
    service: str | None = None   # 112 | 113 | test


def svc_key(prefix: str, svc: str, net: str | None = None) -> str:
    """Alert keys per emergency number. 112 keeps the keys of earlier versions, so an update
    sends no false 'ended' messages: network:POST, avail:POST, net112:POST, all112;
    others: network:113:POST, avail:113:POST, net113:POST, all113."""
    if prefix in ("all", "net"):
        return f"{prefix}{svc}" if net is None else f"{prefix}{svc}:{net}"
    return f"{prefix}:{net}" if svc == "112" else f"{prefix}:{svc}:{net}"


def svc_title(svc: str, net: str | None = None) -> str:
    if net is None:
        return {"112": "Notruf 112", "113": "Polizei 113"}.get(svc, "Testziel")
    return f"Netz {net}" if svc == "112" else f"Netz {net} · {service_short(svc)}"


def _label(result: str) -> str:
    return CLASSES.get(result, result)


def line_down(tests: list[dict], now: dt.datetime, n: int, min_minutes: float) -> tuple[bool, dt.datetime | None, str]:
    """tests newest first. Only counted tests ("Probe gestört" is skipped, it neither breaks nor
    extends a run). Active if the newest n counted tests all failed and the run started at least
    min_minutes ago."""
    run = []
    for t in tests:
        if not t.get("counted"):
            continue
        if t.get("available"):
            break
        run.append(t)
    if len(run) < n or not run:
        return False, None, ""
    since = run[-1]["time"]
    if (now - since).total_seconds() < min_minutes * 60:
        return False, None, ""
    last = run[0]
    why = _label(last.get("result", "")) + (f" ({last['reason']})" if last.get("reason") else "")
    return True, since, f"{len(run)} Tests in Folge nicht OK, zuletzt: {why}"


def measure_fault(tests: list[dict], n: int) -> tuple[bool, dt.datetime | None, str]:
    """Active if the newest n tests were all 'probe_error' (measurement broken, not the 112).
    Tests lost to a failed registration of the termination are skipped: that is reported
    once as 'termreg', and the probe itself was fine."""
    tests = [t for t in tests if not str(t.get("reason") or "").startswith(TERMREG_REASON)]
    newest = tests[:n]
    if len(newest) < n or any(t.get("result") != "probe_error" for t in newest):
        return False, None, ""
    run = []
    for t in tests:
        if t.get("result") != "probe_error":
            break
        run.append(t)
    reason = newest[0].get("reason") or "unbekannt"
    return True, run[-1]["time"], f"{len(run)} Tests in Folge „Probe gestört“, zuletzt: {reason}"


def probe_offline(last_seen: dt.datetime | None, now: dt.datetime, minutes: float) -> tuple[bool, dt.datetime | None, str]:
    if last_seen is None or (now - last_seen).total_seconds() < minutes * 60:
        return False, None, ""
    return True, last_seen, "keine Lebenszeichen der Probe"


def stale(last_test: dt.datetime | None, now: dt.datetime, minutes: float) -> tuple[bool, dt.datetime | None]:
    """No test result for `minutes`. Never tested yet (new site): no alarm."""
    if last_test is None or (now - last_test).total_seconds() < minutes * 60:
        return False, None
    return True, last_test


def termination_down(state: dict | None, now: dt.datetime, minutes: float = TERMREG_MIN) -> tuple[bool, dt.datetime | None, str]:
    """state as written by the app (settings 'term_registration')."""
    if not state or not state.get("configured") or state.get("ok") is not False:
        return False, None, ""
    since = dt.datetime.fromtimestamp(float(state.get("since") or 0), UTC)
    if (now - since).total_seconds() < minutes * 60:
        return False, None, ""
    why = f"{state.get('code') or ''} {state.get('reason') or ''}".strip() or "keine Antwort"
    return True, since, (f"Registrierung von {state.get('aor') or 'der Rufnummer'} fehlgeschlagen ({why}) – "
                         f"Testanrufe können nicht ankommen, sie zählen als „Probe gestört“")


def unreachable(tests: list[dict], n: int, min_sites: int = 2, min_networks: int = 1,
                what: str = "112") -> tuple[bool, dt.datetime | None, str]:
    """tests newest first (any lines, with site_name / network). Active if the newest n counted
    tests all failed and the failures come from at least min_sites different sites - the 112 is
    then not reachable from several places. "Probe gestört" is skipped like in line_down; an OK
    test of any site ends the run."""
    if n < 2:
        return False, None, ""
    run = []
    for t in tests:
        if not t.get("counted"):
            continue
        if t.get("available"):
            break
        run.append(t)
    sites = []
    for t in run:
        if t["site_name"] not in sites:
            sites.append(t["site_name"])
    if len(run) < n or len(sites) < min_sites or len({t.get("network") for t in run}) < min_networks:
        return False, None, ""
    last = run[0]
    why = _label(last.get("result", "")) + (f" ({last['reason']})" if last.get("reason") else "")
    places = ", ".join(sorted({f"{t['site_name']} ({t['network']})" if t.get("network") else t["site_name"]
                               for t in run}))
    return True, run[-1]["time"], (f"{what} nicht erreichbar: {len(run)} Tests in Folge nicht OK von {len(sites)} "
                                   f"Standorten – {places}; zuletzt: {why}")


def network_outages(line_obs: list[Obs], min_sites: int) -> dict[tuple, Obs]:
    """Active line outages grouped by emergency number and network: >= min_sites different sites
    -> one network outage, keyed (service, network)."""
    by_net: dict[tuple, list[Obs]] = {}
    for o in line_obs:
        if o.active and o.network:
            by_net.setdefault((o.service or "112", o.network), []).append(o)
    out = {}
    for (svc, net), obs in by_net.items():
        sites = sorted({o.site_id for o in obs})
        if len(sites) >= min_sites:
            out[(svc, net)] = Obs(svc_key("network", svc, net), svc_title(svc, net), True, min(o.since for o in obs),
                                  f"gestört an {len(sites)} Standorten: " + ", ".join(
                                      o.title.split(" – ")[0] for o in sorted(obs, key=lambda x: x.title)),
                                  None, net, service=svc)
    return out


def availability_low(n_counted: int, n_ok: int, pct: float, min_tests: int = MIN_AVAIL_TESTS) -> tuple[bool, float | None]:
    if pct <= 0 or n_counted < min_tests:
        return False, None
    val = 100.0 * n_ok / n_counted
    return val < pct, val


def maintenance_for(windows: list[dict], site_id: str | None, network: str | None, now: dt.datetime) -> dict | None:
    """Active window covering an alarm. A window limited to a site only covers alarms of that site,
    one limited to a network only alarms of that network - so a probe alarm (all networks of a site)
    is only covered by a window without network, a network alarm (all sites) only by one without site."""
    for w in windows:
        if not (w["start_at"] <= now < w["end_at"]):
            continue
        if w.get("site_id") and w["site_id"] != site_id:
            continue
        if w.get("network") and w["network"] != network:
            continue
        return w
    return None


def duration_text(seconds: float) -> str:
    m = int(seconds // 60)
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} h {m} min"
    return f"{h // 24} Tagen {h % 24} h"


# ----------------------------------------------------------------------------- mail
def smtp_ready(smtp: dict) -> bool:
    return bool(smtp.get("host") and smtp.get("from"))


def send_mail(smtp: dict, to: list[str], subject: str, body: str,
              attachments: list[tuple[str, bytes, str]] | None = None) -> None:
    """attachments: (file name, content, "type/subtype")"""
    s = smtp
    if not smtp_ready(s):
        raise RuntimeError("Mailserver nicht eingerichtet (Weboberfläche → Alarmierung → Mailserver)")
    msg = EmailMessage()
    msg["From"] = s["from"]
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=str(s["from"]).rsplit("@", 1)[-1].strip("> ") or None)
    msg.set_content(body)
    for name, data, mime in attachments or []:
        maintype, subtype = mime.split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    port = int(s.get("port") or (465 if s.get("ssl") else 587))
    ctx = ssl.create_default_context(cafile=s.get("ca_file") or None)
    conn = smtplib.SMTP_SSL(s["host"], port, timeout=20, context=ctx) if s.get("ssl") else \
        smtplib.SMTP(s["host"], port, timeout=20)
    with conn:
        if not s.get("ssl") and s.get("starttls", True):
            conn.starttls(context=ctx)
        if s.get("username"):
            conn.login(s["username"], s.get("password") or "")
        conn.send_message(msg)


# ----------------------------------------------------------------------------- db helpers (web UI + alerter)
def windows(db: Database, include_past: bool = False, limit: int = 50) -> list[dict]:
    where = "" if include_past else "WHERE end_at > now()"
    return db.query(f"SELECT * FROM maintenance {where} ORDER BY start_at DESC LIMIT %s", (limit,))


def add_window(db: Database, start: dt.datetime, end: dt.datetime, site_id: str | None,
               network: str | None, note: str) -> None:
    if end <= start:
        raise ValueError("Das Ende muss nach dem Beginn liegen")
    if end - start > dt.timedelta(days=90):
        raise ValueError("Ein Wartungsfenster darf höchstens 90 Tage lang sein")
    if end <= dt.datetime.now(UTC):
        raise ValueError("Das Ende liegt in der Vergangenheit")
    db.execute("INSERT INTO maintenance (start_at, end_at, site_id, network, note) VALUES (%s,%s,%s,%s,%s)",
               (start, end, site_id or None, network or None, (note or "")[:300]))


def end_window(db: Database, wid: int) -> None:
    db.execute("UPDATE maintenance SET end_at = now() WHERE id = %s AND end_at > now()", (wid,))


def delete_window(db: Database, wid: int) -> None:
    db.execute("DELETE FROM maintenance WHERE id = %s", (wid,))


def active_alerts(db: Database) -> list[dict]:
    return db.query("SELECT * FROM alert_state WHERE active ORDER BY since")


def recent_log(db: Database, limit: int = 30) -> list[dict]:
    return db.query("SELECT * FROM alert_log ORDER BY time DESC LIMIT %s", (limit,))


# ----------------------------------------------------------------------------- engine
class Alerter:
    def __init__(self, cfg: Config, db: Database, store: Store, send=send_mail, tz=None):
        self.cfg, self.db, self.store, self.send = cfg, db, store, send
        from zoneinfo import ZoneInfo
        try:
            self.tz = tz or ZoneInfo(cfg.web.get("timezone") or "Europe/Luxembourg")
        except Exception:
            self.tz = UTC

    def _lt(self, t: dt.datetime) -> str:
        return t.astimezone(self.tz).strftime("%d.%m. %H:%M")

    def stale_minutes(self, s: dict) -> float:
        v = float(s["alert_stale_min"])
        return v if v > 0 else 3 * float(self.store.schedule(self.cfg.schedule)["interval_s"]) / 60

    # observations ------------------------------------------------------------
    def observe(self, now: dt.datetime, s: dict) -> list[Obs]:
        q = self.db.query
        n_fail, fail_min = int(float(s["alert_fail_tests"])), float(s["alert_fail_min"])
        stale_min = self.stale_minutes(s)
        lines_obs: list[Obs] = []
        tech: list[Obs] = []
        site_obs: list[Obs] = []
        any_line = False
        for site in self.store.sites():
            if not site["enabled"]:
                continue
            sid, name = site["id"], site["name"]
            lines = self.store.lines(sid, enabled_only=True)
            if not lines:
                continue
            any_line = True
            h = q("SELECT max(time) AS t FROM probe_health WHERE site_id = %s", (sid,))[0]["t"]
            a, since, detail = probe_offline(h, now, float(s["alert_offline_min"]))
            site_obs.append(Obs(f"probe:{sid}", f"{name} – Probe", a, since, detail, sid, None, True))
            last = q("SELECT max(time) AS t FROM tests WHERE site_id = %s", (sid,))[0]["t"]
            st, st_since = stale(last, now, stale_min)
            st = st and not a                    # offline already says it
            site_obs.append(Obs(f"results:{sid}", f"{name} – Probe", st, st_since,
                                f"Probe online, aber keine Testergebnisse seit {self._lt(last)}" if st else "",
                                sid, None, True))
            for ln in lines:
                tests = q("SELECT time, result, reason, available, counted FROM tests WHERE line_id = %s "
                          "AND time > now() - interval '3 days' ORDER BY time DESC LIMIT 40", (ln["id"],))
                svc = service_of(ln["target"])
                title = f"{name} – {ln['label']}" + ("" if svc == "112" else f" · {service_short(svc)}")
                net = ln["network"] or None
                a, since, detail = line_down(tests, now, n_fail, fail_min)
                lines_obs.append(Obs(f"line:{ln['id']}", title, a, since, detail, sid, net, service=svc))
                a, since, detail = measure_fault(tests, n_fail)
                tech.append(Obs(f"measure:{ln['id']}", title, a, since, detail, sid, net, True, service=svc))

        out = list(lines_obs)
        # not reachable from several sites, per emergency number: across networks and per network
        n_cross = int(float(s["alert_cross_tests"]))
        recent = q("SELECT t.time, t.site_id, coalesce(x.name, t.site_id) AS site_name, t.network, t.result, "
                   "t.reason, t.available, t.counted, coalesce(t.service, '112') AS service FROM tests t "
                   "JOIN lines l ON l.id = t.line_id JOIN sites x ON x.id = t.site_id WHERE l.enabled AND x.enabled "
                   "AND t.time > now() - interval '1 day' ORDER BY t.time DESC LIMIT 400")
        for svc in sorted({t["service"] for t in recent}):
            mine = [t for t in recent if t["service"] == svc]
            what = service_short(svc) if svc != "test" else "Testziel"
            # across networks only if the failures come from at least 2 networks - one network
            # alone is that network's matter, not the centre's
            a, since, detail = unreachable(mine, n_cross, min_networks=2, what=what)
            out.append(Obs(svc_key("all", svc), svc_title(svc), a, since, detail, service=svc))
            for net in sorted({t["network"] for t in mine if t["network"]}):
                a, since, detail = unreachable([t for t in mine if t["network"] == net], n_cross, what=what)
                out.append(Obs(svc_key("net", svc, net), svc_title(svc, net), a, since, detail, network=net,
                               service=svc))
        outages = network_outages(lines_obs, int(float(s["alert_network_sites"])))
        for svc, net in sorted({(o.service, o.network) for o in lines_obs if o.network}):
            out.append(outages.get((svc, net)) or Obs(svc_key("network", svc, net), svc_title(svc, net), False,
                                                      network=net, service=svc))

        pct, hours = float(s["alert_avail_pct"]), int(float(s["alert_avail_hours"]))
        rows = q("SELECT coalesce(service, '112') AS service, network, count(*) FILTER (WHERE counted) AS n, "
                 "count(*) FILTER (WHERE available) AS ok FROM tests WHERE time > now() - make_interval(hours => %s) "
                 "AND network <> '' GROUP BY 1, 2", (hours,))
        for r in rows:
            low, val = availability_low(r["n"], r["ok"], pct, int(float(s["alert_avail_min_tests"])))
            out.append(Obs(svc_key("avail", r["service"], r["network"]), svc_title(r["service"], r["network"]), low,
                           now, f"Verfügbarkeit {val:.2f} % über {hours} h (Schwelle {pct:g} %, "
                           f"{r['ok']} von {r['n']} Tests OK)" if low else "", None, r["network"],
                           service=r["service"]))

        last_any = q("SELECT max(time) AS t FROM tests")[0]["t"]
        sys_down, sys_since = stale(last_any, now, stale_min) if any_line else (False, None)
        out.append(Obs("system", "Prüfsystem", sys_down, sys_since,
                       f"keine Testergebnisse mehr seit {self._lt(last_any)} – Server, Terminierung oder alle "
                       f"Probes gestört" if sys_down else "", technical=True))
        out += site_obs + tech
        try:
            reg = json.loads(self.store.get_setting("term_registration") or "null")
        except ValueError:
            reg = None
        a, since, detail = termination_down(reg, now)
        out.append(Obs("termreg", "Prüfsystem – Terminierung", a, since, detail, technical=True))
        # alarms of networks / numbers no longer observed (no failing line, no tests left): end them
        # as recovered, not as "line deleted"
        seen = {o.key for o in out}
        for st in q("SELECT key, title, network FROM alert_state WHERE active"):
            kind = st["key"].split(":")[0]
            if st["key"] not in seen and (kind in ("network", "avail") or re.match(r"^(all|net)", kind)):
                out.append(Obs(st["key"], st["title"] or st["key"], False, network=st["network"]))
        return out

    def _log(self, o_key: str, site_id, network, kind: str, text: str) -> None:
        self.db.execute("INSERT INTO alert_log (key, site_id, network, kind, text) VALUES (%s,%s,%s,%s,%s)",
                        (o_key, site_id, network, kind, text))

    def _upsert(self, o: Obs, active: bool, since, detail: str) -> None:
        self.db.execute(
            "INSERT INTO alert_state (key, site_id, network, title, active, since, detail, escalated) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,false) ON CONFLICT (key) DO UPDATE SET active = EXCLUDED.active, "
            "since = EXCLUDED.since, detail = EXCLUDED.detail, title = EXCLUDED.title, escalated = false",
            (o.key, o.site_id, o.network, o.title, active, since, detail))

    # one run -------------------------------------------------------------------
    def step(self, now: dt.datetime | None = None) -> int:
        """One evaluation run. Returns the number of state changes."""
        now = now or dt.datetime.now(UTC)
        s = load_settings(self.store)
        obs = self.observe(now, s)
        state = {r["key"]: r for r in self.db.query("SELECT * FROM alert_state")}
        wins = windows(self.db)
        by_key = {o.key: o for o in obs}

        def on(key: str) -> bool:
            o = by_key.get(key)
            return bool(o and o.active)

        # bundling: a network outage replaces its lines, a system outage replaces the probes, a failed
        # registration of the termination replaces everything it causes on the 112 side
        frozen = set()
        for o in obs:
            kind, svc = o.key.split(":")[0], o.service
            if svc and on(svc_key("all", svc)) and (kind in ("line", "network", "avail") or kind == f"net{svc}"):
                frozen.add(o.key)                  # "112 not reachable" says it all (per number)
            if svc and o.network and on(svc_key("net", svc, o.network)) and kind in ("line", "network"):
                frozen.add(o.key)
            if on("termreg") and kind in ("line", "network", "avail", "measure"):
                frozen.add(o.key)
            if kind == "line" and o.network and svc and on(svc_key("network", svc, o.network)):
                frozen.add(o.key)
            if (o.key.startswith("probe:") or o.key.startswith("results:")) and on("system"):
                frozen.add(o.key)

        changes = 0
        for o in obs:
            if o.key in frozen:
                continue
            st = state.get(o.key)
            was = bool(st and st["active"])
            if o.active and not was:
                if maintenance_for(wins, o.site_id, o.network, now):
                    continue       # silent during maintenance; re-checked when the window has ended
                kind = "TECHNIK" if o.technical else "STÖRUNG"
                text = f"{kind}: {o.title}: {o.detail} – seit {self._lt(o.since)}"
                self._upsert(o, True, o.since, o.detail)
                self._log(o.key, o.site_id, o.network, "alarm", text)
                log.warning("alarm %s: %s", o.key, text)
                changes += 1
            elif not o.active and was:
                took = duration_text((now - st["since"]).total_seconds())
                text = f"BEHOBEN: {o.title}: wieder OK (Störung dauerte {took})"
                self._upsert(o, False, now, "")
                self._log(o.key, o.site_id, o.network, "ok", text)
                log.info("recovered %s", o.key)
                changes += 1
        for key, st in state.items():          # line / site removed or disabled
            if st["active"] and key not in by_key:
                self.db.execute("UPDATE alert_state SET active = false, since = %s, detail = '' WHERE key = %s",
                                (now, key))
                self._log(key, st["site_id"], st["network"], "ok",
                          f"BEENDET: {st['title'] or key} – Leitung bzw. Standort deaktiviert oder gelöscht")
                changes += 1
        changes += self._escalate(now, s)
        self.flush(s)
        self.monthly_report(now, s)
        return changes

    def monthly_report(self, now: dt.datetime, s: dict) -> bool | None:
        """PDF of the previous month to report_to, once per month (also after a restart or a
        failed attempt: the month is only marked as sent when the mail went out)."""
        from . import reports
        to = recipients(s["report_to"])
        if not to:
            return None
        y, m = reports.previous_month(now.astimezone(self.tz))
        month_id = f"{y:04d}-{m:02d}"
        if self.store.get_setting("report_sent_month") == month_id:
            return None
        smtp = smtp_settings(self.cfg, self.store)
        if not smtp_ready(smtp):
            return False
        period = reports.Period.month(y, m, self.tz)
        rep = reports.build(self.db, period, fail_tests=int(float(s["alert_fail_tests"])), now=now)
        if not rep["total"]["n"]:                  # nothing measured that month (e.g. before installation)
            self.store.set_setting("report_sent_month", month_id)
            return None
        tot = rep["total"]
        lines = [f"Verfügbarkeitsbericht Notruf 112 – {period.label}", "",
                 f"Gesamtverfügbarkeit: {reports._fmt_pct(tot['pct'])} ({tot['ok']} von {tot['counted']} "
                 f"gezählten Testanrufen OK), ohne Wartungsfenster {reports._fmt_pct(tot['pct_nm'])}", ""]
        lines += [f"  {service_short(r['service'])} · {r['network'] or '–'}: {reports._fmt_pct(r['pct'])} "
                  f"({r['outages']} Ausfälle)" for r in rep["by_network"]]
        url = (self.cfg.web.get("public_url") or "").rstrip("/")
        lines += ["", "Einzelheiten im angehängten PDF" + (f" und unter {url}/admin/reports" if url else "") + ".", "",
                  "Gesendet von notrufmon (Verfügbarkeitsüberwachung Notruf 112).", "© artelis s.a. · Luxembourg"]
        try:
            pdf = reports.render_pdf(rep, self.tz)
            self.send(smtp, to, f"{PREFIX} Verfügbarkeitsbericht {period.label}", "\n".join(lines) + "\n",
                      [(reports.filename(rep, "pdf"), pdf, "application/pdf")])
        except Exception as e:
            log.error("monthly report %s not sent (retry next run): %s", month_id, e)
            return False
        self.store.set_setting("report_sent_month", month_id)
        log.info("monthly report %s sent to %s", month_id, ", ".join(to))
        return True

    def _escalate(self, now: dt.datetime, s: dict) -> int:
        minutes = float(s["alert_escalate_min"])
        if minutes <= 0 or not recipients(s["alert_escalate_to"]):
            return 0
        n = 0
        for a in active_alerts(self.db):
            if a["escalated"] or (now - a["since"]).total_seconds() < minutes * 60:
                continue
            took = duration_text((now - a["since"]).total_seconds())
            self._log(a["key"], a["site_id"], a["network"], "escalation",
                      f"ERINNERUNG: {a['title'] or a['key']}: seit {took} offen – {a['detail']}")
            self.db.execute("UPDATE alert_state SET escalated = true WHERE key = %s", (a["key"],))
            n += 1
        return n

    def _compose(self, rows: list[dict]) -> tuple[str, str]:
        alarms = sum(1 for r in rows if r["kind"] == "alarm")
        reminders = sum(1 for r in rows if r["kind"] == "escalation")
        oks = len(rows) - alarms - reminders
        if len(rows) == 1:
            subject = f"{PREFIX} " + rows[0]["text"].split(" – seit ")[0].split(" (Störung")[0][:150]
        else:
            parts = ([f"{alarms} Störung{'en' if alarms != 1 else ''}"] if alarms else []) + \
                    ([f"{reminders} Erinnerung{'en' if reminders != 1 else ''}"] if reminders else []) + \
                    ([f"{oks} behoben"] if oks else [])
            subject = f"{PREFIX} " + ", ".join(parts)
        body = "\n".join(f"{self._lt(r['time'])}  {r['text']}" for r in rows) + "\n\n"
        active = active_alerts(self.db)
        if active:
            body += "Derzeit offen:\n" + "\n".join(
                f"  - {a['title'] or a['key']}: {a['detail']} (seit {self._lt(a['since'])})" for a in active) + "\n\n"
        url = (self.cfg.web.get("public_url") or "").rstrip("/")
        if url:
            body += f"Lagebild: {url}/grafana/\nAlarmierung & Wartung: {url}/admin/alerting\n"
        body += ("\nGesendet von notrufmon (Verfügbarkeitsüberwachung Notruf 112). "
                 "„TECHNIK“ betrifft die Messung, nicht die 112.\n© artelis s.a. · Luxembourg\n")
        return subject, body

    def flush(self, s: dict | None = None) -> bool:
        """Send all not yet mailed log entries: alarms/recoveries to the recipients, reminders to the
        reminder group - one mail each. Kept for the next run if sending fails."""
        s = s or load_settings(self.store)
        rows = self.db.query("SELECT * FROM alert_log WHERE NOT mailed ORDER BY id")
        if not rows:
            return True
        smtp = smtp_settings(self.cfg, self.store)
        groups = [(recipients(s["alert_to"]), [r for r in rows if r["kind"] != "escalation"]),
                  (recipients(s["alert_escalate_to"]), [r for r in rows if r["kind"] == "escalation"])]
        ok = True
        for to, part in groups:
            if not part:
                continue
            ids = [r["id"] for r in part]
            if s["alert_enabled"] != "1" or not to or not smtp_ready(smtp):
                self.db.execute("UPDATE alert_log SET mailed = true WHERE id = ANY(%s)", (ids,))
                ok = False
                continue
            subject, body = self._compose(part)
            try:
                self.send(smtp, to, subject, body)
            except Exception as e:
                log.error("alert mail failed (retry next run): %s", e)
                ok = False
                continue
            self.db.execute("UPDATE alert_log SET mailed = true WHERE id = ANY(%s)", (ids,))
            log.info("alert mail sent to %s: %s", ", ".join(to), subject)
        return ok


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="notrufmon.server.alerter")
    p.add_argument("--config")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.load(a.config)
    db = Database(cfg.dsn)
    db.ensure_schema()
    store = Store(db, cfg.country_code)
    alerter = Alerter(cfg, db, store)
    if not smtp_ready(smtp_settings(cfg, store)):
        log.warning("no mail server configured (web UI) - alarms are only shown in the web UI")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    log.info("alerter running (every %d s)", INTERVAL_S)
    while not stop.is_set():
        try:
            alerter.step()
        except Exception:
            log.exception("alert evaluation failed")
        stop.wait(INTERVAL_S)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

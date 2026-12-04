"""Generates the Grafana dashboards (dashboards/*.json) from one place.

    python3 deploy/server/grafana/make_dashboards.py

Run after changing a query; tests/test_grafana.py checks that the JSON files are
current and runs every query against PostgreSQL as the read-only Grafana login.
Availability = OK / counted tests ("Probe gestört" is not counted), as everywhere.
"""
from __future__ import annotations

import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from notrufmon.server.results import CLASSES  # noqa: E402

OUT = pathlib.Path(__file__).with_name("dashboards")
DS = {"type": "grafana-postgresql-datasource", "uid": "notrufmon-pg"}
TZ = "Europe/Luxembourg"

LABEL = "CASE {col} " + " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in CLASSES.items()) + " ELSE {col} END"
AVAIL = ("round(100.0 * count(*) FILTER (WHERE t.available) "
         "/ NULLIF(count(*) FILTER (WHERE t.counted), 0), 2)")
# variables: 'All' is the literal '__all' so that an empty list never breaks the SQL
# emergency number of a test (112 | 113 | test) and of a line (from its dialled number)
SVC = "coalesce(t.service, '112')"
SVC_LINE = ("CASE regexp_replace(l.target, '\\D', '', 'g') WHEN '112' THEN '112' WHEN '113' THEN '113' "
            "ELSE 'test' END")
SVC_SHORT = "CASE {col} WHEN 'test' THEN 'Test' ELSE {col} END"
FILTER = ("$__timeFilter(t.time) AND ('__all' IN ($network) OR t.network IN ($network)) "
          "AND ('__all' IN ($site) OR t.site_id IN ($site)) "
          f"AND ('__all' IN ($service) OR {SVC} IN ($service))")
# "112 · POST"
SVC_NET = f"{SVC_SHORT.format(col=SVC)} || ' · ' || coalesce(t.network, '–')"

RESULT_COLORS = {"ok": "green", "no_audio": "orange", "wrong_cli": "orange", "not_delivered": "red",
                 "misrouted": "purple", "probe_error": "blue"}


def result_mappings() -> list:
    return [{"type": "value", "options": {v: {"color": RESULT_COLORS.get(k, "red"), "index": i}
                                          for i, (k, v) in enumerate(CLASSES.items())}}]


def target(sql: str, fmt: str = "table") -> dict:
    return {"refId": "A", "datasource": DS, "editorMode": "code", "format": fmt, "rawQuery": True,
            "rawSql": " ".join(sql.split())}


class Board:
    def __init__(self):
        self.panels, self.y = [], 0

    def add(self, panel: dict, w: int = 24, h: int = 8, x: int = 0, newline: bool = True) -> None:
        panel.setdefault("datasource", DS)
        panel["id"] = len(self.panels) + 1
        panel["gridPos"] = {"x": x, "y": self.y, "w": w, "h": h}
        self.panels.append(panel)
        if newline:
            self.y += h


def stat_availability(title: str, sql: str, desc: str) -> dict:
    return {"type": "stat", "title": title, "description": desc, "targets": [target(sql)],
            "fieldConfig": {"defaults": {"unit": "percent", "decimals": 2, "min": 0, "max": 100,
                                         "thresholds": {"mode": "absolute", "steps": [
                                             {"color": "red", "value": None}, {"color": "orange", "value": 99},
                                             {"color": "green", "value": 99.9}]}},
                            "overrides": []},
            "options": {"reduceOptions": {"values": True, "calcs": ["lastNotNull"], "fields": "/^Verfügbarkeit$/"},
                        "colorMode": "background", "graphMode": "none", "textMode": "value_and_name",
                        "justifyMode": "center", "orientation": "auto"}}


def table(title: str, sql: str, desc: str = "", result_col: str | None = "Ergebnis",
          extra_overrides: list | None = None) -> dict:
    overrides = [{"matcher": {"id": "byType", "options": "time"},
                  "properties": [{"id": "unit", "value": "time:DD.MM.YYYY HH:mm"}]}] + list(extra_overrides or [])
    if result_col:
        overrides.append({"matcher": {"id": "byName", "options": result_col}, "properties": [
            {"id": "mappings", "value": result_mappings()},
            {"id": "custom.cellOptions", "value": {"type": "color-background"}}]})
    return {"type": "table", "title": title, "description": desc, "targets": [target(sql)],
            "fieldConfig": {"defaults": {"custom": {"align": "auto", "filterable": True}}, "overrides": overrides},
            "options": {"showHeader": True, "cellHeight": "sm"}}


def timeseries(title: str, sql: str, unit: str, desc: str = "", interval: str = "1h", bars: bool = False,
               stacked: bool = False, minv=None, maxv=None, calcs: tuple = ("mean", "min")) -> dict:
    custom = {"drawStyle": "bars" if bars else "line", "lineWidth": 1 if bars else 2, "fillOpacity": 80 if bars else 10,
              "pointSize": 4, "showPoints": "auto", "spanNulls": False,
              "stacking": {"mode": "normal" if stacked else "none", "group": "A"}}
    d = {"unit": unit, "custom": custom}
    if minv is not None:
        d["min"] = minv
    if maxv is not None:
        d["max"] = maxv
    overrides = []
    if bars:
        overrides = [{"matcher": {"id": "byName", "options": v},
                      "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": RESULT_COLORS[k]}}]}
                     for k, v in CLASSES.items()]
    return {"type": "timeseries", "title": title, "description": desc, "interval": interval,
            "targets": [target(sql, "time_series")], "fieldConfig": {"defaults": d, "overrides": overrides},
            "options": {"legend": {"displayMode": "table", "placement": "right", "calcs": list(calcs)},
                        "tooltip": {"mode": "multi", "sort": "none"}}}


def variables() -> list:
    def var(name, label, sql):
        return {"name": name, "label": label, "type": "query", "datasource": DS, "query": sql,
                "definition": sql, "refresh": 2, "multi": True, "includeAll": True, "allValue": "'__all'",
                "current": {"selected": True, "text": ["All"], "value": ["$__all"]}, "sort": 1}
    return [
        var("network", "Netz", "SELECT DISTINCT network FROM lines WHERE network <> '' "
                               "UNION SELECT DISTINCT network FROM tests WHERE network <> '' ORDER BY 1"),
        var("site", "Standort", "SELECT id AS __value, name AS __text FROM sites "
                                "UNION SELECT DISTINCT site_id, site_id FROM tests "
                                "WHERE site_id NOT IN (SELECT id FROM sites) ORDER BY 2"),
        var("service", "Notrufnummer", "SELECT DISTINCT coalesce(service, '112') AS __value, "
                                       "CASE coalesce(service, '112') WHEN 'test' THEN 'Testziel' "
                                       "ELSE coalesce(service, '112') END AS __text FROM tests ORDER BY 1"),
    ]


TECH_KEYS = "('measure', 'probe', 'results', 'system', 'termreg')"


def annotations() -> list:
    def anno(name, color, sql):
        return {"datasource": DS, "enable": True, "iconColor": color, "name": name,
                "target": {"refId": "Anno", "editorMode": "code", "format": "table", "rawQuery": True,
                           "rawSql": " ".join(sql.split())}}
    return [
        anno("Wartung", "orange",
             "SELECT start_at AS time, end_at AS timeend, 'Wartung: ' || coalesce(nullif(note, ''), '–') || ' ('"
             " || coalesce(site_id, 'alle Standorte') || ', ' || coalesce(network, 'alle Netze') || ')' AS text, "
             "'Wartung' AS tags FROM maintenance WHERE start_at < $__timeTo() AND end_at > $__timeFrom()"),
        anno("Alarme", "red",
             "SELECT time, text, CASE kind WHEN 'alarm' THEN 'Alarm' ELSE 'Behoben' END AS tags FROM alert_log "
             "WHERE $__timeFilter(time) AND kind IN ('alarm', 'ok')"),
    ]


def dashboard(uid: str, title: str, board: Board, time_from: str, refresh: str, desc: str,
              annos: bool = False) -> dict:
    desc = f"{desc} · © artelis s.a. · Luxembourg"
    return {"annotations": {"list": annotations() if annos else []},"uid": uid, "title": title, "description": desc, "tags": ["notruf", "112"], "timezone": TZ,
            "editable": False, "graphTooltip": 1, "refresh": refresh, "schemaVersion": 39, "version": 1,
            "time": {"from": time_from, "to": "now"}, "templating": {"list": variables()},
            "links": [{"title": "Weboberfläche", "url": "/admin/", "type": "link", "targetBlank": False},
                      {"title": "Lagebild", "url": "/grafana/d/notruf-lagebild", "type": "link"},
                      {"title": "Verlauf", "url": "/grafana/d/notruf-verlauf", "type": "link"}],
            "panels": board.panels}


# ------------------------------------------------------------------------------ Lagebild
def lagebild() -> dict:
    b = Board()
    b.add(stat_availability(
        "Verfügbarkeit je Notrufnummer und Netz (Zeitraum)",
        f"SELECT {SVC_NET} AS \"Netz\", {AVAIL} AS \"Verfügbarkeit\" FROM tests t "
        f"WHERE {FILTER} GROUP BY 1 ORDER BY 1",
        "OK-Anteil der gezählten Tests im gewählten Zeitraum; „Probe gestört“ zählt nicht. "
        "Rot unter 99 %, gelb unter 99,9 %."), h=5)
    b.add(table(
        "Offene Störungen",
        f"SELECT since AS \"seit\", title AS \"Was\", CASE WHEN split_part(key, ':', 1) IN {TECH_KEYS} "
        f"THEN 'Technik' ELSE 'Notruf 112' END AS \"Art\", detail AS \"Details\" FROM alert_state "
        f"WHERE active ORDER BY since",
        "Wie in der Weboberfläche unter Alarmierung. „Technik“ betrifft die Messung, nicht die 112.",
        result_col=None, extra_overrides=[{"matcher": {"id": "byName", "options": "Art"}, "properties": [
            {"id": "mappings", "value": [{"type": "value", "options": {
                "Notruf 112": {"color": "red", "index": 0}, "Technik": {"color": "blue", "index": 1}}}]},
            {"id": "custom.cellOptions", "value": {"type": "color-background"}}]}]), w=14, h=6, newline=False)
    b.add(table(
        "Wartungsfenster",
        "SELECT start_at AS \"Beginn\", end_at AS \"Ende\", coalesce(site_id, 'alle') AS \"Standort\", "
        "coalesce(network, 'alle') AS \"Netz\", note AS \"Notiz\", "
        "CASE WHEN start_at <= now() THEN 'läuft' ELSE 'geplant' END AS \"Status\" "
        "FROM maintenance WHERE end_at > now() ORDER BY start_at",
        "Laufende und geplante Wartungsfenster: in dieser Zeit wird nicht alarmiert.", result_col=None),
        w=10, h=6, x=14)
    b.add(table(
        "Aktueller Zustand je Leitung",
        f"SELECT s.name AS \"Standort\", l.label AS \"Leitung\", {SVC_SHORT.format(col=SVC_LINE)} AS \"Nummer\", "
        f"l.network AS \"Netz\", "
        f"CASE l.kind WHEN 'mobile' THEN 'Mobilfunk' ELSE 'VoIP' END AS \"Art\", "
        f"t.time AS \"Letzter Test\", {LABEL.format(col='t.result')} AS \"Ergebnis\", t.reason AS \"Grund\", "
        f"t.gsm_network AS \"Funknetz\", t.gsm_signal_dbm AS \"Signal dBm\" "
        f"FROM lines l JOIN sites s ON s.id = l.site_id "
        f"LEFT JOIN LATERAL (SELECT * FROM tests x WHERE x.line_id = l.id ORDER BY x.time DESC LIMIT 1) t ON true "
        f"WHERE l.enabled AND s.enabled AND ('__all' IN ($network) OR l.network IN ($network)) "
        f"AND ('__all' IN ($site) OR l.site_id IN ($site)) AND ('__all' IN ($service) OR {SVC_LINE} IN ($service)) "
        f"ORDER BY s.name, l.position, l.id",
        "Letzter Test jeder aktiven Leitung, unabhängig vom gewählten Zeitraum."), h=9)
    b.add(table(
        "Probes",
        "SELECT s.name AS \"Standort\", h.time AS \"Letztes Lebenszeichen\", "
        "CASE WHEN h.time > now() - interval '3 minutes' THEN 'online' "
        "WHEN h.time IS NULL THEN 'nie gemeldet' ELSE 'offline' END AS \"Zustand\", "
        "h.version AS \"Version\", h.remote_ip AS \"IP\", h.outbox AS \"Warteschlange\" "
        "FROM sites s LEFT JOIN LATERAL (SELECT * FROM probe_health p WHERE p.site_id = s.id "
        "ORDER BY p.time DESC LIMIT 1) h ON true "
        "WHERE s.enabled AND ('__all' IN ($site) OR s.id IN ($site)) ORDER BY s.name",
        "„online“ = Lebenszeichen in den letzten 3 Minuten. Warteschlange = Ergebnisse, die die Probe "
        "noch nicht übertragen konnte.", result_col=None,
        extra_overrides=[{"matcher": {"id": "byName", "options": "Zustand"}, "properties": [
            {"id": "mappings", "value": [{"type": "value", "options": {
                "online": {"color": "green", "index": 0}, "offline": {"color": "red", "index": 1},
                "nie gemeldet": {"color": "text", "index": 2}}}]},
            {"id": "custom.cellOptions", "value": {"type": "color-background"}}]}]), w=12, h=8, newline=False)
    b.add(table(
        "Fehlgeschlagene Tests (Zeitraum)",
        f"SELECT t.time AS \"Zeit\", t.site_id AS \"Standort\", t.line_label AS \"Leitung\", "
        f"{SVC_SHORT.format(col=SVC)} AS \"Nummer\", t.network AS \"Netz\", "
        f"{LABEL.format(col='t.result')} AS \"Ergebnis\", t.reason AS \"Grund\", t.sip_code AS \"SIP\" "
        f"FROM tests t WHERE {FILTER} AND NOT t.available ORDER BY t.time DESC LIMIT 500",
        "Alle Tests außer OK, neueste zuerst (höchstens 500)."), w=12, h=8, x=12)
    return dashboard("notruf-lagebild", "Notruf – Lagebild", b, "now-24h", "1m",
                     "Zustand je Notrufnummer, Netz, Leitung und Probe")


# ------------------------------------------------------------------------------ Verlauf
def verlauf() -> dict:
    b = Board()
    b.add(timeseries(
        "Verfügbarkeit je Notrufnummer und Netz",
        f"SELECT $__timeGroupAlias(t.time, $__interval), {SVC_NET} AS metric, {AVAIL} AS value "
        f"FROM tests t WHERE {FILTER} GROUP BY 1, 2 ORDER BY 1",
        "percent", "OK-Anteil je Netz und Zeitabschnitt (mindestens 1 h). Die genaue Verfügbarkeit "
        "über den ganzen Zeitraum steht in der Tabelle unten.", minv=0, maxv=100, calcs=("min",)), h=9)
    b.add(timeseries(
        "Verfügbarkeit je Standort",
        f"SELECT $__timeGroupAlias(t.time, $__interval), coalesce(s.name, t.site_id) AS metric, {AVAIL} AS value "
        f"FROM tests t LEFT JOIN sites s ON s.id = t.site_id WHERE {FILTER} GROUP BY 1, 2 ORDER BY 1",
        "percent", "Fällt nur ein Standort ab, liegt die Ursache eher dort (Anschluss, Probe, Funkversorgung).",
        minv=0, maxv=100, calcs=("min",)), h=9)
    b.add(timeseries(
        "Ergebnisse",
        f"SELECT $__timeGroupAlias(t.time, $__interval), {LABEL.format(col='t.result')} AS metric, "
        f"count(*) AS value FROM tests t WHERE {FILTER} GROUP BY 1, 2 ORDER BY 1",
        "short", "Anzahl Tests je Ergebnisklasse.", bars=True, stacked=True, calcs=("sum",)), h=8)
    b.add(table(
        "Verfügbarkeit je Standort, Notrufnummer und Netz (Zeitraum)",
        f"SELECT coalesce(s.name, t.site_id) AS \"Standort\", {SVC_SHORT.format(col=SVC)} AS \"Nummer\", "
        f"t.network AS \"Netz\", "
        f"count(*) AS \"Tests\", count(*) FILTER (WHERE t.counted) AS \"gezählt\", "
        f"count(*) FILTER (WHERE t.available) AS \"OK\", {AVAIL} AS \"Verfügbarkeit %\", "
        + ", ".join(f"count(*) FILTER (WHERE t.result = '{k}') AS \"{v}\"" for k, v in CLASSES.items() if k != "ok")
        + f" FROM tests t LEFT JOIN sites s ON s.id = t.site_id WHERE {FILTER} GROUP BY 1, 2, 3 ORDER BY 1, 2, 3",
        "Grundlage für den Bericht an die Leitstelle.", result_col=None,
        extra_overrides=[{"matcher": {"id": "byName", "options": "Verfügbarkeit %"}, "properties": [
            {"id": "decimals", "value": 2},
            {"id": "thresholds", "value": {"mode": "absolute", "steps": [
                {"color": "red", "value": None}, {"color": "orange", "value": 99}, {"color": "green", "value": 99.9}]}},
            {"id": "custom.cellOptions", "value": {"type": "color-text"}}]}]), h=9)
    b.add(timeseries(
        "Aufbauzeit je Netz",
        f"SELECT $__timeGroupAlias(t.time, $__interval), {SVC_NET} AS metric, avg(t.setup_ms) AS value "
        f"FROM tests t WHERE {FILTER} AND t.setup_ms IS NOT NULL GROUP BY 1, 2 ORDER BY 1",
        "ms", "Mittlere Zeit von der Wahl bis zur Annahme beim Prüfsystem."), w=12, h=8, newline=False)
    b.add(timeseries(
        "Signal je Mobilfunk-Leitung",
        f"SELECT $__timeGroupAlias(t.time, $__interval), t.site_id || ' / ' || t.line_label AS metric, "
        f"avg(t.gsm_signal_dbm) AS value FROM tests t WHERE {FILTER} AND t.gsm_signal_dbm IS NOT NULL "
        f"GROUP BY 1, 2 ORDER BY 1",
        "dBm", "Signalstärke laut Gateway beim Test (Yeastar, CSQ umgerechnet)."), w=12, h=8, x=12)
    return dashboard("notruf-verlauf", "Notruf – Verlauf", b, "now-7d", "5m",
                     "Verfügbarkeit, Ergebnisse, Aufbauzeit und Signal im Zeitverlauf; Wartungen und Alarme "
                     "als Markierung", annos=True)


DASHBOARDS = {"notruf-lagebild.json": lagebild, "notruf-verlauf.json": verlauf}


def render() -> dict[str, str]:
    return {name: json.dumps(fn(), ensure_ascii=False, indent=2) + "\n" for name, fn in DASHBOARDS.items()}


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    for name, text in render().items():
        (OUT / name).write_text(text, encoding="utf-8")
        print("written", OUT / name)

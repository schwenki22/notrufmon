"""Availability reports for the emergency call centre: web page, PDF, CSV.

Availability = OK / counted tests ("Probe gestört" is not counted), as everywhere.
"ohne Wartung" additionally leaves out tests that fall into a maintenance window
covering them (all / that site / that network).

Outages are derived from the test results themselves (not from the alarms), so a
report does not depend on how alerting was set up: a run of consecutive failed
counted tests of one line, ended by the next OK test. Runs shorter than the
alerting threshold (default 2 tests) are counted as single failures, not listed.
"""
from __future__ import annotations

import csv
import dataclasses
import datetime as dt
import io

from .db import Database
from .results import CLASSES, service_short

UTC = dt.timezone.utc
FAIL_CLASSES = [k for k in CLASSES if k not in ("ok", "probe_error")]
MAX_OUTAGES = 1000

# a test lies in a maintenance window that covers its site and network
IN_MAINT = ("EXISTS (SELECT 1 FROM maintenance m WHERE t.time >= m.start_at AND t.time < m.end_at "
            "AND (m.site_id IS NULL OR m.site_id = t.site_id) AND (m.network IS NULL OR m.network = t.network))")


@dataclasses.dataclass
class Period:
    start: dt.datetime          # aware, inclusive
    end: dt.datetime            # aware, exclusive
    label: str

    @classmethod
    def days(cls, first: dt.date, last: dt.date, tz) -> "Period":
        """Whole local days first..last (inclusive)."""
        if last < first:
            raise ValueError("Das Ende liegt vor dem Beginn")
        if (last - first).days > 400:
            raise ValueError("Ein Bericht darf höchstens 400 Tage umfassen")
        s = dt.datetime.combine(first, dt.time(), tz)
        e = dt.datetime.combine(last + dt.timedelta(days=1), dt.time(), tz)
        label = f"{first:%d.%m.%Y} – {last:%d.%m.%Y}" if first != last else f"{first:%d.%m.%Y}"
        return cls(s, e, label)

    @classmethod
    def month(cls, year: int, month: int, tz) -> "Period":
        first = dt.date(year, month, 1)
        nxt = dt.date(year + (month == 12), month % 12 + 1, 1)
        p = cls.days(first, nxt - dt.timedelta(days=1), tz)
        p.label = f"{MONTHS[month - 1]} {year}"
        return p


MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
          "November", "Dezember"]


def previous_month(now_local: dt.datetime) -> tuple[int, int]:
    y, m = now_local.year, now_local.month - 1
    return (y - 1, 12) if m == 0 else (y, m)


def pct(ok: int, n: int) -> float | None:
    return round(100.0 * ok / n, 3) if n else None


def duration_text(seconds: float | None) -> str:
    if seconds is None:
        return "–"
    m = int(round(seconds / 60))
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    return f"{h} h {m:02d} min" if h < 48 else f"{h // 24} d {h % 24} h"


SVC = "coalesce(t.service, '112')"
SERVICE_CHOICES = {"": "112 und 113", "112": "Notruf 112", "113": "Polizei 113", "test": "Testziele",
                   "all": "alle (auch Testziele)"}


def service_label(service: str | None) -> str:
    return {None: "Notruf 112 / 113", "": "Notruf 112 / 113", "112": "Notruf 112", "113": "Polizei 113",
            "test": "Testziele", "all": "Notruf und Testziele"}.get(service, service or "")


def _filters(site: str | None, network: str | None, service: str | None = None) -> tuple[str, list]:
    """service None: the emergency numbers 112 and 113 (test targets are not part of a report);
    'all': everything; otherwise that number ('112', '113', 'test')."""
    sql, args = "", []
    if not service:
        sql += f" AND {SVC} IN ('112', '113')"
    elif service != "all":
        sql += f" AND {SVC} = %s"
        args.append(service)
    if site:
        sql += " AND t.site_id = %s"
        args.append(site)
    if network:
        sql += " AND t.network = %s"
        args.append(network)
    return sql, args


def _agg_cols() -> str:
    by_class = ", ".join(f"count(*) FILTER (WHERE t.result = '{k}') AS \"{k}\"" for k in CLASSES)
    return (f"count(*) AS n, count(*) FILTER (WHERE t.counted) AS counted, "
            f"count(*) FILTER (WHERE t.available) AS ok, "
            f"count(*) FILTER (WHERE t.counted AND NOT {IN_MAINT}) AS counted_nm, "
            f"count(*) FILTER (WHERE t.available AND NOT {IN_MAINT}) AS ok_nm, "
            f"avg(t.setup_ms) FILTER (WHERE t.available) AS setup_ms, {by_class}")


def _finish(row: dict) -> dict:
    row = dict(row)
    row["pct"] = pct(row["ok"], row["counted"])
    row["pct_nm"] = pct(row["ok_nm"], row["counted_nm"])
    row["failed"] = sum(row[k] for k in FAIL_CLASSES)
    row["setup_ms"] = round(row["setup_ms"]) if row.get("setup_ms") is not None else None
    return row


def build(db: Database, period: Period, site: str | None = None, network: str | None = None,
          fail_tests: int = 2, now: dt.datetime | None = None, service: str | None = None) -> dict:
    now = now or dt.datetime.now(UTC)
    f_sql, f_args = _filters(site, network, service)
    base = [period.start, period.end, *f_args]
    where = f"t.time >= %s AND t.time < %s{f_sql}"

    total = _finish(db.query(f"SELECT {_agg_cols()} FROM tests t WHERE {where}", base)[0])
    by_network = [_finish(r) for r in db.query(
        f"SELECT {SVC} AS service, t.network, {_agg_cols()} FROM tests t WHERE {where} "
        f"GROUP BY 1, t.network ORDER BY 1, t.network", base)]
    by_site = [_finish(r) for r in db.query(
        f"SELECT t.site_id, coalesce(s.name, t.site_id) AS site_name, {SVC} AS service, t.network, {_agg_cols()} "
        f"FROM tests t LEFT JOIN sites s ON s.id = t.site_id WHERE {where} "
        f"GROUP BY t.site_id, s.name, 3, t.network ORDER BY 2, 3, t.network", base)]

    # outages: gaps-and-islands over the counted tests of each line
    runs = db.query(f"""
        WITH x AS (
          SELECT t.line_id, t.time, t.available, t.result, t.reason, t.site_id, t.network, t.line_label,
                 {SVC} AS service, {IN_MAINT} AS maint,
                 sum(CASE WHEN t.available THEN 1 ELSE 0 END) OVER (PARTITION BY t.line_id ORDER BY t.time) AS grp
          FROM tests t WHERE t.counted AND {where}),
        f AS (
          SELECT line_id, grp, min(time) AS start_at, count(*) AS n, bool_and(maint) AS all_maint,
                 bool_or(maint) AS any_maint, mode() WITHIN GROUP (ORDER BY result) AS result,
                 (array_agg(reason ORDER BY time DESC))[1] AS reason, max(site_id) AS site_id,
                 max(network) AS network, max(line_label) AS line_label, max(service) AS service
          FROM x WHERE NOT available GROUP BY line_id, grp),
        o AS (SELECT line_id, grp, min(time) AS ok_at FROM x WHERE available GROUP BY line_id, grp)
        SELECT f.*, o.ok_at AS end_at, coalesce(s.name, f.site_id) AS site_name
        FROM f LEFT JOIN o ON o.line_id = f.line_id AND o.grp = f.grp + 1
        LEFT JOIN sites s ON s.id = f.site_id
        ORDER BY f.start_at""", base)
    outages, singles = [], {}
    for r in runs:
        if r["n"] < fail_tests:
            k = (r["service"], r["network"])
            singles[k] = singles.get(k, 0) + r["n"]
            continue
        end = r["end_at"]
        r = dict(r, ongoing=end is None, cause=CLASSES.get(r["result"], r["result"]),
                 maint="ja" if r["all_maint"] else ("teilweise" if r["any_maint"] else "nein"))
        r["duration_s"] = ((end or min(now, period.end)) - r["start_at"]).total_seconds()
        outages.append(r)
    outage_total = {}
    for o in outages:
        if o["maint"] != "ja":
            k = (o["service"], o["network"])
            outage_total[k] = outage_total.get(k, 0) + o["duration_s"]
    for r in by_network:
        k = (r["service"], r["network"])
        mine = [o for o in outages if (o["service"], o["network"]) == k]
        r["singles"] = singles.get(k, 0)
        r["outages"] = len(mine)
        r["outages_maint"] = sum(1 for o in mine if o["maint"] == "ja")
        r["outage_s"] = outage_total.get(k)

    m_args, m_sql = [period.end, period.start], ""
    if site:
        m_sql += " AND (m.site_id IS NULL OR m.site_id = %s)"
        m_args.append(site)
    if network:
        m_sql += " AND (m.network IS NULL OR m.network = %s)"
        m_args.append(network)
    windows = db.query("SELECT m.*, coalesce(s.name, m.site_id) AS site_name FROM maintenance m "
                       "LEFT JOIN sites s ON s.id = m.site_id WHERE m.start_at < %s AND m.end_at > %s"
                       + m_sql + " ORDER BY m.start_at", m_args)

    a_args, a_sql = [period.start, period.end], ""
    if site:
        a_sql += " AND (site_id IS NULL OR site_id = %s)"
        a_args.append(site)
    if network:
        a_sql += " AND (network IS NULL OR network = %s)"
        a_args.append(network)
    alarms = db.query("SELECT time, kind, text FROM alert_log WHERE time >= %s AND time < %s "
                      "AND kind IN ('alarm', 'ok')" + a_sql + " ORDER BY time LIMIT 500", a_args)

    technical = db.query(
        f"SELECT coalesce(s.name, t.site_id) AS site_name, t.line_label, {SVC} AS service, t.network, "
        f"count(*) AS n, (array_agg(t.reason ORDER BY t.time DESC))[1] AS reason FROM tests t "
        f"LEFT JOIN sites s ON s.id = t.site_id WHERE {where} AND t.result = 'probe_error' "
        f"GROUP BY 1, 2, 3, 4 ORDER BY n DESC", base)

    return {"period": period, "site": site, "network": network, "service": service or None, "generated": now,
            "fail_tests": fail_tests,
            "total": total, "by_network": by_network, "by_site": by_site,
            "outages": outages[:MAX_OUTAGES], "outages_cut": len(outages) > MAX_OUTAGES,
            "windows": windows, "alarms": alarms, "technical": technical}


# ----------------------------------------------------------------------------- CSV
CSV_COLUMNS = ["Zeit", "Standort", "Leitung", "Notrufnummer", "Netz", "Art", "Testrufnummer", "Ergebnis", "Grund", "verfügbar",
               "gezählt", "in Wartung", "SIP-Code", "Aufbauzeit ms", "übermittelte Rufnummer", "Ton zur Leitstelle",
               "Ton zurück", "Funknetz", "Signal dBm"]


def tests_csv(db: Database, period: Period, tz, site: str | None = None, network: str | None = None,
              service: str | None = None) -> str:
    """All tests of the period, one row each. Semicolon + UTF-8 BOM: opens directly in Excel (de)."""
    f_sql, f_args = _filters(site, network, service)
    rows = db.query(
        f"SELECT t.time, coalesce(s.name, t.site_id) AS site, t.line_label, {SVC} AS service, t.network, t.kind, "
        f"t.expected_cli, "
        f"t.result, t.reason, t.available, t.counted, {IN_MAINT} AS maint, t.sip_code, t.setup_ms, "
        f"t.delivered_cli, t.audio_up, t.audio_down, t.gsm_network, t.gsm_signal_dbm "
        f"FROM tests t LEFT JOIN sites s ON s.id = t.site_id WHERE t.time >= %s AND t.time < %s{f_sql} "
        f"ORDER BY t.time", [period.start, period.end, *f_args])
    yn = {True: "ja", False: "nein", None: ""}
    out = io.StringIO()
    out.write("﻿")
    w = csv.writer(out, delimiter=";", lineterminator="\r\n")
    w.writerow(CSV_COLUMNS)
    for r in rows:
        w.writerow([r["time"].astimezone(tz).strftime("%Y-%m-%d %H:%M:%S"), r["site"], r["line_label"],
                    service_short(r["service"]), r["network"],
                    {"mobile": "Mobilfunk", "voip": "VoIP"}.get(r["kind"], r["kind"] or ""), r["expected_cli"],
                    CLASSES.get(r["result"], r["result"]), r["reason"] or "", yn[r["available"]], yn[r["counted"]],
                    yn[r["maint"]], r["sip_code"] or "", round(r["setup_ms"]) if r["setup_ms"] is not None else "",
                    r["delivered_cli"] or "", yn[r["audio_up"]], yn[r["audio_down"]], r["gsm_network"] or "",
                    r["gsm_signal_dbm"] if r["gsm_signal_dbm"] is not None else ""])
    return out.getvalue()


# ----------------------------------------------------------------------------- PDF
def outages_text(r: dict) -> str:
    n, m = r.get("outages", 0), r.get("outages_maint", 0)
    return f"{n} ({m} in Wartung)" if m else str(n)


def _fmt_pct(v) -> str:
    return "–" if v is None else f"{v:.2f} %".replace(".", ",")


def render_pdf(rep: dict, tz, title_site: str | None = None) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    def lt(t, fmt="%d.%m.%Y %H:%M"):
        return t.astimezone(tz).strftime(fmt) if t else "–"

    ss = getSampleStyleSheet()
    body = ParagraphStyle("b", parent=ss["BodyText"], fontSize=8.5, leading=11)
    small = ParagraphStyle("s", parent=body, fontSize=7.5, leading=9.5)
    petrol, petrol_light, line = colors.HexColor("#005F69"), colors.HexColor("#C5E0E4"), colors.HexColor("#009BA5")
    h1 = ParagraphStyle("h1", parent=ss["Heading1"], fontSize=16, spaceAfter=4, textColor=petrol)
    h2 = ParagraphStyle("h2", parent=ss["Heading2"], fontSize=11.5, spaceBefore=10, spaceAfter=4, textColor=petrol)
    red, orange, green = colors.HexColor("#c62828"), colors.HexColor("#ef6c00"), colors.HexColor("#2e7d32")

    def color_for(v):
        return colors.black if v is None else (green if v >= 99.9 else orange if v >= 99 else red)

    head = ParagraphStyle("hd", parent=small, fontName="Helvetica-Bold")
    head_r = ParagraphStyle("hdr", parent=head, alignment=2)

    def table(data, widths, pct_cols=(), wrap_cols=(), num_cols=()):
        """num_cols: right-aligned (numbers); everything else left. Headers wrap."""
        rows = [[Paragraph(str(c), head_r if i in num_cols else head) for i, c in enumerate(data[0])]]
        rows += [[Paragraph(str(c), small) if i in wrap_cols else c for i, c in enumerate(row)] for row in data[1:]]
        t = Table(rows, colWidths=[w * mm for w in widths], repeatRows=1)
        style = [("FONT", (0, 1), (-1, -1), "Helvetica", 8),
                 ("BACKGROUND", (0, 0), (-1, 0), petrol_light),
                 ("LINEBELOW", (0, 0), (-1, 0), 0.8, line),
                 ("LINEBELOW", (0, 1), (-1, -1), 0.25, petrol_light),
                 ("VALIGN", (0, 0), (-1, -1), "TOP")]
        for c in num_cols:
            style.append(("ALIGN", (c, 1), (c, -1), "RIGHT"))
        for r in range(1, len(data)):
            for c, v in pct_cols:
                style.append(("TEXTCOLOR", (c, r), (c, r), color_for(v[r - 1])))
        t.setStyle(TableStyle(style))
        return t

    story = [Paragraph(f"Verfügbarkeitsbericht {service_label(rep.get('service'))}", h1)]
    scope = []
    if rep["site"]:
        scope.append(f"Standort {title_site or rep['site']}")
    if rep["network"]:
        scope.append(f"Netz {rep['network']}")
    if rep.get("service"):
        scope.append(SERVICE_CHOICES.get(rep["service"], rep["service"]))
    story.append(Paragraph(f"<b>Zeitraum:</b> {rep['period'].label} &nbsp; &nbsp; <b>Umfang:</b> "
                           f"{', '.join(scope) or 'alle Standorte und Netze'} &nbsp; &nbsp; "
                           f"<b>Erstellt:</b> {lt(rep['generated'])}", body))
    story.append(Spacer(1, 3 * mm))
    tot = rep["total"]
    story.append(Paragraph(
        f"Gesamtverfügbarkeit <b>{_fmt_pct(tot['pct'])}</b> ({tot['ok']} von {tot['counted']} gezählten "
        f"Testanrufen OK), ohne Wartungsfenster <b>{_fmt_pct(tot['pct_nm'])}</b>. "
        f"Verfügbarkeit = Anteil der Testanrufe, die mit richtiger Rufnummer und Ton in beide Richtungen beim "
        f"Prüfsystem ankamen. Störungen der Messtechnik („Probe gestört“, {tot['probe_error']} Tests) zählen "
        f"nicht. Ausfall = mindestens {rep['fail_tests']} Testanrufe einer Leitung in Folge nicht OK.", body))

    story.append(Paragraph("Verfügbarkeit je Notrufnummer und Netz", h2))
    hdr = ["Nummer", "Netz", "Tests", "gezählt", "OK", "Verfügbarkeit", "ohne Wartung", "Ausfälle", "Ausfallzeit*",
           "Einzelausf.", "Aufbau ms"]
    data = [hdr] + [[service_short(r["service"]), r["network"] or "–", r["n"], r["counted"], r["ok"],
                     _fmt_pct(r["pct"]), _fmt_pct(r["pct_nm"]), outages_text(r),
                     duration_text(r["outage_s"]) if r["outage_s"] else "–", r["singles"],
                     r["setup_ms"] if r["setup_ms"] is not None else "–"] for r in rep["by_network"]]
    story.append(table(data, [16, 30, 18, 18, 18, 26, 26, 30, 26, 20, 20], num_cols=range(2, 11),
                       pct_cols=[(5, [r["pct"] for r in rep["by_network"]]),
                                 (6, [r["pct_nm"] for r in rep["by_network"]])]))
    story.append(Paragraph("* Summe der Ausfälle außerhalb von Wartungsfenstern, vom ersten fehlgeschlagenen bis "
                           "zum nächsten erfolgreichen Testanruf.", small))

    story.append(Paragraph("Verfügbarkeit je Standort, Notrufnummer und Netz", h2))
    cls_cols = [k for k in FAIL_CLASSES]
    hdr = ["Standort", "Nummer", "Netz", "gezählt", "OK", "Verfügbarkeit", "ohne Wartung"] + \
        [CLASSES[k] for k in cls_cols] + ["Probe gestört"]
    data = [hdr] + [[r["site_name"], service_short(r["service"]), r["network"] or "–", r["counted"], r["ok"],
                     _fmt_pct(r["pct"]), _fmt_pct(r["pct_nm"])] + [r[k] for k in cls_cols] + [r["probe_error"]]
                    for r in rep["by_site"]]
    story.append(table(data, [36, 16, 22, 17, 17, 23, 23] + [21] * len(cls_cols) + [19],
                       num_cols=range(3, 8 + len(cls_cols)),
                       pct_cols=[(5, [r["pct"] for r in rep["by_site"]]), (6, [r["pct_nm"] for r in rep["by_site"]])]))

    story.append(Paragraph(f"Ausfälle ({len(rep['outages'])})", h2))
    if rep["outages"]:
        data = [["Beginn", "Ende", "Dauer", "Standort", "Leitung", "Nummer", "Netz", "Tests", "Ursache",
                 "Wartung"]] + [
            [lt(o["start_at"]), "dauert an" if o["ongoing"] else lt(o["end_at"]), duration_text(o["duration_s"]),
             o["site_name"], o["line_label"] or "", service_short(o["service"]), o["network"] or "", o["n"],
             o["cause"] + (f": {o['reason']}" if o["reason"] else ""), o["maint"]] for o in rep["outages"]]
        story.append(table(data, [27, 27, 19, 30, 26, 15, 19, 11, 76, 16], wrap_cols=(3, 4, 8), num_cols=(2, 7)))
        if rep["outages_cut"]:
            story.append(Paragraph(f"Nur die ersten {MAX_OUTAGES} Ausfälle; alle Einzelheiten im CSV-Export.", small))
    else:
        story.append(Paragraph("Keine Ausfälle im Zeitraum.", body))

    story.append(Paragraph("Wartungsfenster", h2))
    if rep["windows"]:
        data = [["Beginn", "Ende", "Dauer", "Standort", "Netz", "Notiz"]] + [
            [lt(w["start_at"]), lt(w["end_at"]), duration_text((w["end_at"] - w["start_at"]).total_seconds()),
             w["site_name"] or "alle", w["network"] or "alle", w["note"] or ""] for w in rep["windows"]]
        story.append(table(data, [30, 30, 22, 40, 26, 120], wrap_cols=(5,), num_cols=(2,)))
    else:
        story.append(Paragraph("Keine Wartungsfenster im Zeitraum.", body))

    story.append(Paragraph("Störungen der Messtechnik (zählen nicht zur Verfügbarkeit)", h2))
    if rep["technical"]:
        data = [["Standort", "Leitung", "Netz", "Tests", "letzter Grund"]] + [
            [r["site_name"], r["line_label"] or "", r["network"] or "", r["n"], r["reason"] or ""]
            for r in rep["technical"]]
        story.append(table(data, [40, 34, 26, 16, 150], wrap_cols=(4,), num_cols=(3,)))
    else:
        story.append(Paragraph("Keine.", body))

    if rep["alarms"]:
        story.append(Paragraph("Gemeldete Alarme", h2))
        data = [["Zeit", "Meldung"]] + [[lt(a["time"]), a["text"]] for a in rep["alarms"]]
        story.append(table(data, [30, 236], wrap_cols=(1,)))

    buf = io.BytesIO()

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.grey)
        canvas.setStrokeColor(line)
        canvas.setLineWidth(0.8)
        canvas.line(12 * mm, 10 * mm, landscape(A4)[0] - 12 * mm, 10 * mm)
        canvas.drawString(12 * mm, 7 * mm, f"© artelis s.a. · Luxembourg – Verfügbarkeitsbericht {service_label(rep.get('service'))} – "
                                           f"{rep['period'].label}")
        canvas.drawRightString(landscape(A4)[0] - 12 * mm, 7 * mm, f"Seite {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm,
                            topMargin=12 * mm, bottomMargin=14 * mm, title=f"Verfügbarkeitsbericht {service_label(rep.get('service'))}",
                            author="artelis s.a. · Luxembourg", subject=rep["period"].label)
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def filename(rep: dict, ext: str) -> str:
    p = rep["period"]
    last = (p.end - dt.timedelta(seconds=1)).date()
    span = f"{p.start.date():%Y-%m}" if p.start.day == 1 and (p.end.day == 1) and \
        (p.end.date() - p.start.date()).days in (28, 29, 30, 31) else f"{p.start.date():%Y%m%d}-{last:%Y%m%d}"
    extra = "".join(f"-{x}" for x in (rep.get("site"), rep.get("network"), rep.get("service")) if x)
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in extra)
    return f"notruf112-verfuegbarkeit-{span}{safe}.{ext}"

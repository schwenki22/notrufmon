"""Availability reports against a real PostgreSQL (skipped without): numbers, outages, maintenance,
CSV, PDF and the monthly mail."""
import datetime as dt
import os
import uuid
from zoneinfo import ZoneInfo

import pytest

from notrufmon.server import reports

LUX = ZoneInfo("Europe/Luxembourg")
DSN = os.environ.get("NOTRUFMON_TEST_DSN", "postgresql://notrufmon:notrufmon@127.0.0.1:5432/notrufmon_test")
DAY = dt.datetime(2026, 11, 10, 0, 0, tzinfo=LUX)        # inside November 2026


def test_period_and_helpers():
    p = reports.Period.month(2026, 11, LUX)
    assert p.label == "November 2026" and p.start == dt.datetime(2026, 11, 1, tzinfo=LUX)
    assert p.end == dt.datetime(2026, 12, 1, tzinfo=LUX)
    assert reports.Period.month(2026, 12, LUX).end == dt.datetime(2027, 1, 1, tzinfo=LUX)
    assert reports.previous_month(dt.datetime(2027, 1, 3, tzinfo=LUX)) == (2026, 12)
    assert reports.duration_text(45 * 60) == "45 min" and reports.duration_text(3 * 3600 + 5 * 60) == "3 h 05 min"
    with pytest.raises(ValueError):
        reports.Period.days(dt.date(2026, 11, 5), dt.date(2026, 11, 1), LUX)
    assert reports.filename({"period": p, "site": None, "network": "POST"}, "pdf") == \
        "notruf112-verfuegbarkeit-2026-11-POST.pdf"


@pytest.fixture()
def db():
    psycopg = pytest.importorskip("psycopg")
    try:
        conn = psycopg.connect(DSN, autocommit=True, connect_timeout=3)
    except Exception as e:
        pytest.skip(f"no test database: {e}")
    for t in ("lines", "sites", "tests", "calls_in", "probe_health", "settings", "alert_state", "alert_log",
              "maintenance"):
        conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    conn.close()
    from notrufmon.server.db import Database
    from notrufmon.server.store import Store
    d = Database(DSN)
    d.ensure_schema()
    s = Store(d)
    s.create_site("esch", {"name": "Esch"})
    s.create_site("wiltz", {"name": "Wiltz"})
    lines = {}
    for sid in ("esch", "wiltz"):
        for net in ("POST", "Orange"):
            lines[(sid, net)] = s.add_line(sid, {"label": f"{net} Mobil", "kind": "mobile", "network": net,
                                                 "cli": "+352621000001", "target": "112", "sip_domain": "gw", "username": "u"})
    d.lines = lines
    yield d
    d.close()


def _add(db, sid, net, results, start=DAY, step_min=15):
    """results in time order: 'ok', 'nd' (not delivered), 'na' (no audio), 'pe' (probe error)."""
    m = {"ok": "ok", "nd": "not_delivered", "na": "no_audio", "pe": "probe_error"}
    for i, r in enumerate(results):
        res = m[r]
        db.execute("INSERT INTO tests (id, time, site_id, line_id, line_label, kind, network, expected_cli, result, "
                   "reason, available, counted, setup_ms) VALUES (%s,%s,%s,%s,%s,'mobile',%s,'+352621000001',%s,%s,"
                   "%s,%s,%s)",
                   (str(uuid.uuid4()), start + dt.timedelta(minutes=i * step_min), sid, db.lines[(sid, net)],
                    f"{net} Mobil", net, res, "503 Service Unavailable" if res == "not_delivered" else None,
                    res == "ok", res != "probe_error", 2500 if res == "ok" else None))


def test_numbers_outages_and_maintenance(db):
    # Esch POST: 10 tests, one outage of 3 tests (45 min until the next OK), one single failure
    _add(db, "esch", "POST", ["ok", "nd", "nd", "nd", "ok", "ok", "na", "ok", "ok", "ok"])
    # Esch Orange: all OK plus one probe error (not counted)
    _add(db, "esch", "Orange", ["ok", "ok", "pe", "ok"])
    # Wiltz POST: outage of 2 tests fully inside a maintenance window for POST
    _add(db, "wiltz", "POST", ["ok", "nd", "nd", "ok"])
    db.execute("INSERT INTO maintenance (start_at, end_at, site_id, network, note) "
               "VALUES (%s, %s, 'wiltz', 'POST', 'Kernnetz')",
               (DAY + dt.timedelta(minutes=10), DAY + dt.timedelta(minutes=40)))
    rep = reports.build(db, reports.Period.month(2026, 11, LUX), fail_tests=2,
                        now=dt.datetime(2026, 12, 2, tzinfo=LUX))
    net = {r["network"]: r for r in rep["by_network"]}
    post, orange = net["POST"], net["Orange"]
    assert (post["counted"], post["ok"]) == (14, 8) and post["pct"] == round(100 * 8 / 14, 3)
    assert (post["counted_nm"], post["ok_nm"]) == (12, 8)        # the two Wiltz failures were in maintenance
    assert post["outages"] == 2 and post["singles"] == 1
    assert post["outage_s"] == 45 * 60                           # only Esch counts, Wiltz was maintenance
    assert orange["n"] == 4 and orange["counted"] == 3 and orange["pct"] == 100.0 and orange["probe_error"] == 1
    assert rep["total"]["counted"] == 17 and rep["total"]["probe_error"] == 1
    o = rep["outages"]
    assert [(x["site_name"], x["n"], x["maint"]) for x in o] == [("Esch", 3, "nein"), ("Wiltz", 2, "ja")]
    assert o[0]["cause"] == "Nicht zugestellt" and "503" in o[0]["reason"] and not o[0]["ongoing"]
    assert o[0]["start_at"] == DAY + dt.timedelta(minutes=15) and o[0]["end_at"] == DAY + dt.timedelta(minutes=60)
    assert rep["windows"][0]["note"] == "Kernnetz"
    assert rep["technical"][0]["n"] == 1 and rep["technical"][0]["site_name"] == "Esch"
    by_site = {(r["site_name"], r["network"]): r for r in rep["by_site"]}
    assert by_site[("Esch", "POST")]["not_delivered"] == 3 and by_site[("Esch", "POST")]["no_audio"] == 1

    # filters
    r2 = reports.build(db, reports.Period.month(2026, 11, LUX), site="wiltz", fail_tests=2)
    assert [r["network"] for r in r2["by_network"]] == ["POST"] and r2["total"]["counted"] == 4
    r3 = reports.build(db, reports.Period.month(2026, 11, LUX), network="Orange", fail_tests=2)
    assert r3["outages"] == [] and r3["windows"] == []           # the window was for POST only
    r4 = reports.build(db, reports.Period.month(2026, 11, LUX), site="esch", fail_tests=2)
    assert r4["windows"] == []                                    # ... and for Wiltz only
    # another month: empty
    assert reports.build(db, reports.Period.month(2026, 10, LUX))["total"]["n"] == 0


def test_ongoing_outage(db):
    _add(db, "esch", "POST", ["ok", "nd", "nd", "nd"])
    now = DAY + dt.timedelta(minutes=120)
    rep = reports.build(db, reports.Period.month(2026, 11, LUX), fail_tests=2, now=now)
    o = rep["outages"][0]
    assert o["ongoing"] and o["duration_s"] == (now - (DAY + dt.timedelta(minutes=15))).total_seconds()


def test_csv_and_pdf(db):
    _add(db, "esch", "POST", ["ok", "nd", "nd", "ok"])
    p = reports.Period.month(2026, 11, LUX)
    text = reports.tests_csv(db, p, LUX)
    rows = text.lstrip("﻿").splitlines()
    assert rows[0].startswith("Zeit;Standort;Leitung;Notrufnummer;Netz") and len(rows) == 5
    assert rows[1].startswith("2026-11-10 00:00:00;Esch;POST Mobil;112;POST;Mobilfunk") and ";2500;" in rows[1]
    assert "Nicht zugestellt;503 Service Unavailable;nein;ja;nein" in rows[2]
    rep = reports.build(db, p, fail_tests=2)
    pdf = reports.render_pdf(rep, LUX)
    assert pdf.startswith(b"%PDF") and len(pdf) > 2000
    assert reports.render_pdf(reports.build(db, reports.Period.month(2026, 10, LUX)), LUX).startswith(b"%PDF")


def test_monthly_report_mail(db):
    from notrufmon.server import alerter as al
    from notrufmon.server.config import Config
    from notrufmon.server.store import Store
    _add(db, "esch", "POST", ["ok", "nd", "nd", "ok"])
    store = Store(db)
    cfg = Config({"database": {"dsn": DSN}, "alerting": {"smtp": {"host": "mail.test", "from": "notruf@test"}}})
    sent = []
    a = al.Alerter(cfg, db, store, send=lambda smtp, to, subj, body, att=None: sent.append((to, subj, body, att)))
    now = dt.datetime(2026, 12, 1, 0, 5, tzinfo=LUX)
    assert a.monthly_report(now, al.load_settings(store)) is None and sent == []     # no recipients
    store.set_setting("report_to", "leitung@test")
    assert a.monthly_report(now, al.load_settings(store)) is True
    to, subj, body, att = sent[0]
    assert to == ["leitung@test"] and subj == "[Notruf 112] Verfügbarkeitsbericht November 2026"
    assert "POST: 50,00 % (1 Ausfälle)" in body
    assert att[0][0] == "notruf112-verfuegbarkeit-2026-11.pdf" and att[0][1].startswith(b"%PDF")
    assert a.monthly_report(now + dt.timedelta(hours=5), al.load_settings(store)) is None and len(sent) == 1
    # January: December had no tests -> nothing sent, month marked
    assert a.monthly_report(dt.datetime(2027, 1, 1, 1, tzinfo=LUX), al.load_settings(store)) is None
    assert len(sent) == 1 and store.get_setting("report_sent_month") == "2026-12"



def test_emergency_numbers_separated_and_filtered(db):
    _add(db, "esch", "POST", ["ok", "ok", "ok", "ok"])                       # 112 (default)
    _add(db, "wiltz", "POST", ["ok", "nd", "nd", "ok"])
    db.execute("UPDATE tests SET service = '113' WHERE site_id = 'wiltz'")   # these were 113 tests
    _add(db, "esch", "Orange", ["nd", "nd", "nd"])
    db.execute("UPDATE tests SET service = 'test' WHERE network = 'Orange'") # a lab number
    p = reports.Period.month(2026, 11, LUX)
    rep = reports.build(db, p, fail_tests=2)
    rows = {(r["service"], r["network"]): r for r in rep["by_network"]}
    assert set(rows) == {("112", "POST"), ("113", "POST")}                    # no test targets by default
    assert rows[("112", "POST")]["pct"] == 100.0 and rows[("113", "POST")]["pct"] == 50.0
    assert rows[("113", "POST")]["outages"] == 1 and rows[("112", "POST")]["outages"] == 0
    assert [o["service"] for o in rep["outages"]] == ["113"]
    assert rep["total"]["counted"] == 8
    only113 = reports.build(db, p, service="113")
    assert [(r["service"], r["network"]) for r in only113["by_network"]] == [("113", "POST")]
    lab = reports.build(db, p, service="test")
    assert [(r["service"], r["network"]) for r in lab["by_network"]] == [("test", "Orange")]
    assert len(reports.build(db, p, service="all")["by_network"]) == 3
    assert reports.filename(only113, "pdf") == "notruf112-verfuegbarkeit-2026-11-113.pdf"
    assert reports.render_pdf(only113, LUX).startswith(b"%PDF")
    text = reports.tests_csv(db, p, LUX, service="test")
    assert ";Test;Orange;" in text and ";112;" not in text

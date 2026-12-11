"""Alerting: rules (pure functions) and the engine against a real PostgreSQL (skipped without)."""
import datetime as dt
import email.policy
import os
import uuid

import pytest

from notrufmon.server import alerter as al

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
DSN = os.environ.get("NOTRUFMON_TEST_DSN", "postgresql://notrufmon:notrufmon@127.0.0.1:5432/notrufmon_test")


def _t(result, minutes_ago, reason=None):
    from notrufmon.server.results import AVAILABLE, NOT_COUNTED
    return {"time": NOW - dt.timedelta(minutes=minutes_ago), "result": result, "reason": reason,
            "available": result in AVAILABLE, "counted": result not in NOT_COUNTED}


def _seq(*results, step=15):
    """newest first"""
    return [_t(r, 2 + i * step) for i, r in enumerate(results)]


# ----------------------------------------------------------------------------- rules
def test_single_failure_does_not_alarm():
    assert not al.line_down(_seq("not_delivered", "ok", "not_delivered"), NOW, 2, 0)[0]


def test_two_failures_alarm():
    a, since, detail = al.line_down(_seq("no_audio", "not_delivered", "ok"), NOW, 2, 0)
    assert a and since == NOW - dt.timedelta(minutes=17) and "2 Tests" in detail and "Ohne Ton" in detail


def test_probe_error_neither_breaks_nor_counts():
    assert al.line_down(_seq("not_delivered", "probe_error", "not_delivered", "ok"), NOW, 2, 0)[0]
    assert not al.line_down(_seq("not_delivered", "probe_error", "ok"), NOW, 2, 0)[0]


def test_min_duration():
    seq = _seq("not_delivered", "not_delivered", step=3)                # run started 5 min ago
    assert not al.line_down(seq, NOW, 2, 10)[0] and al.line_down(seq, NOW, 2, 0)[0]


def test_measure_fault():
    a, since, detail = al.measure_fault(_seq("probe_error", "probe_error", "probe_error", "ok"), 2)
    assert a and "3 Tests" in detail
    assert not al.measure_fault(_seq("probe_error", "ok"), 2)[0]


def test_network_outage_needs_several_sites():
    lines = [al.Obs("line:1", "Esch – POST", True, NOW - dt.timedelta(minutes=30), "", "esch", "POST"),
             al.Obs("line:2", "Esch – Orange", True, NOW, "", "esch", "Orange"),
             al.Obs("line:3", "Wiltz – POST", True, NOW - dt.timedelta(minutes=20), "", "wiltz", "POST"),
             al.Obs("line:4", "Wiltz – Orange", False, None, "", "wiltz", "Orange")]
    out = al.network_outages(lines, 2)
    assert set(out) == {("112", "POST")} and out[("112", "POST")].since == NOW - dt.timedelta(minutes=30)
    assert "2 Standorten: Esch, Wiltz" in out[("112", "POST")].detail and out[("112", "POST")].key == "network:POST"
    assert al.network_outages(lines, 3) == {}


def test_availability_and_stale_and_offline():
    assert al.availability_low(100, 98, 99) == (True, 98.0)
    assert not al.availability_low(100, 99, 99)[0]
    assert not al.availability_low(10, 0, 99)[0]                       # too few tests
    assert not al.availability_low(100, 0, 0)[0]                       # 0 = off
    assert al.stale(NOW - dt.timedelta(minutes=50), NOW, 45)[0] and not al.stale(None, NOW, 45)[0]
    assert al.probe_offline(NOW - dt.timedelta(minutes=16), NOW, 15)[0]
    assert not al.probe_offline(None, NOW, 15)[0]                       # never installed


def test_maintenance_scope():
    w = {"start_at": NOW - dt.timedelta(hours=1), "end_at": NOW + dt.timedelta(hours=1)}
    site_w, net_w, all_w = [dict(w, site_id="esch", network=None)], [dict(w, site_id=None, network="POST")], \
        [dict(w, site_id=None, network=None)]
    assert al.maintenance_for(site_w, "esch", "POST", NOW)               # line at the site
    assert al.maintenance_for(site_w, "esch", None, NOW)                 # probe of the site
    assert not al.maintenance_for(site_w, None, "POST", NOW)             # network outage: all sites
    assert al.maintenance_for(net_w, "esch", "POST", NOW) and al.maintenance_for(net_w, None, "POST", NOW)
    assert not al.maintenance_for(net_w, "esch", None, NOW)              # probe tests all networks
    assert not al.maintenance_for(net_w, "esch", "Orange", NOW)
    assert al.maintenance_for(all_w, None, None, NOW)
    assert not al.maintenance_for(all_w, None, None, NOW + dt.timedelta(hours=2))


def test_parse_settings():
    v = al.parse_settings({"alert_enabled": "1", "alert_to": "a@x.lu; b@y.lu", "alert_avail_pct": "99,5"})
    assert v["alert_to"] == "a@x.lu, b@y.lu" and v["alert_avail_pct"] == "99.5" and v["alert_fail_tests"] == "2"
    for bad in ({"alert_to": "kein-mail"}, {"alert_fail_tests": "0"}, {"alert_network_sites": "1"},
                {"alert_escalate_to": "x"}):
        with pytest.raises(ValueError):
            al.parse_settings(bad)


# ----------------------------------------------------------------------------- engine with database
@pytest.fixture()
def eng():
    psycopg = pytest.importorskip("psycopg")
    try:
        conn = psycopg.connect(DSN, autocommit=True, connect_timeout=3)
    except Exception as e:
        pytest.skip(f"no test database: {e}")
    for t in ("lines", "sites", "tests", "calls_in", "probe_health", "settings", "alert_state", "alert_log",
              "maintenance"):
        conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    conn.close()
    from notrufmon.server.config import Config
    from notrufmon.server.db import Database
    from notrufmon.server.store import Store
    cfg = Config({"database": {"dsn": DSN}, "web": {"public_url": "https://notruf.test"},
                  "alerting": {"smtp": {"host": "mail.test", "from": "notruf@test"}}})
    db = Database(DSN)
    db.ensure_schema()
    store = Store(db)
    store.set_setting("alert_to", "leitstelle@test")
    sent = []
    a = al.Alerter(cfg, db, store, send=lambda smtp, to, subj, body: sent.append((to, subj, body)))
    lines = {}
    for sid, name in (("esch", "Esch"), ("wiltz", "Wiltz"), ("ettelbruck", "Ettelbruck")):
        store.create_site(sid, {"name": name})
        for net in ("POST", "Orange"):
            lines[(sid, net)] = store.add_line(sid, {"label": f"{net} Mobil", "kind": "mobile", "network": net,
                                                     "cli": "+352621000001", "target": "112", "sip_domain": "gw", "username": "u"})
    env = {"a": a, "db": db, "store": store, "sent": sent, "lines": lines}
    for sid in ("esch", "wiltz", "ettelbruck"):
        _health(env, sid)
        for net in ("POST", "Orange"):
            for m in (47, 32, 17):
                _test(env, sid, net, "ok", m)
    assert a.step() == 0 and sent == []
    yield env
    db.close()


def _test(env, sid, net, result, minutes_ago):
    from notrufmon.server.results import AVAILABLE, NOT_COUNTED
    env["db"].execute(
        "INSERT INTO tests (id, time, site_id, line_id, line_label, network, result, reason, available, counted) "
        "VALUES (%s, now() - make_interval(mins => %s), %s, %s, %s, %s, %s, %s, %s, %s)",
        (str(uuid.uuid4()), minutes_ago, sid, env["lines"][(sid, net)], f"{net} Mobil", net, result,
         "503 Service Unavailable" if result == "not_delivered" else None, result in AVAILABLE,
         result not in NOT_COUNTED))


def _health(env, sid, minutes_ago=0):
    env["db"].execute("INSERT INTO probe_health (time, site_id) VALUES (now() - make_interval(mins => %s), %s)",
                      (minutes_ago, sid))


def _keys(env):
    return {r["key"] for r in al.active_alerts(env["db"])}


def test_line_alarm_once_then_recovery(eng):
    a, sent = eng["a"], eng["sent"]
    _test(eng, "esch", "POST", "not_delivered", 2)
    assert a.step() == 0                                          # one failure: nothing
    _test(eng, "esch", "POST", "not_delivered", 1)
    assert a.step() == 1 and len(sent) == 1
    to, subj, body = sent[0]
    assert to == ["leitstelle@test"] and "STÖRUNG: Esch – POST Mobil" in subj and "503" in body
    assert "https://notruf.test/grafana/" in body
    assert a.step() == 0 and len(sent) == 1                       # no repeated mail
    _test(eng, "esch", "POST", "ok", 0)
    assert a.step() == 1 and "BEHOBEN" in sent[1][1] and "dauerte" in sent[1][1] + sent[1][2]


def test_network_outage_bundles_sites(eng):
    a, sent = eng["a"], eng["sent"]
    eng["store"].set_setting("alert_cross_tests", "0")       # the older, slower rule alone
    for sid in ("esch", "wiltz", "ettelbruck"):
        _test(eng, sid, "Orange", "not_delivered", 2)
        _test(eng, sid, "Orange", "not_delivered", 1)
    a.step()
    assert len(sent) == 1                                         # ONE mail
    subj, body = sent[0][1], sent[0][2]
    assert "Netz Orange" in subj and "3 Standorten" in subj and "Derzeit offen:" in body
    assert _keys(eng) == {"network:Orange"}                       # lines not reported separately
    for sid in ("esch", "wiltz", "ettelbruck"):
        _test(eng, sid, "Orange", "ok", 0)
    a.step()
    assert len(sent) == 2 and "BEHOBEN: Netz Orange" in sent[1][1] and _keys(eng) == set()


def test_network_outage_after_a_single_line(eng):
    a, sent = eng["a"], eng["sent"]
    eng["store"].set_setting("alert_cross_tests", "0")       # the older, slower rule alone
    _test(eng, "esch", "POST", "not_delivered", 3)
    _test(eng, "esch", "POST", "not_delivered", 2)
    a.step()                                                      # first only Esch: a line alarm
    _test(eng, "wiltz", "POST", "not_delivered", 2)
    _test(eng, "wiltz", "POST", "not_delivered", 1)
    a.step()                                                      # then a second site: network outage
    assert len(sent) == 2 and all(s[1].startswith("[Notruf 112] STÖRUNG: ") for s in sent)
    assert "Esch – POST" in sent[0][1] and "Netz POST" in sent[1][1]
    assert _keys(eng) == {"line:%d" % eng["lines"][("esch", "POST")], "network:POST"}


def test_maintenance_suppresses_and_fires_after_end(eng):
    a, sent, db = eng["a"], eng["sent"], eng["db"]
    now = dt.datetime.now(UTC)
    al.add_window(db, now - dt.timedelta(hours=1), now + dt.timedelta(hours=1), "esch", None, "Strom")
    _test(eng, "esch", "POST", "not_delivered", 2)
    _test(eng, "esch", "POST", "not_delivered", 1)
    assert a.step() == 0 and sent == []
    al.end_window(db, db.query("SELECT id FROM maintenance")[0]["id"])
    assert a.step() == 1 and len(sent) == 1 and "Esch – POST" in sent[0][1]


def test_network_window_does_not_cover_probe(eng):
    a, sent, db = eng["a"], eng["sent"], eng["db"]
    now = dt.datetime.now(UTC)
    al.add_window(db, now - dt.timedelta(hours=1), now + dt.timedelta(hours=1), None, "POST", "")
    db.execute("DELETE FROM probe_health WHERE site_id = 'wiltz'")
    _health(eng, "wiltz", 20)
    a.step()
    assert len(sent) == 1 and "TECHNIK: Wiltz – Probe" in sent[0][1]


def test_measurement_fault_is_technical(eng):
    a, sent = eng["a"], eng["sent"]
    _test(eng, "ettelbruck", "POST", "probe_error", 2)
    _test(eng, "ettelbruck", "POST", "probe_error", 1)
    a.step()
    assert len(sent) == 1 and sent[0][1].startswith("[Notruf 112] TECHNIK: Ettelbruck – POST Mobil")
    assert not any(k.startswith("line:") for k in _keys(eng))     # not a 112 outage


def test_system_down_replaces_probe_messages(eng):
    a, sent, db = eng["a"], eng["sent"], eng["db"]
    db.execute("UPDATE tests SET time = time - interval '2 hours'")
    db.execute("UPDATE probe_health SET time = time - interval '2 hours'")
    a.step()
    assert len(sent) == 1 and "Prüfsystem" in sent[0][1]
    assert _keys(eng) == {"system"}


def test_probe_online_without_results(eng):
    a, sent, db = eng["a"], eng["sent"], eng["db"]
    db.execute("UPDATE tests SET time = time - interval '2 hours' WHERE site_id = 'wiltz'")
    a.step()
    assert len(sent) == 1 and "Wiltz – Probe" in sent[0][1] and "keine Testergebnisse" in sent[0][2]


def test_availability_alarm(eng):
    a, sent, store = eng["a"], eng["sent"], eng["store"]
    store.set_setting("alert_fail_tests", "5")                    # so that only the availability rule fires
    for i in range(30):
        _test(eng, "esch", "POST", "ok" if i % 10 else "no_audio", 60 + i)
    a.step()
    assert len(sent) == 1 and "Netz POST" in sent[0][1] and "Verfügbarkeit" in sent[0][2]


def test_mail_failure_is_retried_and_reminder(eng):
    a, sent, store = eng["a"], eng["sent"], eng["store"]
    fails = {"n": 1}

    def flaky(smtp, to, subject, body):
        if fails["n"]:
            fails["n"] -= 1
            raise OSError("smtp down")
        sent.append((to, subject, body))
    a.send = flaky
    _test(eng, "esch", "POST", "not_delivered", 2)
    _test(eng, "esch", "POST", "not_delivered", 1)
    a.step()
    assert sent == []
    a.step()
    assert len(sent) == 1
    store.set_setting("alert_escalate_to", "chef@test")
    store.set_setting("alert_escalate_min", "1")
    eng["db"].execute("UPDATE alert_state SET since = since - interval '5 minutes'")
    a.step()
    assert len(sent) == 2 and sent[1][0] == ["chef@test"] and "ERINNERUNG" in sent[1][1]
    a.step()
    assert len(sent) == 2                                         # once only


def test_disabled_line_ends_alarm(eng):
    a, sent, store = eng["a"], eng["sent"], eng["store"]
    _test(eng, "esch", "POST", "not_delivered", 2)
    _test(eng, "esch", "POST", "not_delivered", 1)
    a.step()
    store.update_line(eng["lines"][("esch", "POST")], {"enabled": "0"})
    a.step()
    assert "BEENDET" in sent[-1][1] and _keys(eng) == set()


def test_send_mail_over_smtp():
    """send_mail against a minimal SMTP server (plain, like an internal relay on port 25)."""
    import socket
    import threading

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    got = {}

    def serve():
        c, _ = srv.accept()
        f = c.makefile("rwb")

        def say(line):
            f.write(line.encode() + b"\r\n")
            f.flush()
        say("220 test ESMTP")
        while True:
            line = f.readline().decode().strip()
            cmd = line.split(" ")[0].upper()
            if cmd in ("EHLO", "HELO"):
                say("250 test")
            elif cmd in ("MAIL", "RCPT"):
                got.setdefault(cmd, []).append(line)
                say("250 ok")
            elif cmd == "DATA":
                say("354 go")
                data = []
                while (ln := f.readline()) not in (b".\r\n", b""):
                    data.append(ln)
                got["data"] = b"".join(data)
                say("250 queued")
            elif cmd == "QUIT":
                say("221 bye")
                break
        c.close()
    th = threading.Thread(target=serve, daemon=True)
    th.start()
    smtp = {"host": "127.0.0.1", "port": srv.getsockname()[1], "ssl": False, "starttls": False,
            "from": "Notruf-Monitor <notruf@test.lu>"}
    al.send_mail(smtp, ["leitstelle@test.lu", "noc@test.lu"], "[Notruf 112] STÖRUNG: Netz POST", "Netz POST gestört\n")
    th.join(5)
    srv.close()
    msg = email.message_from_bytes(got["data"], policy=email.policy.default)
    assert msg["Subject"] == "[Notruf 112] STÖRUNG: Netz POST" and "Netz POST gestört" in msg.get_content()
    assert len(got["RCPT"]) == 2 and "notruf@test.lu" in got["MAIL"][0]
    with pytest.raises(RuntimeError, match="Mailserver nicht eingerichtet"):
        al.send_mail({"host": None}, ["x@test"], "s", "b")


def test_availability_effect_and_min_tests():
    eff = al.availability_effect({"POST": 2, "Orange": 1}, 24, 900)
    assert [(e["network"], e["tests"]) for e in eff] == [("Orange", 96), ("POST", 192)]
    assert round(eff[1]["one_fail"], 2) == 0.52
    v = al.parse_settings({"alert_avail_min_tests": "200"})
    assert v["alert_avail_min_tests"] == "200"
    with pytest.raises(ValueError):
        al.parse_settings({"alert_avail_min_tests": "0"})
    assert not al.availability_low(150, 100, 99, 200)[0] and al.availability_low(250, 100, 99, 200)[0]


def test_failed_termination_registration_replaces_line_alarms(eng):
    import json
    import time
    a, sent, store = eng["a"], eng["sent"], eng["store"]
    store.set_setting("term_registration", json.dumps({"configured": True, "ok": False, "code": 403,
                                                       "reason": "Forbidden", "aor": "sip:+35220999999@sip.test",
                                                       "since": time.time() - 600}))
    for sid in ("esch", "wiltz", "ettelbruck"):                   # the tests became measurement faults
        for net in ("POST", "Orange"):
            _test(eng, sid, net, "probe_error", 2)
            _test(eng, sid, net, "probe_error", 1)
    eng["db"].execute("UPDATE tests SET reason = 'Terminierung nicht registriert (403 Forbidden); eigentlich: "
                      "Nicht zugestellt' WHERE result = 'probe_error'")
    a.step()
    assert len(sent) == 1 and "TECHNIK: Prüfsystem – Terminierung" in sent[0][1] and "403" in sent[0][2]
    assert _keys(eng) == {"termreg"}                               # no measure:* / line:* flood
    store.set_setting("term_registration", json.dumps({"configured": True, "ok": True, "since": time.time()}))
    a.step()
    assert "BEHOBEN: Prüfsystem – Terminierung" in sent[1][1]


def test_measure_fault_skips_registration_losses():
    reg = "Terminierung nicht registriert (403 Forbidden); eigentlich: Nicht zugestellt"
    tests = _seq("probe_error", "probe_error", "ok")
    for t in tests[:2]:
        t["reason"] = reg
    assert not al.measure_fault(tests, 2)[0]
    tests[1]["reason"] = "GSM-Port 1 nicht bereit"
    assert not al.measure_fault(tests, 2)[0]                       # only one real probe fault



# ----------------------------------------------------------------------------- 112 not reachable (several probes)
def _u(site, net, result, minutes_ago):
    t = _t(result, minutes_ago)
    t.update(site_name=site, network=net)
    return t


def test_unreachable_rule():
    two_sites = [_u("Wiltz", "POST", "not_delivered", 2), _u("Esch", "POST", "not_delivered", 7)]
    a, since, detail = al.unreachable(two_sites, 2)
    assert a and "2 Standorten" in detail and "Esch (POST)" in detail and "Wiltz (POST)" in detail
    assert not al.unreachable(two_sites, 2, min_networks=2)[0]          # one network only
    one_site = [_u("Esch", "POST", "not_delivered", 2), _u("Esch", "POST", "not_delivered", 17)]
    assert not al.unreachable(one_site, 2)[0]                           # that is "Leitung gestört"
    ok_between = [_u("Wiltz", "POST", "not_delivered", 2), _u("Ettelbruck", "Orange", "ok", 4),
                  _u("Esch", "POST", "not_delivered", 7)]
    assert not al.unreachable(ok_between, 2)[0]                         # 112 was reachable meanwhile
    probe_fault = [_u("Wiltz", "POST", "not_delivered", 2), _u("Ettelbruck", "POST", "probe_error", 4),
                   _u("Esch", "POST", "not_delivered", 7)]
    assert al.unreachable(probe_fault, 2)[0]                            # a probe fault neither breaks nor counts
    assert not al.unreachable(two_sites, 0)[0]                          # 0 = off
    with pytest.raises(ValueError):
        al.parse_settings({"alert_cross_tests": "1"})


def test_two_probes_same_network_alarm_at_once(eng):
    a, sent = eng["a"], eng["sent"]
    _test(eng, "esch", "POST", "not_delivered", 6)                     # probe 1 fails once
    assert a.step() == 0 and sent == []
    _test(eng, "wiltz", "POST", "not_delivered", 1)                    # then probe 2: alarm right away
    a.step()
    assert len(sent) == 1 and sent[0][1].startswith("[Notruf 112] STÖRUNG: Netz POST: 112 nicht erreichbar")
    assert _keys(eng) == {"net112:POST"}                               # no line messages on top
    _test(eng, "ettelbruck", "POST", "ok", 0)                          # any site OK again: recovered
    a.step()
    assert "BEHOBEN: Netz POST" in sent[1][1] and _keys(eng) == set()


def test_two_probes_different_networks_is_the_112(eng):
    a, sent = eng["a"], eng["sent"]
    _test(eng, "esch", "POST", "not_delivered", 6)
    _test(eng, "wiltz", "Orange", "not_delivered", 1)
    a.step()
    assert len(sent) == 1 and "STÖRUNG: Notruf 112: 112 nicht erreichbar" in sent[0][1]
    assert "Esch (POST)" in sent[0][2] and "Wiltz (Orange)" in sent[0][2]
    assert _keys(eng) == {"all112"}


def test_single_probe_twice_stays_a_line_alarm(eng):
    a, sent = eng["a"], eng["sent"]
    _test(eng, "esch", "POST", "not_delivered", 6)
    _test(eng, "esch", "POST", "not_delivered", 1)
    a.step()
    assert _keys(eng) == {"line:%d" % eng["lines"][("esch", "POST")]}



# ----------------------------------------------------------------------------- several emergency numbers
def test_keys_and_titles_per_number():
    assert al.svc_key("network", "112", "POST") == "network:POST"            # unchanged for 112
    assert al.svc_key("network", "113", "POST") == "network:113:POST"
    assert al.svc_key("all", "112") == "all112" and al.svc_key("net", "113", "POST") == "net113:POST"
    assert al.svc_title("113") == "Polizei 113" and al.svc_title("113", "POST") == "Netz POST · 113"
    assert al.svc_title("112", "POST") == "Netz POST" and al.svc_title("test") == "Testziel"


def _line113(eng, sid, net):
    eng["lines"][(sid, net + "-113")] = eng["store"].add_line(sid, {
        "label": f"{net} 113", "kind": "mobile", "network": net, "cli": "+352621000001", "target": "113",
        "sip_domain": "gw", "username": "u"})


def _test113(eng, sid, net, result, minutes_ago):
    import uuid as _uuid
    eng["db"].execute(
        "INSERT INTO tests (id, time, site_id, line_id, line_label, network, result, available, counted, service) "
        "VALUES (%s, now() - make_interval(mins => %s), %s, %s, %s, %s, %s, %s, true, '113')",
        (str(_uuid.uuid4()), minutes_ago, sid, eng["lines"][(sid, net + "-113")], f"{net} 113", net, result,
         result == "ok"))


def test_113_counted_separately_from_112(eng):
    a, sent = eng["a"], eng["sent"]
    for sid in ("esch", "wiltz"):
        _line113(eng, sid, "POST")
        _test113(eng, sid, "POST", "ok", 20)
    a.step()
    _test(eng, "esch", "POST", "ok", 5)                                # 112 fine in between
    _test113(eng, "esch", "POST", "not_delivered", 6)                  # 113 fails at two sites
    _test113(eng, "wiltz", "POST", "not_delivered", 1)
    a.step()
    assert len(sent) == 1 and sent[0][1].startswith("[Notruf 112] STÖRUNG: Netz POST · 113: 113 nicht erreichbar")
    assert _keys(eng) == {"net113:POST"}                                 # the 112 is not affected
    _test(eng, "wiltz", "POST", "not_delivered", 0)                    # one 112 failure: no 112 alarm
    a.step()
    assert len(sent) == 1


def test_lab_number_is_a_test_target(eng):
    a, sent, store = eng["a"], eng["sent"], eng["store"]
    for sid in ("esch", "wiltz"):
        store.update_line(eng["lines"][(sid, "POST")], {"target": "20629992"})
    import uuid as _uuid
    for sid, m in (("esch", 6), ("wiltz", 1)):
        eng["db"].execute(
            "INSERT INTO tests (id, time, site_id, line_id, line_label, network, result, available, counted, service) "
            "VALUES (%s, now() - make_interval(mins => %s), %s, %s, 'POST Mobil', 'POST', 'not_delivered', false, "
            "true, 'test')", (str(_uuid.uuid4()), m, sid, eng["lines"][(sid, "POST")]))
    a.step()
    assert len(sent) == 1 and "Netz POST · Test: Testziel nicht erreichbar" in sent[0][1]

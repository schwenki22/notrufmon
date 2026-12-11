"""Whole system on localhost against a real PostgreSQL: site + line created in the web UI,
the probe announces, calls, reports; the termination answers; the result lands in the DB
and in the web UI. Skipped without a test database (NOTRUFMON_TEST_DSN)."""
import asyncio
import http.cookiejar
import json
import os
import re
import socket
import threading
import time
import urllib.parse
import urllib.request

import pytest
import yaml

psycopg = pytest.importorskip("psycopg")
uvicorn = pytest.importorskip("uvicorn")

DSN = os.environ.get("NOTRUFMON_TEST_DSN", "postgresql://notrufmon:notrufmon@127.0.0.1:5432/notrufmon_test")
TABLES = ["lines", "sites", "tests", "calls_in", "probe_health", "settings", "alert_state", "alert_log", "maintenance",
          "users", "audit_log"]
ADMIN = ("admin-test", "Admin-Passwort-1")
# all web UI requests of these tests run as a logged-in admin (cookie jar)
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    try:
        conn = psycopg.connect(DSN, autocommit=True, connect_timeout=3)
    except Exception as e:
        pytest.skip(f"no test database: {e}")
    for t in TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    conn.close()
    cfgp = tmp_path_factory.mktemp("srv") / "config.yaml"
    cfgp.write_text(yaml.safe_dump({
        "database": {"dsn": DSN},
        "termination": {"listen_port": 0, "peer": "127.0.0.1", "rtp_port_min": 34000, "rtp_port_max": 34099,
                        "answer_delay_s": 0.05},
        "schedule": {"interval_s": 600, "call_s": 3, "gap_s": 0, "window_s": 15, "grace_s": 5},
        "wireguard": {"endpoint": "notruf.test:51820"},
    }))
    os.environ["NOTRUFMON_CONFIG"] = str(cfgp)
    os.environ.pop("NOTRUFMON_DSN", None)
    from notrufmon.server import app as appmod
    appmod._state.clear()
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(appmod.app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    while "terminator" not in appmod._state:
        time.sleep(0.05)
    appmod.users().create(ADMIN[0], ADMIN[1], "admin")
    _post(base, "/admin/login", {"username": ADMIN[0], "password": ADMIN[1]})
    yield base, appmod
    srv.should_exit = True
    th.join(5)


def _post(base, path, data):
    req = urllib.request.Request(base + path, data=urllib.parse.urlencode(data).encode(), method="POST",
                                 headers={"Origin": base, "Content-Type": "application/x-www-form-urlencoded"})
    with OPENER.open(req, timeout=10) as r:
        return r.read().decode()


def _get(base, path):
    with OPENER.open(base + path, timeout=10) as r:
        return r.read().decode()


def _result(appmod, n, timeout=15):
    for _ in range(int(timeout * 10)):
        rows = appmod.store().recent_tests(None, 50)
        if len(rows) >= n:
            return rows
        time.sleep(0.1)
    raise AssertionError(f"only {len(rows)} results")


def test_full_cycle(server, tmp_path):
    base, appmod = server
    term_port = appmod._state["terminator"].port
    page = _post(base, "/admin/sites/new", {"id": "ettelbruck", "name": "Ettelbruck", "region": "Nord"})
    token = re.search(r"<pre>([0-9a-f]{48})</pre>", page).group(1)
    line = {"label": "VoIP Test", "kind": "voip", "network": "VoIP A", "cli": "+352 20 62 63 75",
            "target": "112", "sip_domain": "127.0.0.1", "sip_port": term_port, "username": "+35220626375",
            "password": "", "enabled": "1"}
    _post(base, "/admin/sites/ettelbruck/lines/new", line)
    _post(base, "/admin/sites/ettelbruck/lines/new", {**line, "label": "Falsche Nummer", "cli": "+35299999999"})

    from notrufmon.probe.agent import Probe
    from notrufmon.ua import Account, UserAgent

    async def probe_run():
        p = Probe({"server_url": base, "token": token, "state_dir": str(tmp_path)})
        p.cfg = await p.http("GET", "/api/v1/probe/config")
        out = []
        for ln in p.cfg["lines"]:
            ua = UserAgent(Account.from_dict({**ln["account"], "rtp_port_min": 34200, "rtp_port_max": 34260,
                                              "keepalive_s": 0}), name="probe")
            await ua.start()
            out.append(await p.run_test(ln, ua, 3))
            await ua.close(unregister=False)
            await asyncio.sleep(0.5)
        await p.http("POST", "/api/v1/probe/health", {"version": "test", "uptime_s": 1, "lines": []})
        return p.cfg, out

    cfg, reports = asyncio.run(probe_run())
    assert cfg["site_id"] == "ettelbruck" and len(cfg["lines"]) == 2 and cfg["lines"][0]["cli"] == "+35220626375"
    assert reports[0]["success"] and reports[0]["rx"]["audio_ok"]
    rows = _result(appmod, 2)
    by_label = {r["line_label"]: r for r in rows}
    assert by_label["VoIP Test"]["result"] == "ok", by_label["VoIP Test"]
    assert by_label["VoIP Test"]["audio_up"] and by_label["VoIP Test"]["audio_down"]
    assert by_label["Falsche Nummer"]["result"] == "wrong_cli", by_label["Falsche Nummer"]

    index = _get(base, "/admin/")
    assert "Ettelbruck" in index and "online" in index and "100.0 %" in index
    site = _get(base, "/admin/sites/ettelbruck")
    assert "Rufnummer falsch" in site and "OK" in site
    assert "VoIP Test" in _get(base, "/admin/tests")


def test_probe_auth_and_foreign_line(server):
    base, appmod = server
    req = urllib.request.Request(base + "/api/v1/probe/config", headers={"Authorization": "Bearer nope"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 403
    page = _post(base, "/admin/sites/new", {"id": "wiltz", "name": "Wiltz"})
    token = re.search(r"<pre>([0-9a-f]{48})</pre>", page).group(1)
    other_line = appmod.store().lines("ettelbruck")[0]["id"]
    req = urllib.request.Request(base + "/api/v1/probe/announce", method="POST",
                                 data=json.dumps({"line_id": other_line}).encode(),
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 404                     # a probe cannot announce another site's line


def test_admin_requires_same_origin(server):
    base, _ = server
    req = urllib.request.Request(base + "/admin/sites/new", data=b"id=x&name=x", method="POST")
    with pytest.raises(urllib.error.HTTPError) as e:
        OPENER.open(req)
    assert e.value.code == 403


def test_gateway_config_and_gsm_result(server):
    base, appmod = server
    s = appmod.store()
    _post(base, "/admin/sites/ettelbruck", {"name": "Ettelbruck", "region": "Nord", "enabled": "1",
                                            "gw_host": "192.168.5.150", "gw_api_port": "5038",
                                            "gw_api_user": "api", "gw_api_password": "geheim"})
    _post(base, "/admin/sites/ettelbruck/lines/new", {
        "label": "POST Mobil", "kind": "mobile", "network": "POST", "cli": "+352 621 000 000", "target": "112",
        "sip_domain": "192.168.5.150", "username": "post", "gsm_port": "1", "enabled": "1"})
    _post(base, "/admin/sites/ettelbruck", {"name": "Ettelbruck", "gw_api_password": ""})   # keeps the password
    cfg = s.probe_config(s.site("ettelbruck"), {"interval_s": 900, "call_s": 15, "gap_s": 30})
    assert cfg["gateway"] == {"host": "192.168.5.150", "port": 5038, "user": "api", "password": "geheim"}
    mob = [ln for ln in cfg["lines"] if ln["label"] == "POST Mobil"][0]
    voip = [ln for ln in cfg["lines"] if ln["label"] == "VoIP Test"][0]
    assert mob["gsm_port"] == 1 and voip["gsm_port"] is None

    import uuid
    from notrufmon.server.results import classify
    tid = str(uuid.uuid4())
    probe = {"success": False, "error": "GSM-Port 1 nicht bereit: Down",
             "gsm": {"port": 1, "up": False, "network": "POST", "signal_dbm": -81}}
    s.save_test({"id": tid, "line_id": mob["id"], "expected_cli": mob["cli"], "announced_at": time.time(),
                 "probe": probe, "call_in": None, "result": classify(mob["cli"], probe, None, True)},
                "ettelbruck", {"label": "POST Mobil", "kind": "mobile", "network": "POST"})
    row = [r for r in s.recent_tests("ettelbruck", 50) if str(r["id"]) == tid][0]
    assert row["result"] == "probe_error" and row["gsm_network"] == "POST" and row["gsm_signal_dbm"] == -81

    s.save_health("ettelbruck", "127.0.0.1", {"version": "t", "lines": [
        {"id": mob["id"], "ok": None, "gsm": {"port": 1, "up": True, "registered": True, "network": "POST",
                                               "signal_dbm": -71, "csq": 21}}]})
    page = _get(base, "/admin/sites/ettelbruck")
    assert "-71 dBm" in page and "192.168.5.150" in page and "geheim" not in page
    _post(base, f"/admin/lines/{mob['id']}", {**{k: v for k, v in mob.items() if isinstance(v, str)},
                                               "sip_domain": "192.168.5.150", "username": "post",
                                               "kind": "mobile", "gsm_port": "", "enabled": "1"})
    assert s.line(mob["id"])["gsm_port"] is None                    # clearing the port works


def test_alerting_web_ui(server):
    import datetime as dt
    from zoneinfo import ZoneInfo
    from notrufmon.server import alerter as al
    base, appmod = server
    s = appmod.store()
    _post(base, "/admin/alerting", {"alert_enabled": "1", "alert_to": "leitstelle@test; noc@test",
                                    "alert_fail_tests": "3", "alert_avail_pct": "98,5"})
    v = al.load_settings(s)
    assert v["alert_to"] == "leitstelle@test, noc@test" and v["alert_fail_tests"] == "3" and v["alert_avail_pct"] == "98.5"
    page = _post(base, "/admin/alerting", {"alert_to": "kein-mail"})
    assert "ungültige E-Mail-Adresse" in page
    _post(base, "/admin/alerting/smtp", {"smtp_host": "smtp.leitstelle.lu", "smtp_security": "ssl",
                                         "smtp_from": "notruf@leitstelle.lu", "smtp_username": "noc",
                                         "smtp_password": "Mail-Geheim-1"})
    smtp = al.smtp_settings(appmod.cfg(), s)
    assert smtp["host"] == "smtp.leitstelle.lu" and smtp["port"] == 465 and smtp["password"] == "Mail-Geheim-1"
    lux = dt.datetime.now(ZoneInfo("Europe/Luxembourg"))
    _post(base, "/admin/maintenance/new", {"start": (lux - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
                                          "end": (lux + dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
                                          "site_id": "ettelbruck", "network": "POST", "note": "Kernnetz"})
    page = _get(base, "/admin/alerting")
    assert "Kernnetz" in page and "läuft" in page and "smtp.leitstelle.lu" in page and "Mail-Geheim-1" not in page
    wid = appmod.db().query("SELECT id FROM maintenance")[0]["id"]
    _post(base, f"/admin/maintenance/{wid}/end", {})
    assert "vorbei" in _get(base, "/admin/alerting")
    _post(base, f"/admin/maintenance/{wid}/delete", {})
    assert not appmod.db().query("SELECT id FROM maintenance")
    appmod.db().execute("INSERT INTO alert_state (key, title, active, since, detail) "
                        "VALUES ('line:999', 'Ettelbruck – POST Mobil', true, now(), '2 Tests in Folge nicht OK')")
    index = _get(base, "/admin/")
    assert "Offene Störungen (1)" in index and "Ettelbruck – POST Mobil" in index
    page = _get(base, "/admin/alerting")
    assert "macht ein Fehlschlag aus" in page and "Verfügbarkeit: mindestens Tests" in page


def test_report_pages(server):
    base, appmod = server
    page = _get(base, "/admin/reports?preset=this_month")
    assert "Verfügbarkeitsbericht" in page and "Je Notrufnummer und Netz" in page and "VoIP A" in page
    assert "Ausfälle" in page and "Notrufnummer" in page
    page = _get(base, "/admin/reports?preset=this_month&service=113")
    assert "Polizei 113" in page and "Keine Testanrufe im Zeitraum" in page      # the VoIP line dials 112
    with pytest.raises(urllib.error.HTTPError) as e:
        _get(base, "/admin/reports?service=999")
    assert e.value.code == 400
    assert "/admin/reports/pdf?" in page
    with OPENER.open(base + "/admin/reports/pdf?preset=this_month", timeout=30) as r:
        assert r.headers["Content-Type"] == "application/pdf" and r.read(4) == b"%PDF"
        assert "notruf112-verfuegbarkeit-" in r.headers["Content-Disposition"]
    with OPENER.open(base + "/admin/reports/csv?preset=7d&network=VoIP+A", timeout=30) as r:
        text = r.read().decode("utf-8-sig")
        assert text.startswith("Zeit;Standort;") and "VoIP Test" in text and "testanrufe" in \
            r.headers["Content-Disposition"]
    assert "Gesamtverfügbarkeit" in _get(base, "/admin/reports")                 # last month (empty) works too
    with pytest.raises(urllib.error.HTTPError) as e:
        _get(base, "/admin/reports?first=2026-12-05&last=2026-12-01")
    assert e.value.code == 400


def test_wireguard_enrolment_api(server):
    import base64
    import os
    base, appmod = server
    page = _post(base, "/admin/sites/new", {"id": "remich", "name": "Remich"})
    token = re.search(r"<pre>([0-9a-f]{48})</pre>", page).group(1)

    def enrol(key, tok=token):
        req = urllib.request.Request(base + "/api/v1/probe/wireguard", method="POST",
                                     data=json.dumps({"public_key": key}).encode(),
                                     headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    key = base64.b64encode(os.urandom(32)).decode()
    appmod.db().execute("DELETE FROM settings WHERE key = 'wg_server_public_key'")
    with pytest.raises(urllib.error.HTTPError) as e:
        enrol(key)
    assert e.value.code == 503                                      # hub not started yet
    appmod.store().set_setting("wg_server_public_key", "SERVERPUB=")
    with pytest.raises(urllib.error.HTTPError) as e:
        enrol("kaputt")
    assert e.value.code == 400
    info = enrol(key)
    assert info["address"].startswith("10.112.0.") and info["allowed_ips"] == "10.112.0.1/32"
    assert info["endpoint"] == "notruf.test:51820" and info["server_public_key"] == "SERVERPUB="
    addr = info["address"].split("/")[0]
    page = _get(base, "/admin/sites/remich")
    assert "Fernwartung (WireGuard)" in page and addr in page and "noch nie verbunden" in page
    _post(base, "/admin/sites/remich/wireguard/reset", {})
    assert appmod.store().site("remich")["wg_address"] is None


def test_termination_registration_in_web_ui(server):
    import socket as _socket
    from notrufmon.sipmsg import SipMessage
    base, appmod = server
    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(0.2)
    got, stop = [], threading.Event()

    def registrar():                                  # 401 first, then 200 with the digest
        while not stop.is_set():
            try:
                data, addr = sock.recvfrom(65535)
            except OSError:
                continue
            req = SipMessage.parse(data)
            if req.method != "REGISTER":
                continue
            got.append(req)
            code = 200 if req.get("authorization") else 401
            hdr = [f"SIP/2.0 {code} {'OK' if code == 200 else 'Unauthorized'}"] + \
                [f"Via: {v}" for v in req.get_all("via")] + [
                f"From: {req.get('from')}", f"To: {req.get('to')};tag=r1", f"Call-ID: {req.call_id}",
                f"CSeq: {req.get('cseq')}"]
            hdr.append('WWW-Authenticate: Digest realm="t", nonce="n1", algorithm=MD5' if code == 401 else
                       f"Contact: {req.get('contact')};expires=300")
            sock.sendto("\r\n".join(hdr + ["Content-Length: 0", "", ""]).encode(), addr)
    th = threading.Thread(target=registrar, daemon=True)
    th.start()
    try:
        page = _post(base, "/admin/termination", {"term_reg_enabled": "1", "term_reg_username": "x y"})
        assert "Rufnummer/Benutzer: nur" in page or "Domain sind nötig" in page
        _post(base, "/admin/termination", {"term_reg_enabled": "1", "term_reg_username": "+35220999999",
                                           "term_reg_domain": "127.0.0.1", "term_reg_port": sock.getsockname()[1],
                                           "term_reg_password": "Reg-Geheim-1", "term_reg_expires": "300"})
        term = appmod._state["terminator"]
        for _ in range(50):
            if term.reg_state["ok"]:
                break
            time.sleep(0.1)
        assert term.reg_state["ok"] is True and term.reg_state["aor"] == "sip:+35220999999@127.0.0.1"
        assert any('username="+35220999999"' in (r.get("authorization") or "") for r in got)
        page = _get(base, "/admin/termination")
        assert "registriert" in page and "Reg-Geheim-1" not in page and "gespeichert – leer lassen" in page
        assert "Terminierung:" in _get(base, "/admin/")
        state = json.loads(appmod.store().get_setting("term_registration"))
        assert state["configured"] and state["ok"]
        # saving again without password keeps it; switching off goes back to the trunk
        assert appmod.term_register_config()["password"] == "Reg-Geheim-1"
        _post(base, "/admin/termination", {"term_reg_enabled": "0"})
        assert not appmod._state["terminator"].reg_state["configured"]
        assert "SIP-Trunk" in _get(base, "/admin/termination")
        assert json.loads(appmod.store().get_setting("term_registration"))["configured"] is False
    finally:
        stop.set()
        th.join(2)
        sock.close()


def test_identity_format_reaches_probe(server):
    base, appmod = server
    s = appmod.store()
    lid = [ln for ln in s.lines("ettelbruck") if ln["label"] == "VoIP Test"][0]["id"]
    cfg = s.probe_config(s.site("ettelbruck"), {"interval_s": 900, "call_s": 15, "gap_s": 30})
    assert [ln for ln in cfg["lines"] if ln["id"] == lid][0]["identity_user"] == "+35220626375"   # default
    row = s.line(lid)
    _post(base, f"/admin/lines/{lid}", {"label": row["label"], "kind": row["kind"], "network": row["network"],
                                        "cli": row["cli"], "target": row["target"], "sip_domain": row["sip_domain"],
                                        "sip_port": row["sip_port"], "username": row["username"],
                                        "identity": "national", "enabled": "1"})
    cfg = s.probe_config(s.site("ettelbruck"), {"interval_s": 900, "call_s": 15, "gap_s": 30})
    assert [ln for ln in cfg["lines"] if ln["id"] == lid][0]["identity_user"] == "20626375"
    assert 'value="national" selected' in _get(base, f"/admin/lines/{lid}")


def test_schedule_page_and_poll_version(server):
    base, appmod = server
    s = appmod.store()
    page = _get(base, "/admin/schedule")
    assert "Prüfplan" in page and "Ablauf je Intervall" in page and "Derzeit aus" in page
    page = _post(base, "/admin/schedule", {"sched_interval_s": "20", "sched_call_s": "15", "sched_gap_s": "0"})
    assert "Prüfintervall: erlaubt 60" in page
    _post(base, "/admin/schedule", {"sched_interval_s": "1200", "sched_call_s": "20", "sched_gap_s": "10"})
    sched = s.schedule(appmod.cfg().schedule)
    assert sched["interval_s"] == 1200 and sched["call_s"] == 20
    site = s.site("ettelbruck")
    cfg = s.probe_config(site, sched)
    assert cfg["schedule"]["interval_s"] == 1200 and cfg["config_version"] == s.config_version(site, sched)
    assert "Derzeit aus" not in _get(base, "/admin/schedule")
    for k in ("sched_interval_s", "sched_call_s", "sched_gap_s"):          # leave the defaults for others
        appmod.db().execute("DELETE FROM settings WHERE key = %s", (k,))


def test_line_form_has_no_preset_emergency_number(server):
    """The dialled number is deliberately empty and required - a new line must never call 112 by default."""
    base, appmod = server
    appmod.store().create_site("ohne112", {"name": "Ohne 112"})
    page = _get(base, "/admin/sites/ohne112")
    assert 'id="target" name="target" value=""' in page and "echten Notruf" in page
    page = _post(base, "/admin/sites/ohne112/lines/new", {"label": "x", "kind": "voip", "cli": "+35220626375",
                                                         "sip_domain": "x", "username": "u", "enabled": "1"})
    assert "Gewählte Nummer fehlt" in page and appmod.store().lines("ohne112") == []

"""Termination that registers a number (instead of a fixed-IP trunk): registration against a fake
registrar, a redirected call over it, failed registration counted as a measurement fault and the
technical alarm that replaces the 112 alarms it would otherwise cause."""
import asyncio
import datetime as dt
import time

from notrufmon.server.registry import Registry
from notrufmon.server.terminator import Terminator
from notrufmon.sipmsg import SipMessage
from notrufmon.ua import Account, UserAgent


class FakeRegistrar(asyncio.DatagramProtocol):
    """Answers REGISTER with `code`; remembers what it got."""

    def __init__(self, code=200):
        self.code, self.registers = code, []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        req = SipMessage.parse(data)
        if req.method != "REGISTER":
            return
        self.registers.append(req)
        code = self.code
        if code == 200 and not req.get("authorization"):              # real platforms ask for digest auth
            code = 401
        reason = {200: "OK", 401: "Unauthorized", 403: "Forbidden"}.get(code, "Error")
        hdr = [f"SIP/2.0 {code} {reason}"] + [f"Via: {v}" for v in req.get_all("via")] + [
            f"From: {req.get('from')}", f"To: {req.get('to')};tag=reg1", f"Call-ID: {req.call_id}",
            f"CSeq: {req.get('cseq')}"]
        if code == 401:
            hdr.append('WWW-Authenticate: Digest realm="sip.test", nonce="abc123", algorithm=MD5, qop="auth"')
        if code == 200:
            hdr.append(f"Contact: {req.get('contact')};expires=300")
        self.transport.sendto(("\r\n".join(hdr + ["Content-Length: 0", "", ""])).encode(), addr)


LINE = {"id": 1, "cli": "+35220626375"}


async def _setup(code, allowed=None):
    loop = asyncio.get_running_loop()
    _, registrar = await loop.create_datagram_endpoint(lambda: FakeRegistrar(code), local_addr=("127.0.0.1", 0))
    reg_port = registrar.transport.get_extra_info("sockname")[1]
    results, states = [], []
    registry = Registry(on_result=results.append)
    term = Terminator(registry, listen_port=0, allowed_sources=allowed, answer_delay=0.05,
                      rtp_port_min=33800, rtp_port_max=33840, on_registration=states.append,
                      register={"username": "+35220999999", "password": "pw", "domain": "127.0.0.1",
                                "port": reg_port, "expires": 300})
    await term.start()
    for _ in range(50):
        if states:
            break
        await asyncio.sleep(0.05)
    return registrar, registry, term, results, states


def test_registers_and_accepts_redirected_call():
    async def run():
        registrar, registry, term, results, states = await _setup(200, allowed=["10.9.9.9"])
        assert states and states[-1]["ok"] is True and term.reg_state["aor"] == "sip:+35220999999@127.0.0.1"
        assert registrar.registers[0].get("contact") and not registrar.registers[0].get("authorization")
        auth = registrar.registers[1].get("authorization")              # second try: with the password
        assert 'username="+35220999999"' in auth and 'realm="sip.test"' in auth and "response=" in auth
        # the redirected call comes from the registrar's address - accepted although not in allowed_sources
        probe = UserAgent(Account(username="+35220626375", password="", domain="127.0.0.1", port=term.port,
                                  rtp_port_min=33700, rtp_port_max=33740, keepalive_s=0), name="probe")
        await probe.start()
        t = registry.announce(LINE)
        res = await probe.call("+35220999999", 2.5)
        for _ in range(50):
            if not any(x["call_running"] for x in registry.open.values()):
                break
            await asyncio.sleep(0.1)
        registry.probe_report(t["id"], res)
        await probe.close(unregister=False)
        await term.close()
        registrar.transport.close()
        return res, results, registrar
    res, results, registrar = asyncio.run(run())
    assert res["success"] and results[0]["result"]["result"] == "ok", results
    assert len(registrar.registers) >= 3                           # 401, 200, unregister (expires 0) on close
    assert registrar.registers[-1].get("expires") == "0" or "expires=0" in registrar.registers[-1].get("contact")


def test_failed_registration_state():
    async def run():
        registrar, registry, term, results, states = await _setup(403)
        await term.close()
        registrar.transport.close()
        return term, states
    term, states = asyncio.run(run())
    assert states[-1]["ok"] is False and states[-1]["code"] == 403
    assert term.registration_down_during(time.time() - 60, time.time())


def test_registration_down_during_window():
    term = Terminator(Registry(), listen_port=0, register={"username": "x", "domain": "127.0.0.1"})
    st = term.reg_state
    st.update(ok=True, since=1000.0)
    assert not term.registration_down_during(1100, 1200)            # ok the whole time
    assert term.registration_down_during(900, 1200)                 # came back during the window
    st.update(ok=False, since=1150.0)
    assert term.registration_down_during(1100, 1200)
    plain = Terminator(Registry(), listen_port=0)
    assert not plain.reg_state["configured"] and not plain.registration_down_during(0, 10 ** 10)


def test_test_during_failed_registration_is_a_measurement_fault():
    from notrufmon.server import app as appmod
    from notrufmon.server.results import classify
    term = Terminator(Registry(), listen_port=0, register={"username": "x", "domain": "127.0.0.1"})
    term.reg_state.update(ok=False, code=403, reason="Forbidden", since=time.time() - 600)
    appmod._state["terminator"] = term
    try:
        now = time.time()
        t = {"announced_at": now - 60, "finished_at": now,
             "result": classify("+35220626375", {"success": False, "sip_code": 480, "reason": "Unavailable"},
                                None, True)}
        assert t["result"]["result"] == "not_delivered"
        appmod._measurement_fault(t)
        assert t["result"]["result"] == "probe_error" and not t["result"]["counted"]
        assert "Terminierung nicht registriert (403 Forbidden)" in t["result"]["reason"]
        term.reg_state.update(ok=True, since=now - 3600)
        t2 = {"announced_at": now - 60, "finished_at": now, "result": dict(t["result"], result="not_delivered")}
        appmod._measurement_fault(t2)
        assert t2["result"]["result"] == "not_delivered"            # registration fine: a real outage
    finally:
        appmod._state.pop("terminator", None)


def test_alarm_rule_and_password_from_env(monkeypatch):
    from notrufmon.server import alerter as al
    from notrufmon.server.config import Config
    now = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)
    st = {"configured": True, "ok": False, "code": 403, "reason": "Forbidden", "aor": "sip:x@y",
          "since": (now - dt.timedelta(minutes=6)).timestamp()}
    a, since, detail = al.termination_down(st, now)
    assert a and "403 Forbidden" in detail and "sip:x@y" in detail
    assert not al.termination_down(dict(st, since=(now - dt.timedelta(minutes=2)).timestamp()), now)[0]
    assert not al.termination_down(dict(st, ok=True), now)[0]
    assert not al.termination_down(dict(st, configured=False), now)[0] and not al.termination_down(None, now)[0]
    monkeypatch.setenv("NOTRUFMON_TERM_SIP_PASSWORD", "aus-env")
    c = Config({"termination": {"register": {"username": "u", "domain": "d", "password": "aus-yaml"}}})
    assert c.termination["register"]["password"] == "aus-env"
    monkeypatch.delenv("NOTRUFMON_TERM_SIP_PASSWORD")
    assert Config({}).termination["register"] is None

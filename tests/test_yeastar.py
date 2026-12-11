"""Yeastar TG API client against a fake gateway, and the probe's behaviour per port state."""
import asyncio

import pytest

from notrufmon.probe.agent import Probe
from notrufmon.probe.yeastar import TGClient, TGError, csq_to_dbm, parse_span, parse_spans

SPAN_UP = """D-channel: 2
Status: Power on, Provisioned, Up, Active, Standard
Type: CPE
Manufacturer: Quectel
Model Name: EC25
Network Name: POST
Network Status: Registered (Home network)
Signal Quality (0,31): 24
SIM IMSI: 270011234567890
State: Ready"""

SPAN_SEARCHING = """D-channel: 3
Status: Power on, Provisioned, Up, Active, Standard
Network Name:
Network Status: Not registered
Signal Quality (0,31): 99"""

# real TG200 output (firmware 91.3.0.50), no SIM inserted; IMEI shortened
SPAN_TG200_NO_SIM = """D-channel: 2
Status: Power on, Undetected SIM Card, Active, Standard
Type: CPE
Manufacturer: Quectel
Model Name: EC21
Model IMEI: 8642870705xxxxx
Revision: EC21EUXGAR08A08M1G_A0.300.A0.300
Network Name:
Network Status: Not registered
Signal Quality (0,31): -1
BER value (0,7): -1
SIM IMSI:
SIM SMS Center Number:
PDD: 0
ASR: 0
ACD: 0
Last event: SIM failed
State: SIM READY REQ
Last send AT: AT+CPIN?"""

# real TG200 output (firmware 91.3.0.50) with a registered SIM; IMEI/IMSI/SMSC anonymised
SPAN_TG200_REGISTERED = """D-channel: 2
Status: Power on, Up, Active, Standard
Type: CPE
Manufacturer: Quectel
Model Name: EC21
Model IMEI: 8642870705xxxxx
Revision: EC21EUXGAR08A08M1G_A0.300.A0.300
Network Name: Tango
Network Status: Registered (Home network)
Signal Quality (0,31): 21
BER value (0,7): -1
SIM IMSI: 270770000000000
SIM SMS Center Number: +352000000000
PDD: 0
ASR: 100
ACD: 15
Last event: Hangup
State: READY
Last send AT: AT+CEER"""

SPAN_NO_SIM = """D-channel: 3
Status: Power on, Provisioned, Down, Active, Standard, Undetected SIM Card"""


def test_parse_span_registered():
    s = parse_span(SPAN_UP)
    assert s["up"] is True and s["registered"] is True and s["roaming"] is False
    assert s["network"] == "POST" and s["csq"] == 24 and s["signal_dbm"] == -65
    assert s["imsi"] == "270011234567890" and s["model"] == "EC25"


def test_parse_span_not_registered_and_no_sim():
    s = parse_span(SPAN_SEARCHING)
    assert s["up"] is True and s["registered"] is False and s["network"] is None
    assert s["csq"] is None and s["signal_dbm"] is None          # 99 = unknown
    assert parse_span(SPAN_NO_SIM)["up"] is False
    assert parse_span("")["up"] is None                             # unknown format -> unknown, not "down"


def test_parse_spans_and_csq():
    out = parse_spans("GSM span 2: Power on, Provisioned, Up, Active, Standard\n"
                      "GSM span 3: Power on, Provisioned, Down, Active, Standard, Undetected SIM Card\n")
    assert out[1]["up"] is True and out[2]["up"] is False and out[1]["span"] == 2
    assert csq_to_dbm(0) == -113 and csq_to_dbm(31) == -51 and csq_to_dbm(99) is None


class FakeTG:
    """Minimal TG API: login, smscommand 'gsm show span N', logoff; events in between."""

    def __init__(self, spans: dict[int, str], password: str = "pw", inline_end: bool = False):
        # inline_end: like the real TG200 - end marker glued to the last line after a literal "\r\n"
        self.spans, self.password, self.commands, self.inline_end = spans, password, [], inline_end

    async def handle(self, reader, writer):
        writer.write(b"Asterisk Call Manager/1.1\r\n")
        try:
            while True:
                msg = {}
                while True:
                    line = (await reader.readline()).decode()
                    if not line:
                        return
                    line = line.strip()
                    if not line:
                        break
                    k, _, v = line.partition(":")
                    msg[k.strip().lower()] = v.strip()
                action = msg.get("action", "").lower()
                if action == "login":
                    ok = msg.get("secret") == self.password
                    writer.write(b"Event: FullyBooted\r\nPrivilege: system,all\r\n\r\n")
                    writer.write(b"Response: Success\r\nMessage: Authentication accepted\r\n\r\n" if ok else
                                 b"Response: Error\r\nMessage: Authentication failed\r\n\r\n")
                elif action == "smscommand":
                    cmd = msg.get("command", "")
                    self.commands.append(cmd)
                    span = int(cmd.split()[-1])
                    body = self.spans.get(span, "No such span")
                    end = "\\r\\n--END COMMAND--\r\n\r\n" if self.inline_end else "\r\n--END COMMAND--\r\n\r\n"
                    writer.write(("Response: Follows\r\nPrivilege: SMSCommand\r\n" + body.replace("\n", "\r\n")
                                  + end).encode())
                elif action == "logoff":
                    writer.write(b"Response: Goodbye\r\n\r\n")
                    await writer.drain()
                    return
                await writer.drain()
        finally:
            writer.close()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *a):
        self.server.close()
        await self.server.wait_closed()


def test_client_reads_ports():
    async def run():
        async with FakeTG({2: SPAN_UP, 3: SPAN_SEARCHING}) as tg:
            ports = await TGClient("127.0.0.1", "api", "pw", tg.port).ports([2, 1])
            return tg.commands, ports
    cmds, ports = asyncio.run(run())
    assert cmds == ["gsm show span 2", "gsm show span 3"]          # span = port + 1
    assert ports[1]["network"] == "POST" and ports[1]["port"] == 1
    assert ports[2]["registered"] is False


def test_real_tg200_without_sim():
    s = parse_span(SPAN_TG200_NO_SIM)
    assert s["up"] is False and s["registered"] is False and s["network"] is None
    assert s["csq"] is None and s["signal_dbm"] is None and s["model"] == "EC21" and s["imsi"] is None
    assert parse_spans("GSM span 2: Power on, Undetected SIM Card, Active, Standard\n")[1]["up"] is False

    async def run():
        async with FakeTG({2: SPAN_TG200_NO_SIM, 3: SPAN_UP}, inline_end=True) as tg:
            return await TGClient("127.0.0.1", "api", "pw", tg.port, timeout=3).ports([1, 2])
    ports = asyncio.run(run())                    # used to hang until the timeout
    assert ports[1]["up"] is False and ports[1]["model"] == "EC21"
    assert ports[2]["up"] is True and ports[2]["network"] == "POST"


def test_real_tg200_registered():
    async def run():
        async with FakeTG({2: SPAN_TG200_REGISTERED, 3: SPAN_TG200_NO_SIM}, inline_end=True) as tg:
            return await TGClient("127.0.0.1", "api", "pw", tg.port, timeout=3).ports([1, 2])
    ports = asyncio.run(run())
    assert ports[1] == {"port": 1, "status": "Power on, Up, Active, Standard", "up": True, "network": "Tango",
                        "network_status": "Registered (Home network)", "registered": True, "roaming": False,
                        "csq": 21, "signal_dbm": -71, "imsi": "270770000000000", "model": "EC21"}
    assert ports[2]["up"] is False


def test_client_errors():
    async def run():
        async with FakeTG({2: SPAN_UP}) as tg:
            with pytest.raises(TGError, match="login refused"):
                await TGClient("127.0.0.1", "api", "wrong", tg.port).ports([1])
            port = tg.port
        with pytest.raises(TGError):                                 # gateway gone
            await TGClient("127.0.0.1", "api", "pw", port, timeout=2).ports([1])
    asyncio.run(run())


class FakeUA:
    def __init__(self):
        self.calls = []

    async def call(self, target, seconds, extra_headers=None):
        self.headers = extra_headers
        self.calls.append(target)
        return {"success": True, "sip_code": 200, "rx": {"audio_ok": True}}


def _probe(tmp_path, gw_port, line):
    p = Probe({"server_url": "http://127.0.0.1:1", "token": "t", "state_dir": str(tmp_path)})
    p.cfg = {"gateway": {"host": "127.0.0.1", "port": gw_port, "user": "api", "password": "pw"}, "lines": [line]}
    sent = []

    async def http(method, path, body=None, timeout=15):
        sent.append((path, body))
        return {"test_id": "t1"} if path.endswith("/announce") else {}
    p.http = http
    return p, sent


MOBILE = {"id": 7, "label": "POST Mobil", "kind": "mobile", "gsm_port": 1, "target": "112", "cli": "+352621000000"}


@pytest.mark.parametrize("span_text, dials, error", [
    (SPAN_UP, True, None),
    (SPAN_SEARCHING, True, None),             # not registered: dial anyway (limited service), outage is measured
    (SPAN_NO_SIM, False, "GSM-Port 1 nicht bereit"),
])
def test_probe_per_port_state(tmp_path, span_text, dials, error):
    async def run():
        async with FakeTG({2: span_text}) as tg:
            p, sent = _probe(tmp_path, tg.port, MOBILE)
            ua = FakeUA()
            rep = await p.run_test(MOBILE, ua, 1)
            return ua, sent, rep
    ua, sent, rep = asyncio.run(run())
    assert sent[0][0].endswith("/announce")                        # announced in every case
    assert bool(ua.calls) is dials
    assert sent[-1][0].endswith("/report") and sent[-1][1]["result"]["gsm"]["port"] == 1
    if error:
        assert rep["error"].startswith(error)
    else:
        assert not rep.get("error")


def test_probe_dials_when_gateway_unreachable(tmp_path):
    async def run():
        async with FakeTG({}) as tg:
            port = tg.port
        p, sent = _probe(tmp_path, port, MOBILE)
        ua = FakeUA()
        rep = await p.run_test(MOBILE, ua, 1)
        return ua, rep
    ua, rep = asyncio.run(run())
    assert ua.calls == ["112"] and rep["gsm"]["error"] and not rep.get("error")


def test_voip_line_ignores_gateway(tmp_path):
    line = {**MOBILE, "kind": "voip", "gsm_port": None}

    async def run():
        p, sent = _probe(tmp_path, 1, line)
        ua = FakeUA()
        return ua, await p.run_test(line, ua, 1)
    ua, rep = asyncio.run(run())
    assert ua.calls == ["112"] and "gsm" not in rep

"""Caller identity: P-Preferred-Identity offered by the probe (format per line) and the identity
headers the termination records for diagnosis."""
import asyncio
import socket

from notrufmon.probe.agent import identity_headers
from notrufmon.server.store import identity_user
from notrufmon.server.terminator import identity_headers as received_identity
from notrufmon.sipmsg import SipMessage
from notrufmon.ua import Account, UserAgent


def test_identity_formats():
    assert identity_user("+35220629993", "e164") == "+35220629993"
    assert identity_user("+35220629993", "plain") == "35220629993"
    assert identity_user("+35220629993", "national") == "20629993"
    assert identity_user("+35220629993", "off") is None and identity_user("", "e164") is None
    line = {"identity_user": "+35220629993", "account": {"domain": "sip.voiceoverip.lu"}}
    assert identity_headers(line) == [("P-Preferred-Identity", "<sip:+35220629993@sip.voiceoverip.lu>")]
    assert identity_headers({"identity_user": None, "account": {"domain": "x"}}) == []


def test_invite_carries_ppi_also_after_auth():
    """A platform that asks for digest auth gets the header in both INVITEs."""
    got = []

    async def run():
        srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        srv.bind(("127.0.0.1", 0))
        srv.setblocking(False)
        loop = asyncio.get_running_loop()
        ua = UserAgent(Account(username="20629993", password="pw", domain="127.0.0.1", port=srv.getsockname()[1],
                               rtp_port_min=34900, rtp_port_max=34940, keepalive_s=0), name="probe")
        await ua.start()
        call = asyncio.ensure_future(ua.call("20629992", 1, ring_timeout=3, extra_headers=identity_headers(
            {"identity_user": "+35220629993", "account": {"domain": "127.0.0.1"}})))
        while len(got) < 2:
            data, addr = await loop.sock_recvfrom(srv, 65535)
            req = SipMessage.parse(data)
            if req.method != "INVITE":
                continue
            got.append(req)
            code, reason = (407, "Proxy Authentication Required") if len(got) == 1 else (486, "Busy Here")
            hdr = [f"SIP/2.0 {code} {reason}"] + [f"Via: {v}" for v in req.get_all("via")] + [
                f"From: {req.get('from')}", f"To: {req.get('to')};tag=t{len(got)}", f"Call-ID: {req.call_id}",
                f"CSeq: {req.get('cseq')}"]
            if code == 407:
                hdr.append('Proxy-Authenticate: Digest realm="r", nonce="n", algorithm=MD5')
            srv.sendto("\r\n".join(hdr + ["Content-Length: 0", "", ""]).encode(), addr)
        res = await call
        await ua.close(unregister=False)
        srv.close()
        return res
    res = asyncio.run(run())
    assert res["sip_code"] == 486
    assert [r.get("p-preferred-identity") for r in got] == ["<sip:+35220629993@127.0.0.1>"] * 2
    assert got[1].get("proxy-authorization")


def test_termination_records_identity_headers():
    raw = (b"INVITE sip:20629992@x SIP/2.0\r\nVia: SIP/2.0/UDP 1.2.3.4;branch=z9hG4bKa\r\n"
           b'From: "Anonymous" <sip:anonymous@anonymous.invalid>;tag=1\r\nTo: <sip:20629992@x>\r\nCall-ID: c\r\n'
           b"CSeq: 1 INVITE\r\nPrivacy: id\r\nDiversion: <sip:20629900@x>;reason=unconditional\r\n"
           b"Content-Length: 0\r\n\r\n")
    h = received_identity(SipMessage.parse(raw))
    assert h["privacy"] == ["id"] and h["diversion"][0].startswith("<sip:20629900@x>")
    assert "anonymous" in h["from"][0] and "p-asserted-identity" not in h

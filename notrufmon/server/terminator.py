"""Termination of the redirected test calls (the "PBX" side of the test system).

The emergency call centre forwards calls from the known test numbers to this SIP
trunk endpoint. It accepts calls only from the configured carrier / centre
addresses, records the calling number as delivered (From and P-Asserted-Identity),
answers, plays the downstream tone signal, checks the upstream tones, and hands
the record to the registry, which matches it to the probe's announced test.

Two ways to receive the redirected calls:
  * SIP trunk with a fixed IP (default): calls from `allowed_sources` / `peer`.
  * Registered number (`register`): the server registers a number at a SIP platform
    and the centre redirects the test numbers to it. Calls are then accepted from
    the registrar / proxy (plus `allowed_sources`). If the registration fails no test
    call can arrive - `reg_state` tells the app so that those tests are counted as a
    fault of the measurement, not of the 112.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
import uuid

from ..sipmsg import parse_nameaddr
from ..ua import Account, UserAgent
from .registry import Registry

log = logging.getLogger("notrufmon.terminator")


def delivered_numbers(req) -> list[str]:
    """Calling-number candidates as delivered: P-Asserted-Identity first, then From."""
    out = []
    for h in req.get_all("p-asserted-identity") + [req.get("from", "")]:
        for part in h.split(","):          # PAI may carry sip: and tel: identities
            uri = parse_nameaddr(part.strip())[1] if part.strip() else ""
            if uri and uri not in out:
                out.append(uri)
    return out


IDENTITY_HEADERS = ("from", "p-asserted-identity", "p-preferred-identity", "privacy", "diversion",
                    "history-info", "remote-party-id")


def identity_headers(req) -> dict:
    """Every header that can carry the caller's number, as received - for diagnosis when the
    number arrives anonymous or as the number of a forwarding party (stored with the call)."""
    out = {}
    for h in IDENTITY_HEADERS:
        vals = req.get_all(h)
        if vals:
            out[h] = vals
    return out


class Terminator:
    def __init__(self, registry: Registry, listen_port: int = 5060, allowed_sources: list | None = None,
                 peer: str = "127.0.0.1", local_ip: str | None = None, public_ip: str | None = None,
                 rtp_port_min: int = 21000, rtp_port_max: int = 21999, answer_delay: float = 0.3,
                 max_call_s: float = 90.0, register: dict | None = None, on_registration=None):
        self.registry = registry
        self.answer_delay, self.max_call_s = answer_delay, max_call_s
        self.on_registration = on_registration
        self._net = {"listen_port": listen_port, "allowed_sources": allowed_sources, "peer": peer,
                     "local_ip": local_ip, "public_ip": public_ip, "rtp_port_min": rtp_port_min,
                     "rtp_port_max": rtp_port_max}
        self._reg_task: asyncio.Task | None = None
        self._setup(register)

    @staticmethod
    def _valid(register: dict | None) -> dict | None:
        return register if register and register.get("username") and register.get("domain") else None

    def _setup(self, register: dict | None) -> None:
        n = self._net
        self.register_cfg = self._valid(register)
        self.reg_state: dict = {"configured": bool(self.register_cfg), "ok": None, "code": None, "reason": "",
                                "since": time.time(), "updated": None, "aor": None}
        if self.register_cfg:
            r = self.register_cfg
            acc = Account(username=str(r["username"]), password=str(r.get("password") or ""), domain=r["domain"],
                          proxy=r.get("proxy") or None, port=int(r.get("port") or 5060),
                          auth_username=r.get("auth_username") or None, expires=int(r.get("expires") or 300),
                          local_port=n["listen_port"], local_ip=n["local_ip"], public_ip=n["public_ip"],
                          rtp_port_min=n["rtp_port_min"], rtp_port_max=n["rtp_port_max"], keepalive_s=20,
                          allowed_sources=n["allowed_sources"] or None)
        else:
            acc = Account(username="notruf", password="", domain=n["peer"], local_port=n["listen_port"],
                          local_ip=n["local_ip"], public_ip=n["public_ip"], rtp_port_min=n["rtp_port_min"],
                          rtp_port_max=n["rtp_port_max"], keepalive_s=0,
                          allowed_sources=n["allowed_sources"] or [n["peer"]])
        self.ua = UserAgent(acc, on_invite=self._on_invite, name="termination")

    async def start(self) -> None:
        await self.ua.start()
        if self.register_cfg:
            # the redirected calls come from the registrar / proxy: always accept them from there
            proxy_ip = ipaddress.ip_address(self.ua.proxy_addr[0])
            if not any(proxy_ip in n for n in self.ua.allowed_nets):
                self.ua.allowed_nets.append(ipaddress.ip_network(f"{proxy_ip}/32"))
            self.reg_state["aor"] = self.ua.aor
            log.info("termination registers as %s", self.reg_state["aor"])
            self._reg_task = asyncio.ensure_future(self.ua.run_registration(self._on_register))
        elif self.on_registration:
            self.on_registration(dict(self.reg_state))       # "not configured": no stale state elsewhere

    async def reconfigure(self, register: dict | None) -> None:
        """New registration settings (web UI): rebuild the SIP side on the same port. A test call
        running at this moment is cut off."""
        await self.close()
        self._setup(register)
        for attempt in range(20):            # the old socket is closed on the next loop iteration
            try:
                await self.start()
                break
            except OSError:
                if attempt == 19:
                    raise
                self._setup(register)
                await asyncio.sleep(0.1)
        log.info("termination reconfigured: %s", "registers as " + str(self.reg_state["aor"])
                 if self.register_cfg else "SIP trunk (no registration)")

    def _on_register(self, res: dict) -> None:
        st, ok = self.reg_state, bool(res.get("ok"))
        if st["ok"] is not ok:
            st["since"] = time.time()
            (log.info if ok else log.warning)("termination registration %s: %s %s", "ok" if ok else "FAILED",
                                              res.get("code") or "", res.get("reason") or "")
        st.update(ok=ok, code=res.get("code"), reason=res.get("reason") or "", updated=time.time())
        if self.on_registration:
            self.on_registration(dict(st))

    def registration_down_during(self, start: float, end: float) -> bool:
        """True if the registration was not ok at some point between start and end (a test window)."""
        st = self.reg_state
        if not st["configured"] or st["ok"] is None:
            return False
        if not st["ok"]:
            return True                          # down now (and it stays down until it is ok again)
        return st["since"] > start               # came back only during the window

    async def close(self) -> None:
        if self._reg_task:
            self._reg_task.cancel()
            await asyncio.gather(self._reg_task, return_exceptions=True)
            self._reg_task = None
        await self.ua.close(unregister=bool(self.register_cfg))

    @property
    def port(self) -> int:
        return self.ua.local_port

    async def _on_invite(self, ua: UserAgent, req, addr) -> None:
        rec = {"id": str(uuid.uuid4()), "started_at": time.time(), "call_id": req.call_id,
               "src": f"{addr[0]}:{addr[1]}", "cli": delivered_numbers(req),
               "dialed": parse_nameaddr(req.get("to", ""))[1], "ruri": req.uri,
               "identity_headers": identity_headers(req)}
        test = self.registry.call_started(rec)
        log.info("incoming call %s from %s (%s) -> test %s", req.call_id, ", ".join(rec["cli"]) or "-",
                 rec["src"], test["id"] if test else "none")
        try:
            res = await ua.answer(req, addr, answer_delay=self.answer_delay, max_duration=self.max_call_s)
        except Exception as e:                     # never leave a matched test hanging
            log.exception("answering failed")
            res = {"answered": False, "reason": f"internal error: {e}"}
        rec.update(answered=res.get("answered"), duration_s=res.get("duration_s"), bye_by=res.get("bye_by"),
                   codec=res.get("codec"), rx=res.get("rx"), reason=res.get("reason"), ended_at=time.time())
        self.registry.call_ended(rec)

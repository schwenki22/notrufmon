"""Yeastar TG200/TG400 gateway: status of the GSM/LTE ports over the TG API.

The TG API is an Asterisk-manager-like text protocol over TCP (default port 5038).
It must be enabled in the gateway's web UI (API user, password, permitted IP = probe).

    Action: Login                 Response: Success
    Username: <user>              Message: Authentication accepted
    Secret: <password>

    Action: smscommand            Response: Follows
    command: gsm show span 2      Privilege: Command
                                  <CLI output, "Key: value" lines>
                                  --END COMMAND--

Span = GSM port + 1 (port 1 -> span 2). Only the status is read here; the calls
themselves go over SIP through the gateway like any other line.

Output format checked against a TG200 (firmware 91.3.0.50, Quectel EC21) without SIM cards;
the lines of a registered port (network name, signal) still come from the documentation.
The parser accepts unknown keys and missing lines.
"""
from __future__ import annotations

import asyncio
import re

DEFAULT_PORT = 5038
END = "--END COMMAND--"


class TGError(Exception):
    pass


def span_of(gsm_port: int) -> int:
    return int(gsm_port) + 1


def csq_to_dbm(csq: int | None) -> int | None:
    """3GPP 27.007 +CSQ: 0 = -113 dBm or less, 31 = -51 dBm or more, 99 = unknown."""
    if csq is None or not 0 <= csq <= 31:
        return None
    return -113 + 2 * csq


def parse_kv(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip().lower()] = v.strip()
    return out


def _span_up(status: str) -> bool:
    words = {w.strip().lower() for w in status.split(",")}
    return "up" in words and not any("undetected" in w or "no sim" in w for w in words)


def parse_spans(text: str) -> dict[int, dict]:
    """'GSM span 2: Power on, Provisioned, Up, Active, Standard' -> {1: {...}} keyed by GSM port."""
    out = {}
    for m in re.finditer(r"GSM span (\d+):\s*(.*)", text, re.I):
        span, status = int(m.group(1)), m.group(2).strip()
        out[span - 1] = {"span": span, "status": status, "up": _span_up(status)}
    return out


def parse_span(text: str) -> dict:
    """Output of 'gsm show span N' -> port state as stored and shown by notrufmon."""
    kv = parse_kv(text)
    status = kv.get("status", "")
    net_status = kv.get("network status", "")
    ns = net_status.lower()
    csq = None
    for k, v in kv.items():
        if k.startswith("signal quality"):
            m = re.match(r"\d+", v)
            csq = int(m.group()) if m else None
    return {
        "status": status,
        "up": _span_up(status) if status else None,
        "network": kv.get("network name") or None,
        "network_status": net_status or None,
        "registered": ("registered" in ns and "not registered" not in ns) if ns else None,
        "roaming": ("roaming" in ns) if ns else None,
        "csq": csq if csq is not None and csq <= 31 else None,
        "signal_dbm": csq_to_dbm(csq),
        "imsi": kv.get("sim imsi") or kv.get("imsi") or None,
        "model": kv.get("model name") or None,
    }


class TGClient:
    """One TCP connection per query: few queries per minute, and the gateway allows
    only a handful of API sessions - holding none open is the robust choice."""

    def __init__(self, host: str, user: str, password: str, port: int = DEFAULT_PORT, timeout: float = 8.0):
        self.host, self.port, self.user, self.password, self.timeout = host, int(port or DEFAULT_PORT), user, \
            password, timeout

    async def _read_block(self, reader: asyncio.StreamReader) -> str:
        """One message: lines up to an empty line."""
        lines = []
        while True:
            raw = await reader.readline()
            if not raw:
                raise TGError("connection closed by gateway")
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                if lines:
                    return "\n".join(lines)
                continue
            lines.append(line)

    async def _session(self, commands: list[str]) -> list[str]:
        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            writer.write(f"Action: Login\r\nUsername: {self.user}\r\nSecret: {self.password}\r\n\r\n".encode())
            await writer.drain()
            while True:                            # skip the banner and unsolicited events
                msg = parse_kv(await self._read_block(reader))
                if "response" in msg:
                    break
            if msg["response"].lower() != "success":
                raise TGError(f"login refused: {msg.get('message') or msg['response']}")
            out = []
            for cmd in commands:
                writer.write(f"Action: smscommand\r\ncommand: {cmd}\r\n\r\n".encode())
                await writer.drain()
                out.append(await self._read_command(reader))
            writer.write(b"Action: Logoff\r\n\r\n")
            await writer.drain()
            return out
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _read_command(self, reader: asyncio.StreamReader) -> str:
        started, body = False, []
        while True:
            raw = await reader.readline()
            if not raw:
                raise TGError("connection closed during command")
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not started:
                low = line.lower()
                if low.startswith("response:"):
                    if "error" in low:
                        rest = await self._read_block(reader)
                        raise TGError(f"command refused: {parse_kv(rest).get('message', rest)}")
                    started = True
                continue                               # events before the response
            if END in line:
                # TG200 (firmware 91.3) appends the end marker to the last line, after a literal
                # "\r\n": "Last send AT: AT+CPIN?\r\n--END COMMAND--"
                head = line.split(END, 1)[0].replace("\\r\\n", "").rstrip()
                if head:
                    body.append(head)
                return "\n".join(body)
            if line.lower().startswith("privilege:"):
                continue
            body.append(line)

    async def commands(self, commands: list[str]) -> list[str]:
        try:
            return await asyncio.wait_for(self._session(commands), self.timeout)
        except asyncio.TimeoutError:
            raise TGError(f"no answer from {self.host}:{self.port} within {self.timeout:.0f} s") from None
        except OSError as e:
            raise TGError(f"{self.host}:{self.port}: {e}") from None

    async def ports(self, gsm_ports: list[int]) -> dict[int, dict]:
        """State of the given GSM ports; an unreachable gateway raises TGError."""
        gsm_ports = sorted(set(int(p) for p in gsm_ports))
        texts = await self.commands([f"gsm show span {span_of(p)}" for p in gsm_ports])
        return {p: {"port": p, **parse_span(t)} for p, t in zip(gsm_ports, texts)}

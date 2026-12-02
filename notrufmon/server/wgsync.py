"""WireGuard hub for remote maintenance of the probes.

Creates the interface, keeps its peers in sync with the database (probes
enrol via POST /api/v1/probe/wireguard) and writes the handshake status back.
Probes only route the server address (e.g. 10.112.0.1/32) through the tunnel:
the 112 test calls keep using the site's normal network path.

Needs NET_ADMIN and host networking. Run: python -m notrufmon.server.wgsync
"""
from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import logging
import os
import signal
import subprocess
import threading

from .config import Config
from .db import Database
from .store import Store

log = logging.getLogger("notrufmon.wgsync")
INTERVAL_S = 10


def run_cmd(args: list[str], input: str | None = None, check: bool = True) -> tuple[int, str]:
    p = subprocess.run(args, input=input, capture_output=True, text=True, timeout=15)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed: {p.stderr.strip()}")
    return p.returncode, p.stdout


class WgManager:
    def __init__(self, cfg: Config, store: Store, run=run_cmd, key_dir: str = "/var/lib/notrufmon-wg"):
        self.wg = cfg.wireguard
        self.store = store
        self.run = run
        self.iface = self.wg["interface"]
        self.net = ipaddress.ip_network(self.wg["network"], strict=False)
        self.server_ip = str(next(self.net.hosts()))
        self.key_file = os.path.join(key_dir, "server.key")

    def ensure_keys(self) -> str:
        if not os.path.exists(self.key_file):
            os.makedirs(os.path.dirname(self.key_file), mode=0o700, exist_ok=True)
            _, priv = self.run(["wg", "genkey"])
            fd = os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(priv.strip() + "\n")
            log.info("generated server key %s", self.key_file)
        with open(self.key_file) as f:
            priv = f.read().strip()
        _, pub = self.run(["wg", "pubkey"], input=priv + "\n")
        pub = pub.strip()
        if self.store.get_setting("wg_server_public_key") != pub:
            self.store.set_setting("wg_server_public_key", pub)
        return pub

    def ensure_interface(self) -> None:
        rc, _ = self.run(["ip", "link", "show", self.iface], check=False)
        if rc != 0:
            self.run(["ip", "link", "add", self.iface, "type", "wireguard"])
            log.info("created interface %s", self.iface)
        self.run(["wg", "set", self.iface, "listen-port", str(self.wg["listen_port"]),
                  "private-key", self.key_file])
        addr = f"{self.server_ip}/{self.net.prefixlen}"
        _, out = self.run(["ip", "-o", "-4", "addr", "show", "dev", self.iface], check=False)
        if addr not in out:
            self.run(["ip", "addr", "add", addr, "dev", self.iface])
        self.run(["ip", "link", "set", "up", "dev", self.iface])

    def sync_peers(self) -> None:
        desired = {p["wg_public_key"]: f"{p['wg_address']}/32" for p in self.store.wg_peers()}
        _, out = self.run(["wg", "show", self.iface, "allowed-ips"], check=False)
        current = {}
        for line in out.splitlines():
            parts = line.split()
            if parts:
                current[parts[0]] = parts[1] if len(parts) > 1 else ""
        for pub in current:
            if pub not in desired:
                self.run(["wg", "set", self.iface, "peer", pub, "remove"])
                log.info("removed peer %s", pub[:10])
        for pub, allowed in desired.items():
            if current.get(pub) != allowed:
                self.run(["wg", "set", self.iface, "peer", pub, "allowed-ips", allowed])
                log.info("peer %s -> %s", pub[:10], allowed)

    def update_status(self) -> None:
        _, out = self.run(["wg", "show", self.iface, "dump"], check=False)
        for line in out.splitlines()[1:]:
            f = line.split("\t")
            if len(f) < 5:
                continue
            pub, endpoint, hs = f[0], f[2], int(f[4] or 0)
            ts = dt.datetime.fromtimestamp(hs, dt.timezone.utc) if hs else None
            self.store.wg_status(pub, ts, None if endpoint == "(none)" else endpoint)

    def step(self) -> None:
        self.ensure_interface()
        self.sync_peers()
        self.update_status()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="notrufmon.server.wgsync")
    p.add_argument("--config")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.load(a.config)
    stop = threading.Event()
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: stop.set())
    if not cfg.wireguard["enabled"]:
        log.warning("wireguard.endpoint not set in config.yaml - WireGuard disabled, idling")
        stop.wait()
        return 0
    db = Database(cfg.dsn)
    db.ensure_schema()
    mgr = WgManager(cfg, Store(db, cfg.country_code))
    pub = mgr.ensure_keys()
    log.info("WireGuard hub %s on %s:%s, network %s, server public key %s", mgr.iface, mgr.server_ip,
             cfg.wireguard["listen_port"], cfg.wireguard["network"], pub)
    while not stop.is_set():
        try:
            mgr.step()
        except Exception:
            log.exception("wireguard sync failed")
        stop.wait(INTERVAL_S)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

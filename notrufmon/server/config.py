"""Server configuration (config.yaml): database, termination, test schedule, web.

Sites and lines are managed in the web UI (database)."""
from __future__ import annotations

import copy
import os

import yaml


def _merge(base: dict, over: dict | None) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


DEFAULTS = {
    "database": {"dsn": None},
    "termination": {
        "listen_port": 5060,          # SIP trunk port the redirected calls arrive on
        "local_ip": None,             # None = from the routing table
        "public_ip": None,            # set if the server sits behind 1:1 NAT
        "peer": "127.0.0.1",          # carrier / centre SBC (also the default allowed source)
        "allowed_sources": None,      # list of IPs / CIDR the calls may come from
        "rtp_port_min": 21000,
        "rtp_port_max": 21999,
        "answer_delay_s": 0.3,
        "max_call_s": 90,
        "register": None,             # optional: register a number instead of a fixed-IP trunk
    },
    "schedule": {
        "interval_s": 900,            # one test per line every 15 min
        "call_s": 15,                 # length of a test call
        "gap_s": 30,                  # pause between two lines of the same site
        "window_s": 90,               # a call must arrive within this time after the announcement
        "grace_s": 120,
    },
    "alerting": {"smtp": {"host": None, "port": None, "ssl": False, "starttls": True, "username": None,
                          "password": None, "from": None, "ca_file": None}},
    "wireguard": {
        "endpoint": None,             # public name:port the probes connect to; None = no tunnel
        "listen_port": 51820,
        "network": "10.112.0.0/24",   # server .1, probes .2, .3, ...
        "interface": "wg-notruf",
    },
    "country_code": "352",
    "web": {"public_url": None, "timezone": "Europe/Luxembourg"},
}


class Config:
    def __init__(self, data: dict):
        self.raw = data
        c = _merge(DEFAULTS, data)
        self.dsn = os.environ.get("NOTRUFMON_DSN") or c["database"]["dsn"]
        # password of the read-only database login for Grafana; unset = no Grafana login
        self.grafana_db_password = os.environ.get("NOTRUFMON_GRAFANA_DB_PASSWORD") or None
        self.termination = c["termination"]
        reg = self.termination.get("register")
        if isinstance(reg, dict):
            # the SIP password belongs in .env (TERM_SIP_PASSWORD), not in config.yaml
            reg["password"] = os.environ.get("NOTRUFMON_TERM_SIP_PASSWORD") or reg.get("password") or ""
        else:
            self.termination["register"] = None
        self.schedule = c["schedule"]
        self.country_code = str(c["country_code"])
        self.web = c["web"]
        self.alerting = c["alerting"]
        self.wireguard = c["wireguard"]
        self.wireguard["enabled"] = bool(self.wireguard.get("endpoint"))

    @classmethod
    def load(cls, path: str | None = None) -> "Config":
        path = path or os.environ.get("NOTRUFMON_CONFIG", "/etc/notrufmon/config.yaml")
        with open(path, encoding="utf-8") as f:
            return cls(yaml.safe_load(f) or {})

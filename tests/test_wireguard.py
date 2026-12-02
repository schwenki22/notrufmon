"""WireGuard remote maintenance: enrolment, hub sync (with fake wg/ip commands), probe config."""
import base64
import os
import tempfile

import pytest

from notrufmon.probe.wgenroll import render
from notrufmon.server.store import valid_wg_key

DSN = os.environ.get("NOTRUFMON_TEST_DSN", "postgresql://notrufmon:notrufmon@127.0.0.1:5432/notrufmon_test")


def _key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def test_render_routes_only_the_server():
    conf = render("PRIV", {"address": "10.112.0.2/32", "server_public_key": "SPUB", "endpoint": "notruf.test:51820",
                           "allowed_ips": "10.112.0.1/32", "keepalive": 25})
    assert "AllowedIPs = 10.112.0.1/32" in conf and "Address = 10.112.0.2/32" in conf
    assert "0.0.0.0/0" not in conf and "Endpoint = notruf.test:51820" in conf


def test_valid_wg_key():
    assert valid_wg_key(_key()) and not valid_wg_key("kaputt") and not valid_wg_key("") \
        and not valid_wg_key(base64.b64encode(b"x" * 31).decode())


@pytest.fixture()
def env():
    psycopg = pytest.importorskip("psycopg")
    try:
        conn = psycopg.connect(DSN, autocommit=True, connect_timeout=3)
    except Exception as e:
        pytest.skip(f"no test database: {e}")
    for t in ("lines", "sites", "settings"):
        conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    conn.close()
    from notrufmon.server.config import Config
    from notrufmon.server.db import Database
    from notrufmon.server.store import Store
    db = Database(DSN)
    db.ensure_schema()
    s = Store(db)
    for sid in ("esch", "wiltz"):
        s.create_site(sid, {"name": sid.title()})
    cfg = Config({"database": {"dsn": DSN}, "wireguard": {"endpoint": "notruf.test:51820"}})
    yield s, cfg
    db.close()


def test_enrolment(env):
    from notrufmon.server.store import ValidationError
    s, cfg = env
    net = cfg.wireguard["network"]
    k1 = _key()
    assert s.wg_enroll("esch", k1, net) == "10.112.0.2"
    assert s.wg_enroll("esch", k1, net) == "10.112.0.2"                   # re-enrolment keeps the address
    with pytest.raises(ValidationError, match="anderen Standort"):
        s.wg_enroll("wiltz", k1, net)
    with pytest.raises(ValidationError):
        s.wg_enroll("wiltz", "kaputt", net)
    assert s.wg_enroll("wiltz", _key(), net) == "10.112.0.3"
    k_new = _key()
    assert s.wg_enroll("esch", k_new, net) == "10.112.0.2"                # new key (renew), same address
    s.wg_reset("esch")
    assert s.site("esch")["wg_address"] is None
    assert s.wg_enroll("esch", _key(), net) == "10.112.0.2"               # freed address is reused


def test_hub_sync_commands(env):
    from notrufmon.server.wgsync import WgManager
    s, cfg = env
    k1 = _key()
    s.wg_enroll("esch", k1, cfg.wireguard["network"])
    stale, calls = _key(), []

    def fake(args, input=None, check=True):
        calls.append(args)
        if args[:3] == ["ip", "link", "show"]:
            return 1, ""
        if args[:2] == ["wg", "genkey"]:
            return 0, _key() + "\n"
        if args[:2] == ["wg", "pubkey"]:
            return 0, "SERVERPUB=\n"
        if args[-1] == "allowed-ips":
            return 0, f"{stale}\t10.112.0.9/32\n"
        if args[-1] == "dump":
            return 0, f"priv\tpub\t51820\toff\n{k1}\t(none)\t203.0.113.7:40000\t10.112.0.2/32\t1795400000\t1\t2\t25\n"
        return 0, ""
    m = WgManager(cfg, s, run=fake, key_dir=tempfile.mkdtemp())
    assert m.ensure_keys() == "SERVERPUB=" and s.get_setting("wg_server_public_key") == "SERVERPUB="
    m.step()
    flat = [" ".join(a) for a in calls]
    assert "ip link add wg-notruf type wireguard" in flat
    assert "ip addr add 10.112.0.1/24 dev wg-notruf" in flat
    assert f"wg set wg-notruf peer {stale} remove" in flat
    assert f"wg set wg-notruf peer {k1} allowed-ips 10.112.0.2/32" in flat
    row = s.site("esch")
    assert row["wg_endpoint"] == "203.0.113.7:40000" and row["wg_last_handshake"].year == 2026

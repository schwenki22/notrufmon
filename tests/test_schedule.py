"""Test schedule: settings over config.yaml, sites spread evenly and re-spread when sites come
and go, the probe notices its new start time, occupancy warning."""
import os

import pytest

from notrufmon.server.store import ValidationError, parse_schedule

DSN = os.environ.get("NOTRUFMON_TEST_DSN", "postgresql://notrufmon:notrufmon@127.0.0.1:5432/notrufmon_test")
DEFAULTS = {"interval_s": 900, "call_s": 15, "gap_s": 30, "window_s": 90, "grace_s": 120}


def test_parse_schedule():
    v = parse_schedule({"sched_interval_s": "600", "sched_call_s": "15", "sched_gap_s": "0"})
    assert v == {"sched_interval_s": "600", "sched_call_s": "15", "sched_gap_s": "0"}
    for bad in ({"sched_interval_s": "30", "sched_call_s": "15", "sched_gap_s": "0"},
                {"sched_interval_s": "600", "sched_call_s": "abc", "sched_gap_s": "0"},
                {"sched_interval_s": "60", "sched_call_s": "90", "sched_gap_s": "0"}):
        with pytest.raises(ValidationError):
            parse_schedule(bad)


@pytest.fixture()
def store():
    psycopg = pytest.importorskip("psycopg")
    try:
        conn = psycopg.connect(DSN, autocommit=True, connect_timeout=3)
    except Exception as e:
        pytest.skip(f"no test database: {e}")
    for t in ("lines", "sites", "settings"):
        conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    conn.close()
    from notrufmon.server.db import Database
    from notrufmon.server.store import Store
    db = Database(DSN)
    db.ensure_schema()
    s = Store(db)
    yield s
    db.close()


def _site(s, sid, lines=1):
    s.create_site(sid, {"name": sid.title()})
    for i in range(lines):
        s.add_line(sid, {"label": f"L{i}", "network": f"N{i}", "cli": "+35220626375", "target": "112", "sip_domain": "x",
                         "username": "u"})


def test_even_spread_and_respread(store):
    for sid in ("esch", "ettelbruck", "wiltz"):
        _site(store, sid)
    _site(store, "leer", lines=0)                              # no line: does not take a slot
    sched = store.schedule(DEFAULTS)
    assert [store.site_offset(x, 900) for x in ("esch", "ettelbruck", "wiltz")] == [0, 300, 600]
    wiltz = store.site("wiltz")
    v_before = store.config_version(wiltz, sched)
    cfg = store.probe_config(wiltz, sched)
    assert cfg["schedule"]["offset_s"] == 600 and cfg["config_version"] == v_before
    _site(store, "remich")                                     # a fourth site: everybody moves
    assert [store.site_offset(x, 900) for x in ("esch", "ettelbruck", "remich", "wiltz")] == [0, 225, 450, 675]
    assert store.config_version(store.site("wiltz"), sched) != v_before   # the wiltz probe reloads
    store.update_site("remich", {"enabled": "0"})              # disabled again: back to three
    assert store.site_offset("wiltz", 900) == 600 and store.site_offset("remich", 900) == 0


def test_schedule_from_settings_and_plan(store):
    _site(store, "esch", lines=3)
    _site(store, "wiltz", lines=1)
    assert store.schedule(DEFAULTS)["interval_s"] == 900
    for k, v in {"sched_interval_s": "120", "sched_call_s": "30", "sched_gap_s": "10"}.items():
        store.set_setting(k, v)
    sched = store.schedule(DEFAULTS)
    assert (sched["interval_s"], sched["call_s"], sched["gap_s"], sched["window_s"]) == (120, 30, 10, 90)
    plan = store.schedule_plan(sched)
    esch = plan["sites"][0]
    assert plan["slot"] == 60 and esch["offset"] == 0 and esch["overlap"]   # 3 lines do not fit in 60 s
    assert [ln["at"] for ln in esch["lines"]] == [0, 48, 96]
    assert not plan["sites"][1]["overlap"] and plan["networks"]["112 · N0"] == 60  # N0 at 0 s and 60 s
    assert plan["networks"]["112 · N2"] == 120                                       # only once per interval


def test_longest_gap_not_the_average(store):
    _site(store, "a", lines=2)                                # N0 at 0, N1 at 53
    _site(store, "b", lines=2)                                # N0 at 300, N1 at 353
    _site(store, "c", lines=1)                                # N0 at 600
    plan = store.schedule_plan(store.schedule(DEFAULTS))
    assert plan["networks"]["112 · N0"] == 300                # 0, 300, 600: even
    assert plan["networks"]["112 · N1"] == 600                # 53 and 353: the gap 353 -> 953 is 10 min

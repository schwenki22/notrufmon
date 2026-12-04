"""Grafana: dashboards current, every query runs as the read-only login, secrets invisible.
The database part is skipped without a test database (NOTRUFMON_TEST_DSN)."""
import importlib.util
import json
import os
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
GRAFANA = ROOT / "deploy/server/grafana"
DSN = os.environ.get("NOTRUFMON_TEST_DSN", "postgresql://notrufmon:notrufmon@127.0.0.1:5432/notrufmon_test")


def _gen():
    spec = importlib.util.spec_from_file_location("make_dashboards", GRAFANA / "make_dashboards.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_dashboards_are_generated():
    for name, text in _gen().render().items():
        assert (GRAFANA / "dashboards" / name).read_text(encoding="utf-8") == text, \
            f"{name} outdated: python3 deploy/server/grafana/make_dashboards.py"


def _queries():
    for name in _gen().DASHBOARDS:
        d = json.loads((GRAFANA / "dashboards" / name).read_text(encoding="utf-8"))
        for v in d["templating"]["list"]:
            yield f"{name}:var:{v['name']}", v["query"]
        for p in d["panels"]:
            for t in p.get("targets", []):
                yield f"{name}:{p['title']}", t["rawSql"]
        for a in d["annotations"]["list"]:
            yield f"{name}:annotation:{a['name']}", a["target"]["rawSql"]


def _expand(sql: str, network: str, site: str, service: str = "'__all'") -> str:
    """What Grafana's PostgreSQL macros turn into (enough to check syntax and grants)."""
    sql = re.sub(r"\$__timeFilter\(([^)]+)\)", r"\1 BETWEEN now() - interval '30 days' AND now()", sql)
    sql = re.sub(r"\$__timeGroupAlias\(([^,]+),[^)]+\)", r"date_trunc('hour', \1) AS time", sql)
    sql = sql.replace("$__timeFrom()", "(now() - interval '30 days')").replace("$__timeTo()", "now()")
    return sql.replace("$network", network).replace("$site", site).replace("$service", service)


@pytest.fixture(scope="module")
def ro_conn():
    psycopg = pytest.importorskip("psycopg")
    try:
        psycopg.connect(DSN, connect_timeout=3).close()
    except Exception as e:
        pytest.skip(f"no test database: {e}")
    from notrufmon.server.db import Database
    db = Database(DSN)
    db.ensure_schema()
    db.ensure_grafana_role("ro-test-pw")
    db.ensure_grafana_role("ro-test-pw")            # idempotent (ALTER on the second run)
    m = re.match(r"postgresql://[^@]+@(.+)$", DSN)
    conn = psycopg.connect(f"postgresql://grafana_ro:ro-test-pw@{m.group(1)}", autocommit=True)
    yield conn
    conn.close()


@pytest.mark.parametrize("network, site", [("'__all'", "'__all'"), ("'POST', 'VoIP A'", "'ettelbruck'")])
def test_queries_run_read_only(ro_conn, network, site):
    queries = list(_queries())
    assert len(queries) >= 16
    for where, sql in queries:
        try:
            ro_conn.execute(_expand(sql, network, site)).fetchall()
        except Exception as e:
            raise AssertionError(f"{where}: {e}\n{sql}") from None


def test_secrets_invisible_and_read_only(ro_conn):
    import psycopg
    for sql in ("SELECT password FROM lines", "SELECT token_hash FROM sites", "SELECT gw_api_password FROM sites",
                "SELECT * FROM lines", "SELECT * FROM settings", "SELECT * FROM users",
                "SELECT * FROM audit_log", "DELETE FROM tests"):
        with pytest.raises(psycopg.Error):
            ro_conn.execute(sql)

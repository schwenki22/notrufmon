"""Database access (psycopg 3, synchronous; called from threads)."""
from __future__ import annotations

import datetime as dt
import json
import logging
import pathlib
import threading

import psycopg

log = logging.getLogger("notrufmon.db")
SCHEMA = pathlib.Path(__file__).with_name("schema.sql")
GRAFANA_ROLE = "grafana_ro"
# what Grafana may read; None = whole table. Never passwords or token hashes.
GRAFANA_GRANTS = {
    "tests": None,
    "calls_in": None,
    "probe_health": None,
    "sites": ("id", "name", "region", "enabled", "created_at", "updated_at"),
    "lines": ("id", "site_id", "position", "label", "kind", "network", "cli", "target", "enabled",
              "register", "gsm_port", "created_at"),
    "alert_state": None,
    "alert_log": None,
    "maintenance": None,
}


def _ts(v) -> dt.datetime:
    if v is None:
        return dt.datetime.now(dt.timezone.utc)
    return dt.datetime.fromtimestamp(float(v), dt.timezone.utc)


class Database:
    def __init__(self, dsn: str):
        self.dsn = dsn
        self._conn: psycopg.Connection | None = None
        self._lock = threading.Lock()

    def _connect(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(self.dsn, autocommit=True, connect_timeout=10)
        return self._conn

    def execute(self, sql: str, params=None) -> None:
        with self._lock:
            for attempt in range(2):
                try:
                    with self._connect().cursor() as cur:
                        cur.execute(sql, params)
                    return
                except psycopg.OperationalError:
                    self._conn = None
                    if attempt:
                        raise

    def transaction(self, statements: list[tuple[str, tuple]]) -> None:
        """Run several statements atomically (all or nothing)."""
        with self._lock:
            conn = self._connect()
            with conn.transaction():
                with conn.cursor() as cur:
                    for sql, params in statements:
                        cur.execute(sql, params)

    def query(self, sql: str, params=None) -> list[dict]:
        """Run a statement and return all rows as dicts (empty list if no result set)."""
        from psycopg.rows import dict_row
        with self._lock:
            for attempt in range(2):
                try:
                    with self._connect().cursor(row_factory=dict_row) as cur:
                        cur.execute(sql, params)
                        return cur.fetchall() if cur.description else []
                except psycopg.OperationalError:
                    self._conn = None
                    if attempt:
                        raise
        return []

    def close(self) -> None:
        with self._lock:
            if self._conn is not None and not self._conn.closed:
                self._conn.close()
            self._conn = None

    def ensure_schema(self) -> None:
        self.execute(SCHEMA.read_text())

    def ensure_grafana_role(self, password: str) -> None:
        """Read-only login for Grafana. Column-level grants: SIP passwords, the gateway's
        API password and the probe token hashes stay invisible. Applied at every start,
        so a new password in .env or a new column takes effect after a restart."""
        from psycopg import sql
        role = sql.Identifier(GRAFANA_ROLE)
        stmts = [sql.SQL("SELECT pg_advisory_xact_lock(911113)")]
        exists = self.query("SELECT 1 FROM pg_roles WHERE rolname = %s", (GRAFANA_ROLE,))
        stmts.append(sql.SQL("{} ROLE {} LOGIN PASSWORD {}").format(
            sql.SQL("ALTER" if exists else "CREATE"), role, sql.Literal(password)))
        stmts += [
            sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(role),
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(self.query("SELECT current_database() AS d")[0]["d"]), role),
            sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role),
            sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(role),
            sql.SQL("ALTER ROLE {} SET statement_timeout = '30s'").format(role),
        ]
        for table, cols in GRAFANA_GRANTS.items():
            if cols is None:
                stmts.append(sql.SQL("GRANT SELECT ON {} TO {}").format(sql.Identifier(table), role))
            else:
                stmts.append(sql.SQL("GRANT SELECT ({}) ON {} TO {}").format(
                    sql.SQL(", ").join(map(sql.Identifier, cols)), sql.Identifier(table), role))
        with self._lock:
            conn = self._connect()
            with conn.transaction(), conn.cursor() as cur:
                for st in stmts:
                    cur.execute(st)

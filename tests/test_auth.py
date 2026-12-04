"""Users, roles, sessions: password hashing, cookie tampering and expiry, lockout, last admin,
and the rights of each role against the real server (incl. the Grafana forward-auth)."""
import http.cookiejar
import os
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from notrufmon.server import auth
from test_system import ADMIN, _get, _post, server  # noqa: F401  (server fixture)

DSN = os.environ.get("NOTRUFMON_TEST_DSN", "postgresql://notrufmon:notrufmon@127.0.0.1:5432/notrufmon_test")


def test_password_hash():
    h = auth.hash_password("Geheim-Passwort")
    assert h.startswith("scrypt$") and auth.check_password("Geheim-Passwort", h)
    assert not auth.check_password("geheim-passwort", h) and not auth.check_password("x", "kaputt")
    assert auth.hash_password("Geheim-Passwort") != h                 # salted


def test_rules():
    r = auth.required_role
    assert r("GET", "/admin/login") is None and r("POST", "/admin/login") is None
    assert r("GET", "/admin/") == "viewer" and r("GET", "/admin") == "viewer"
    assert r("GET", "/admin/sites/esch") == "viewer" and r("GET", "/admin/reports/pdf") == "viewer"
    assert r("POST", "/admin/sites/esch/testcall") == "operator"
    assert r("POST", "/admin/maintenance/new") == "operator" and r("GET", "/admin/alerting") == "operator"
    for m, path in (("POST", "/admin/alerting"), ("GET", "/admin/schedule"), ("GET", "/admin/lines/3"),
                    ("POST", "/admin/sites/esch"), ("GET", "/admin/users"), ("GET", "/admin/termination"),
                    ("GET", "/admin/sites/new"), ("GET", "/admin/irgendwas")):
        assert r(m, path) == "admin", path
    assert auth.allowed({"role": "operator"}, "viewer") and not auth.allowed({"role": "viewer"}, "operator")
    assert not auth.allowed(None, "viewer") and auth.allowed(None, None)


@pytest.fixture()
def users():
    psycopg = pytest.importorskip("psycopg")
    try:
        conn = psycopg.connect(DSN, autocommit=True, connect_timeout=3)
    except Exception as e:
        pytest.skip(f"no test database: {e}")
    for t in ("users", "audit_log", "settings"):
        conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    conn.close()
    from notrufmon.server.db import Database
    from notrufmon.server.store import Store
    db = Database(DSN)
    db.ensure_schema()
    yield auth.Users(db), Store(db)
    db.close()


def test_users_lockout_last_admin_and_cookie(users):
    u, store = users
    with pytest.raises(auth.AuthError):
        u.create("chef", "zu-kurz", "admin")                           # password too short
    u.create("chef", "Chef-Passwort-1", "admin")
    with pytest.raises(auth.AuthError):
        u.create("chef", "Chef-Passwort-2", "viewer")                  # exists
    with pytest.raises(auth.AuthError, match="letzte Admin"):
        u.update("chef", role="viewer")
    with pytest.raises(auth.AuthError, match="letzte Admin"):
        u.delete("chef")
    for _ in range(auth.MAX_FAILS):
        with pytest.raises(auth.AuthError, match="falsch"):
            u.authenticate("chef", "falsch")
    with pytest.raises(auth.AuthError, match="Fehlversuche"):
        u.authenticate("chef", "Chef-Passwort-1")                      # locked even with the right one
    store.db.execute("UPDATE users SET locked_until = now() - interval '1 second'")
    user = u.authenticate("chef", "Chef-Passwort-1")
    c = auth.make_cookie(store, user)
    assert auth.read_cookie(store, u, c)["username"] == "chef"
    assert auth.read_cookie(store, u, c[:-2] + "AA") is None             # tampered
    assert auth.read_cookie(store, u, c, now=time.time() + auth.LIFETIME_S + 5) is None   # expired
    u.set_password("chef", "Neues-Passwort-1")
    assert auth.read_cookie(store, u, c) is None                       # password changed: session ends
    u.create("leser", "Leser-Passwort-1", "viewer")
    u.update("leser", enabled=False)
    with pytest.raises(auth.AuthError):
        u.authenticate("leser", "Leser-Passwort-1")


def _opener(base, username=None, password=None):
    jar = http.cookiejar.CookieJar()
    o = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    if username:
        o.open(urllib.request.Request(base + "/admin/login", method="POST", headers={"Origin": base},
                                      data=urllib.parse.urlencode({"username": username,
                                                                   "password": password}).encode()), timeout=10)
    return o


def _status(o, base, path, data=None):
    req = urllib.request.Request(base + path, method="POST" if data is not None else "GET", headers={"Origin": base},
                                 data=urllib.parse.urlencode(data).encode() if data is not None else None)
    try:
        with o.open(req, timeout=10) as r:
            return r.status, r.geturl(), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.url, e.read().decode()


def test_roles_against_server(server):
    base, appmod = server
    _post(base, "/admin/sites/new", {"id": "auth-site", "name": "Auth-Standort"})
    _post(base, "/admin/users/new", {"username": "bediener", "password": "Bediener-Pass-1", "role": "operator"})
    _post(base, "/admin/users/new", {"username": "leser", "password": "Leser-Passwort-1", "role": "viewer"})
    anon, op, view = _opener(base), _opener(base, "bediener", "Bediener-Pass-1"), _opener(base, "leser", "Leser-Passwort-1")

    code, url, _ = _status(anon, base, "/admin/tests")                 # not logged in: login page
    assert code == 200 and "/admin/login?next=/admin/tests" in url
    assert _status(anon, base, "/admin/sites/auth-site/testcall", {})[0] == 401

    assert _status(view, base, "/admin/")[0] == 200
    code, _, page = _status(view, base, "/admin/sites/auth-site")
    assert code == 200 and "Testdurchlauf jetzt" not in page and "Neuer Probe-Token" not in page
    assert "Prüfplan" not in _status(view, base, "/admin/")[2]          # nav hides admin pages
    assert _status(view, base, "/admin/sites/auth-site/testcall", {})[0] == 403
    assert _status(view, base, "/admin/schedule")[0] == 403 and _status(view, base, "/admin/alerting")[0] == 403

    code, _, page = _status(op, base, "/admin/sites/auth-site")
    assert "Testdurchlauf jetzt" in page and "Neuer Probe-Token" not in page and "Leitung hinzufügen" not in page
    assert _status(op, base, "/admin/sites/auth-site/testcall", {})[0] == 200
    code, _, page = _status(op, base, "/admin/alerting")
    assert code == 200 and "Wartungsfenster" in page and "Mailserver" not in page
    assert _status(op, base, "/admin/alerting", {"alert_to": "x@y.lu"})[0] == 403
    assert _status(op, base, "/admin/users")[0] == 403 and _status(op, base, "/admin/termination")[0] == 403

    # Grafana forward auth
    assert _status(anon, base, "/auth/grafana")[1].endswith("/admin/login?next=/grafana/")
    for o, role in ((op, "Viewer"), (view, "Viewer"), (OPENER_ADMIN(base), "Admin")):
        req = urllib.request.Request(base + "/auth/grafana")
        with o.open(req, timeout=10) as r:
            assert r.status == 200 and r.headers["X-WEBAUTH-ROLE"] == role

    # own password change ends other sessions of that user
    other = _opener(base, "leser", "Leser-Passwort-1")
    assert _status(view, base, "/admin/account", {"old": "Leser-Passwort-1", "new": "Leser-Neu-12345",
                                                  "new2": "Leser-Neu-12345"})[0] == 200
    assert _status(view, base, "/admin/")[0] == 200                     # this session stays
    assert "/admin/login" in _status(other, base, "/admin/")[1]         # the other one is out

    audit = _get(base, "/admin/audit")
    assert "Testdurchlauf ausgelöst" in audit and "bediener" in audit and "Benutzer angelegt" in audit
    _status(anon, base, "/admin/login", {"username": "leser", "password": "falsch"})
    assert "Anmeldung fehlgeschlagen" in _get(base, "/admin/audit")
    assert "Abgemeldet" in _status(op, base, "/admin/logout", {})[2]
    assert "/admin/login" in _status(op, base, "/admin/")[1]


def OPENER_ADMIN(base):
    return _opener(base, *ADMIN)


def test_cli_create_admin(users, monkeypatch, capsys):
    import io
    from notrufmon.server import users as cli
    monkeypatch.setattr(cli.Config, "load", classmethod(lambda c, path=None: c({"database": {"dsn": DSN}})))
    monkeypatch.setattr("sys.stdin", io.StringIO("Erster-Admin-1\n"))
    assert cli.main(["create-admin", "erster", "--password-stdin"]) == 0
    u, _ = users
    assert u.get("erster")["role"] == "admin" and auth.check_password("Erster-Admin-1", u.get("erster")["password_hash"])
    monkeypatch.setattr("sys.stdin", io.StringIO("kurz\n"))
    assert cli.main(["reset-password", "erster", "--password-stdin"]) == 1

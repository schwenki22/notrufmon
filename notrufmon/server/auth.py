"""Users, roles and sessions for the web UI and Grafana (standard library only).

Roles (each includes the ones below it):
  admin     everything: sites, lines, termination, schedule, alerting, mail server, users
  operator  look at everything, "test now", maintenance windows; no settings
  viewer    look only: start page, sites, test calls, reports, Grafana

Passwords: scrypt with a random salt. Session: a cookie signed with HMAC-SHA256
(secret kept in the database), valid 12 h; it carries a fingerprint of the
password hash, so changing a password ends that user's other sessions.
Five failed logins lock the account for five minutes.

The rights are checked on the server for every /admin request (RULES); the
templates only hide what a role may not use.
"""
from __future__ import annotations

import base64
import contextvars
import datetime as dt
import hashlib
import hmac
import re
import secrets
import time

from .db import Database

ROLES = {"viewer": 1, "operator": 2, "admin": 3}
ROLE_LABELS = {"admin": "Admin", "operator": "Bediener", "viewer": "Leser"}
GRAFANA_ROLE = {"admin": "Admin", "operator": "Viewer", "viewer": "Viewer"}
COOKIE = "notrufmon_session"
LIFETIME_S = 12 * 3600
MAX_FAILS, LOCK_S = 5, 300
USERNAME_RE = re.compile(r"^[A-Za-z0-9._@\-]{2,64}$")
MIN_PASSWORD = 10

current_user: contextvars.ContextVar[dict | None] = contextvars.ContextVar("current_user", default=None)

# first match wins; role None = no login needed
RULES = [
    ("*", r"/admin/login", None),
    ("GET", r"/admin", "viewer"),
    ("*", r"/admin/(users|audit)(/.*)?", "admin"),
    ("*", r"/admin/sites/new", "admin"),                    # before the viewer rule for /admin/sites/<id>
    ("*", r"/admin/(account|logout)", "viewer"),
    ("POST", r"/admin/sites/[^/]+/testcall", "operator"),
    ("POST", r"/admin/maintenance/.*", "operator"),
    ("GET", r"/admin/alerting", "operator"),
    ("GET", r"/admin/(|sites/[^/]+|tests|reports|reports/pdf|reports/csv)", "viewer"),
    ("*", r"/admin(/.*)?", "admin"),
]
_RULES = [(m, re.compile(f"^{p}$"), r) for m, p, r in RULES]


class AuthError(ValueError):
    pass


def required_role(method: str, path: str) -> str | None:
    for m, rx, role in _RULES:
        if (m == "*" or m == method) and rx.match(path):
            return role
    return "admin"


def allowed(user: dict | None, role: str | None) -> bool:
    return role is None or bool(user and ROLES.get(user["role"], 0) >= ROLES[role])


# ----------------------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 2 ** 14, 8, 1
    h = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}"


def check_password(password: str, stored: str | None) -> bool:
    try:
        algo, n, r, p, salt, h = (stored or "").split("$")
        if algo != "scrypt":
            return False
        calc = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                              dklen=len(base64.b64decode(h)))
        return hmac.compare_digest(calc, base64.b64decode(h))
    except (ValueError, TypeError):
        return False


def check_new_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD:
        raise AuthError(f"Das Passwort muss mindestens {MIN_PASSWORD} Zeichen lang sein")


# ----------------------------------------------------------------------------- users
class Users:
    def __init__(self, db: Database):
        self.db = db

    def list(self) -> list[dict]:
        return self.db.query("SELECT id, username, role, enabled, created_at, last_login, locked_until "
                             "FROM users ORDER BY username")

    def get(self, username: str) -> dict | None:
        r = self.db.query("SELECT * FROM users WHERE username = %s", (username,))
        return r[0] if r else None

    def count_admins(self) -> int:
        return self.db.query("SELECT count(*) AS n FROM users WHERE role = 'admin' AND enabled")[0]["n"]

    def any(self) -> bool:
        return bool(self.db.query("SELECT 1 FROM users LIMIT 1"))

    def create(self, username: str, password: str, role: str) -> None:
        username = (username or "").strip()
        if not USERNAME_RE.match(username):
            raise AuthError("Benutzername: 2–64 Zeichen, Buchstaben, Ziffern und . _ @ -")
        if role not in ROLES:
            raise AuthError("unbekannte Rolle")
        check_new_password(password)
        if self.get(username):
            raise AuthError(f"Benutzer {username} gibt es schon")
        self.db.execute("INSERT INTO users (username, password_hash, role) VALUES (%s, %s, %s)",
                        (username, hash_password(password), role))

    def update(self, username: str, role: str | None = None, enabled: bool | None = None) -> None:
        u = self.get(username)
        if u is None:
            raise AuthError("unbekannter Benutzer")
        new_role = role if role is not None else u["role"]
        new_enabled = enabled if enabled is not None else u["enabled"]
        if new_role not in ROLES:
            raise AuthError("unbekannte Rolle")
        if u["role"] == "admin" and u["enabled"] and (new_role != "admin" or not new_enabled) \
                and self.count_admins() <= 1:
            raise AuthError("Der letzte Admin kann nicht herabgestuft oder gesperrt werden")
        self.db.execute("UPDATE users SET role = %s, enabled = %s WHERE username = %s",
                        (new_role, new_enabled, username))

    def set_password(self, username: str, password: str) -> None:
        check_new_password(password)
        if self.get(username) is None:
            raise AuthError("unbekannter Benutzer")
        self.db.execute("UPDATE users SET password_hash = %s, failed = 0, locked_until = NULL WHERE username = %s",
                        (hash_password(password), username))

    def delete(self, username: str) -> None:
        u = self.get(username)
        if u is None:
            return
        if u["role"] == "admin" and u["enabled"] and self.count_admins() <= 1:
            raise AuthError("Der letzte Admin kann nicht gelöscht werden")
        self.db.execute("DELETE FROM users WHERE username = %s", (username,))

    def authenticate(self, username: str, password: str) -> dict:
        """Returns the user or raises AuthError with a message for the login page."""
        u = self.get((username or "").strip())
        now = dt.datetime.now(dt.timezone.utc)
        if u is None or not u["enabled"]:
            check_password(password, hash_password("x"))          # same time as a real check
            raise AuthError("Benutzername oder Passwort falsch")
        if u["locked_until"] and u["locked_until"] > now:
            raise AuthError("Zu viele Fehlversuche – bitte in einigen Minuten noch einmal")
        if not check_password(password, u["password_hash"]):
            fails = (u["failed"] or 0) + 1
            locked = now + dt.timedelta(seconds=LOCK_S) if fails >= MAX_FAILS else None
            self.db.execute("UPDATE users SET failed = %s, locked_until = %s WHERE id = %s",
                            (0 if locked else fails, locked, u["id"]))
            raise AuthError("Benutzername oder Passwort falsch")
        self.db.execute("UPDATE users SET failed = 0, locked_until = NULL, last_login = now() WHERE id = %s",
                        (u["id"],))
        return u


# ----------------------------------------------------------------------------- session cookie
def _secret(store) -> bytes:
    s = store.get_setting("session_secret")
    if not s:
        s = secrets.token_hex(32)
        store.set_setting("session_secret", s)
        s = store.get_setting("session_secret")        # another worker may have won the race
    return s.encode()


def _fingerprint(user: dict) -> str:
    return hashlib.sha256((user["password_hash"] or "").encode()).hexdigest()[:12]


def make_cookie(store, user: dict, now: float | None = None) -> str:
    exp = int((now or time.time()) + LIFETIME_S)
    payload = f"{user['username']}|{exp}|{_fingerprint(user)}"
    sig = hmac.new(_secret(store), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}|{sig}".encode()).decode()


def read_cookie(store, users: Users, value: str | None, now: float | None = None) -> dict | None:
    if not value:
        return None
    try:
        username, exp, fp, sig = base64.urlsafe_b64decode(value.encode()).decode().split("|")
    except (ValueError, UnicodeDecodeError):
        return None
    payload = f"{username}|{exp}|{fp}"
    good = hmac.new(_secret(store), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, sig) or int(exp) < (now or time.time()):
        return None
    u = users.get(username)
    if u is None or not u["enabled"] or _fingerprint(u) != fp:
        return None
    return u


# ----------------------------------------------------------------------------- audit log
def audit(db: Database, username: str | None, action: str, detail: str = "") -> None:
    db.execute("INSERT INTO audit_log (username, action, detail) VALUES (%s, %s, %s)",
               (username or "-", action[:200], (detail or "")[:500]))


def recent_audit(db: Database, limit: int = 200) -> list[dict]:
    return db.query("SELECT * FROM audit_log ORDER BY time DESC LIMIT %s", (limit,))


ACTIONS = [  # (method, path regex, German description) for the audit log
    (r"/admin/login", "Anmeldung"), (r"/admin/logout", "Abmeldung"),
    (r"/admin/sites/new", "Standort angelegt"), (r"/admin/sites/[^/]+/delete", "Standort gelöscht"),
    (r"/admin/sites/[^/]+/token", "neuer Probe-Token"), (r"/admin/sites/[^/]+/testcall", "Testdurchlauf ausgelöst"),
    (r"/admin/sites/[^/]+/wireguard/reset", "Tunnel zurückgesetzt"),
    (r"/admin/sites/[^/]+/lines/new", "Leitung angelegt"), (r"/admin/sites/[^/]+", "Standort geändert"),
    (r"/admin/lines/\d+/delete", "Leitung gelöscht"), (r"/admin/lines/\d+", "Leitung geändert"),
    (r"/admin/alerting/smtp", "Mailserver geändert"), (r"/admin/alerting/test", "Testmail gesendet"),
    (r"/admin/alerting", "Alarmierung geändert"), (r"/admin/maintenance/new", "Wartungsfenster eingetragen"),
    (r"/admin/maintenance/\d+/end", "Wartungsfenster beendet"),
    (r"/admin/maintenance/\d+/delete", "Wartungsfenster gelöscht"),
    (r"/admin/termination", "Terminierung geändert"), (r"/admin/schedule", "Prüfplan geändert"),
    (r"/admin/users/new", "Benutzer angelegt"), (r"/admin/users/[^/]+/delete", "Benutzer gelöscht"),
    (r"/admin/users/[^/]+/password", "Passwort eines Benutzers gesetzt"),
    (r"/admin/users/[^/]+", "Benutzer geändert"), (r"/admin/account", "eigenes Passwort geändert"),
]
_ACTIONS = [(re.compile(f"^{p}$"), d) for p, d in ACTIONS]


def describe(path: str) -> str:
    for rx, d in _ACTIONS:
        if rx.match(path):
            return d
    return "Änderung"

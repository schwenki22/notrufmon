"""Users on the command line - for the first admin and when every admin is locked out.

  docker compose exec app python -m notrufmon.server.users create-admin NAME
  docker compose exec app python -m notrufmon.server.users reset-password NAME
  docker compose exec app python -m notrufmon.server.users list

The password is asked for interactively (or read from stdin with --password-stdin),
never taken from the command line, so it does not end up in the shell history.
"""
from __future__ import annotations

import argparse
import getpass
import sys

from . import auth
from .config import Config
from .db import Database


def _password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\n")
    pw = getpass.getpass("Passwort: ")
    if pw != getpass.getpass("Passwort wiederholen: "):
        raise auth.AuthError("Die beiden Passwörter sind nicht gleich")
    return pw


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="notrufmon.server.users")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("create-admin", "reset-password"):
        s = sub.add_parser(name)
        s.add_argument("username")
        s.add_argument("--password-stdin", action="store_true")
    sub.add_parser("list")
    a = p.parse_args(argv)
    db = Database(Config.load().dsn)
    db.ensure_schema()
    users = auth.Users(db)
    try:
        if a.cmd == "list":
            for u in users.list():
                print(f"{u['username']:24} {auth.ROLE_LABELS[u['role']]:9} {'aktiv' if u['enabled'] else 'gesperrt'}")
            return 0
        pw = _password(a.password_stdin)
        if a.cmd == "create-admin":
            users.create(a.username, pw, "admin")
            auth.audit(db, "kommandozeile", "Benutzer angelegt", f"{a.username} (Admin)")
            print(f"Admin {a.username} angelegt – jetzt in der Weboberfläche anmelden.")
        else:
            if users.get(a.username) is None:
                raise auth.AuthError(f"Benutzer {a.username} gibt es nicht")
            users.set_password(a.username, pw)
            users.update(a.username, enabled=True)
            auth.audit(db, "kommandozeile", "Passwort eines Benutzers gesetzt", a.username)
            print(f"Neues Passwort für {a.username} gesetzt, Benutzer entsperrt.")
    except auth.AuthError as e:
        print(f"Fehler: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

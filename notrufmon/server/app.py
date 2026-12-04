"""Central server: probe API, termination of the redirected calls, web UI - one process.

The termination (SIP trunk) and the registry of open tests live in the same asyncio
process as the HTTP API, so announcing a test and matching its call need no shared
state outside memory. Results are written to PostgreSQL. Run with ONE worker:

  uvicorn notrufmon.server.app:app --host 127.0.0.1 --port 8080 --proxy-headers

Probe API (Authorization: Bearer <token>):
  GET  /api/v1/probe/config    lines, accounts, schedule
  GET  /api/v1/probe/poll      {config_version, testcall}
  POST /api/v1/probe/announce  {line_id}            -> {test_id, window_s}
  POST /api/v1/probe/report    {test_id, result}    -> {result}
  POST /api/v1/probe/health    {version, uptime_s, lines: [...]}
  POST /api/v1/probe/wireguard {public_key}         -> tunnel address, server key, endpoint
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time

from urllib.parse import quote

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import __version__
from . import auth
from .config import Config
from .db import Database
from .registry import Registry
from .store import Store
from .terminator import Terminator

log = logging.getLogger("notrufmon.app")
SWEEP_S = 5.0
_state: dict = {}


def cfg() -> Config:
    if "cfg" not in _state:
        _state["cfg"] = Config.load()
    return _state["cfg"]


def db() -> Database:
    if "db" not in _state:
        _state["db"] = Database(cfg().dsn)
        _state["db"].ensure_schema()
    return _state["db"]


def store() -> Store:
    if "store" not in _state:
        _state["store"] = Store(db(), cfg().country_code)
    return _state["store"]


def users() -> auth.Users:
    if "users" not in _state:
        _state["users"] = auth.Users(db())
    return _state["users"]


def session_user(cookie: str | None) -> dict | None:
    return auth.read_cookie(store(), users(), cookie)


def registry() -> Registry:
    return _state["registry"]


def _measurement_fault(t: dict) -> None:
    """A test whose call could not arrive because the termination was not registered is a fault of
    the measurement ("Probe gestört"), not an outage of the 112."""
    from .results import TERMREG_REASON, _r
    term = _state.get("terminator")
    r = t.get("result") or {}
    if term is None or r.get("result") not in ("not_delivered", "misrouted"):
        return
    if term.registration_down_during(t["announced_at"], t.get("finished_at") or time.time()):
        st = term.reg_state
        why = f"{st.get('code') or ''} {st.get('reason') or ''}".strip() or "keine Antwort"
        t["result"] = _r("probe_error", f"{TERMREG_REASON} ({why}); "
                                        f"eigentlich: {r.get('label')} {r.get('reason') or ''}".strip())


def _save_result(t: dict) -> None:
    try:
        _measurement_fault(t)
        store().save_test(t, t.get("site_id") or "", t.get("line"))
        r = t["result"]
        lvl = logging.INFO if r["result"] == "ok" else logging.WARNING
        log.log(lvl, "test %s line %s: %s %s", t["id"], t["line_id"], r["label"], r["reason"])
    except Exception:
        log.exception("could not store test %s", t.get("id"))


def _save_call(rec: dict) -> None:
    try:
        store().save_call_in(rec)
    except Exception:
        log.exception("could not store incoming call")


def _save_registration(st: dict) -> None:
    try:
        store().set_setting("term_registration", json.dumps(st))
    except Exception:
        log.exception("could not store the registration state")


TERM_KEYS = ("term_reg_enabled", "term_reg_username", "term_reg_domain", "term_reg_proxy", "term_reg_port",
             "term_reg_auth_username", "term_reg_password", "term_reg_expires")


def term_register_config() -> dict | None:
    """Registration of the termination: web UI (Terminierung) if set there, else config.yaml."""
    s = store()
    v = {k: s.get_setting(k) for k in TERM_KEYS}
    if v["term_reg_enabled"] is None:                  # never saved in the web UI
        return cfg().termination["register"]
    if v["term_reg_enabled"] != "1":
        return None
    return {"username": v["term_reg_username"] or "", "domain": v["term_reg_domain"] or "",
            "proxy": v["term_reg_proxy"] or None, "port": int(v["term_reg_port"] or 5060),
            "auth_username": v["term_reg_auth_username"] or None, "password": v["term_reg_password"] or "",
            "expires": int(v["term_reg_expires"] or 300)}


def _in_thread(fn):
    """Registry callbacks run inside the event loop: hand the DB write to a thread."""
    def run(arg):
        asyncio.get_running_loop().run_in_executor(None, fn, arg)
    return run


async def _sweeper() -> None:
    while True:
        await asyncio.sleep(SWEEP_S)
        try:
            registry().sweep()
        except Exception:
            log.exception("sweep failed")


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    logging.basicConfig(level=os.environ.get("NOTRUFMON_LOGLEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    c = cfg()
    await run_in_threadpool(store)
    if c.grafana_db_password:
        try:                                       # Grafana is secondary: never block the 112 tests
            await run_in_threadpool(db().ensure_grafana_role, c.grafana_db_password)
            log.info("read-only database login for Grafana is up to date")
        except Exception as e:
            log.error("could not set up the database login for Grafana: %s", e)
    sch, term = c.schedule, c.termination
    _state["registry"] = Registry(c.country_code, float(sch["window_s"]), float(sch["grace_s"]),
                                  on_result=_in_thread(_save_result), on_call=_in_thread(_save_call))
    t = Terminator(registry(), int(term["listen_port"]), term["allowed_sources"], term["peer"],
                   term["local_ip"], term["public_ip"], int(term["rtp_port_min"]), int(term["rtp_port_max"]),
                   float(term["answer_delay_s"]), float(term["max_call_s"]),
                   register=await run_in_threadpool(term_register_config),
                   on_registration=_in_thread(_save_registration))
    await t.start()
    _state["terminator"] = t
    sweeper = asyncio.ensure_future(_sweeper())
    log.info("notrufmon %s ready: termination on UDP %s", __version__, t.port)
    try:
        yield
    finally:
        sweeper.cancel()
        await t.close()


app = FastAPI(title="notrufmon", version=__version__, docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=lifespan)


def _site(authorization: str | None) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token")
    s = store().by_token(authorization[7:].strip())
    if s is None:
        raise HTTPException(403, "unknown token")
    return s


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "invalid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "expected an object")
    return body


@app.middleware("http")
async def admin_auth(request: Request, call_next):
    """Login and role check for every /admin request (rules: auth.RULES); audit log of changes."""
    path = request.url.path
    if not path.startswith("/admin"):
        return await call_next(request)
    role = auth.required_role(request.method, path)
    user = await run_in_threadpool(session_user, request.cookies.get(auth.COOKIE))
    token = auth.current_user.set(user)
    try:
        if not auth.allowed(user, role):
            if user is None:
                if request.method == "GET":
                    target = path + (f"?{request.url.query}" if request.url.query else "")
                    return RedirectResponse(f"/admin/login?next={quote(target)}", status_code=303)
                return HTMLResponse("Bitte zuerst anmelden: <a href=\"/admin/login\">Anmeldung</a>", status_code=401)
            from .admin import forbidden
            return forbidden()
        resp = await call_next(request)
        if request.method == "POST" and user and resp.status_code < 400 and path not in ("/admin/login",):
            asyncio.get_running_loop().run_in_executor(None, auth.audit, db(), user["username"],
                                                       auth.describe(path), path)
        return resp
    finally:
        auth.current_user.reset(token)


@app.get("/auth/grafana")
def grafana_auth(request: Request):
    """Asked by Caddy (forward_auth) before every Grafana request: who is logged in, which
    Grafana role. Not logged in: off to the login page, back to Grafana afterwards."""
    u = session_user(request.cookies.get(auth.COOKIE))
    if u is None:
        nxt = request.headers.get("x-forwarded-uri") or "/grafana/"
        return RedirectResponse(f"/admin/login?next={quote(nxt)}", status_code=302)
    return Response(status_code=200, headers={"X-WEBAUTH-USER": u["username"],
                                              "X-WEBAUTH-ROLE": auth.GRAFANA_ROLE[u["role"]]})


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "version": __version__}


@app.get("/api/v1/probe/config")
def probe_config(authorization: str | None = Header(default=None)) -> dict:
    return store().probe_config(_site(authorization), store().schedule(cfg().schedule))


@app.get("/api/v1/probe/poll")
def probe_poll(authorization: str | None = Header(default=None)) -> dict:
    s = _site(authorization)
    tc = s.get("testcall_at")
    version = store().config_version(s, store().schedule(cfg().schedule))
    return {"config_version": version, "testcall": tc.isoformat() if tc else None}


@app.post("/api/v1/probe/announce")
async def probe_announce(request: Request, authorization: str | None = Header(default=None)) -> dict:
    site = await run_in_threadpool(_site, authorization)
    body = await _json(request)
    try:
        lid = int(body.get("line_id"))
    except (TypeError, ValueError):
        raise HTTPException(400, "line_id missing") from None
    line = await run_in_threadpool(store().line, lid)
    if line is None or line["site_id"] != site["id"] or not line["enabled"] or not site["enabled"]:
        raise HTTPException(404, "line not found or disabled")
    t = registry().announce({"id": line["id"], "cli": line["cli"], "site_id": site["id"], "label": line["label"],
                             "kind": line["kind"], "network": line["network"], "target": line["target"]})
    return {"test_id": t["id"], "window_s": registry().window_s}


@app.post("/api/v1/probe/report")
async def probe_report(request: Request, authorization: str | None = Header(default=None)) -> dict:
    site = await run_in_threadpool(_site, authorization)
    body = await _json(request)
    tid, result = body.get("test_id"), body.get("result")
    t = registry().open.get(str(tid))
    if t is None or t.get("site_id") != site["id"] or not isinstance(result, dict):
        raise HTTPException(404, "unknown or finished test")
    done = registry().probe_report(t["id"], result)
    return {"result": done["result"] if done else None}


@app.post("/api/v1/probe/health")
async def probe_health(request: Request, authorization: str | None = Header(default=None)) -> dict:
    site = await run_in_threadpool(_site, authorization)
    body = await _json(request)
    await run_in_threadpool(store().save_health, site["id"], _client_ip(request), body)
    return {"ok": True}


@app.post("/api/v1/probe/wireguard")
async def probe_wireguard(request: Request, authorization: str | None = Header(default=None)) -> dict:
    """Enrol the probe's remote-maintenance tunnel. Only the server's tunnel address is routed
    through it (allowed_ips), so the test calls keep using the site's normal network path."""
    import ipaddress
    from .store import ValidationError
    site = await run_in_threadpool(_site, authorization)
    wg = cfg().wireguard
    if not wg["enabled"]:
        raise HTTPException(503, "wireguard is not configured on the server (wireguard.endpoint)")
    server_pub = await run_in_threadpool(store().get_setting, "wg_server_public_key")
    if not server_pub:
        raise HTTPException(503, "wireguard service on the server has not started yet")
    body = await _json(request)
    try:
        addr = await run_in_threadpool(store().wg_enroll, site["id"], str(body.get("public_key") or ""),
                                       wg["network"])
    except ValidationError as e:
        raise HTTPException(400, str(e)) from None
    server_addr = str(next(ipaddress.ip_network(wg["network"], strict=False).hosts()))
    log.info("wireguard: %s enrolled as %s", site["id"], addr)
    return {"address": f"{addr}/32", "server_public_key": server_pub, "endpoint": wg["endpoint"],
            "allowed_ips": f"{server_addr}/32", "server_address": server_addr, "keepalive": 25}


from .admin import router as admin_router  # noqa: E402

app.include_router(admin_router)

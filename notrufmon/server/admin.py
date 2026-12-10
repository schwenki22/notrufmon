"""Web UI: sites (probes), their lines, test results, settings, users.

Login and role check happen in the app middleware (auth.RULES) before any route here
runs. All state-changing requests are POSTs whose Origin/Referer must match the host."""
from __future__ import annotations

import datetime as dt
import logging
import pathlib
from urllib.parse import quote, urlencode, urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .. import __version__
from . import auth
from .results import CLASSES
from .store import LINE_FIELDS, SITE_FIELDS, ValidationError

log = logging.getLogger("notrufmon.admin")
router = APIRouter(prefix="/admin")
_env = Environment(loader=FileSystemLoader(pathlib.Path(__file__).with_name("templates")),
                   autoescape=select_autoescape(["html"]))
RES_CSS = {"ok": "res-ok", "probe_error": "res-warn"}


def _app():
    from . import app  # late import (app imports this module)
    return app


def local_tz():
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(_app().cfg().web.get("timezone") or "Europe/Luxembourg")
    except Exception:
        return dt.timezone.utc


def _lt(ts, fmt: str = "%d.%m. %H:%M") -> str:
    return ts.astimezone(local_tz()).strftime(fmt) if ts else ""


_env.filters["lt"] = _lt
_env.globals["CLASSES"] = CLASSES
_env.globals["res_css"] = lambda r: RES_CSS.get(r, "res-bad")
_env.globals["pct_css"] = lambda v: "muted" if v is None else ("ok" if v >= 99.9 else ("warn" if v >= 99 else "bad"))


def _render(name: str, status_code: int = 200, **ctx) -> HTMLResponse:
    user = auth.current_user.get()
    ctx.setdefault("version", __version__)
    ctx.setdefault("tzname", _app().cfg().web.get("timezone") or "Europe/Luxembourg")
    ctx.setdefault("user", user)
    ctx.setdefault("can", lambda role: auth.allowed(user, role))
    ctx.setdefault("ROLE_LABELS", auth.ROLE_LABELS)
    return HTMLResponse(_env.get_template(name).render(**ctx), status_code=status_code)


def forbidden() -> HTMLResponse:
    return _render("forbidden.html", status_code=403)


def _check_origin(request: Request) -> None:
    host = request.headers.get("host", "")
    src = request.headers.get("origin") or request.headers.get("referer")
    if not src or urlparse(src).netloc != host:
        raise HTTPException(403, "Ungültige Herkunft der Anfrage (Origin/Referer)")


def _redirect(path: str, msg: str = "", err: str = "") -> RedirectResponse:
    q = f"?msg={quote(msg)}" if msg else (f"?err={quote(err)}" if err else "")
    return RedirectResponse(f"/admin{path}{q}", status_code=303)


def _server_url(request: Request) -> str:
    url = _app().cfg().web.get("public_url")
    return url.rstrip("/") if url else f"https://{request.headers.get('host', 'notruf.example.net')}"


def _age(ts) -> tuple[str, bool]:
    if not ts:
        return "nie", False
    s = int((dt.datetime.now(dt.timezone.utc) - ts).total_seconds())
    txt = f"vor {s} s" if s < 120 else f"vor {s // 60} min" if s < 7200 else f"vor {s // 3600} h"
    return txt, s < 180


def _overview(sid: str) -> dict:
    s = _app().store()
    h = s.last_health(sid)
    seen, online = _age(h["time"] if h else None)
    hl = {x.get("id"): x for x in ((h or {}).get("lines") or []) if isinstance(x, dict)}
    lines = [{"l": ln, "last": s.last_test(ln["id"]), "av": s.availability(ln["id"]),
              "gsm": (hl.get(ln["id"]) or {}).get("gsm")} for ln in s.lines(sid)]
    return {"health": h, "seen": seen, "online": online, "lines": lines, "wg": _wg_info(s.site(sid) or {})}


def _wg_info(site: dict) -> dict:
    hs = site.get("wg_last_handshake")
    age, _ = _age(hs) if hs else ("nie", False)
    # WireGuard renews the handshake every 2 minutes while there is traffic (keepalive 25 s)
    up = bool(hs and (dt.datetime.now(dt.timezone.utc) - hs).total_seconds() < 180)
    return {"enabled": _app().cfg().wireguard["enabled"], "address": site.get("wg_address"), "up": up,
            "handshake": age if hs else None, "endpoint": site.get("wg_endpoint")}


# ----------------------------------------------------------------------------- pages
@router.get("", include_in_schema=False)
def admin_root() -> RedirectResponse:
    return RedirectResponse("/admin/", status_code=307)


@router.get("/", response_class=HTMLResponse)
async def index(msg: str = "", err: str = "") -> HTMLResponse:
    def load():
        from .alerter import active_alerts
        return [{"site": x, **_overview(x["id"])} for x in _app().store().sites()], active_alerts(_app().db())
    items, alarms = await run_in_threadpool(load)
    term = _app()._state.get("terminator")
    reg = dict(term.reg_state) if term is not None and term.reg_state["configured"] else None
    if reg:
        reg["since_txt"] = _age(dt.datetime.fromtimestamp(reg["since"], dt.timezone.utc))[0]
    return _render("index.html", items=items, alarms=alarms, reg=reg, msg=msg, err=err)


@router.get("/sites/new", response_class=HTMLResponse)
def site_new(err: str = "") -> HTMLResponse:
    return _render("site_new.html", row={}, err=err)


@router.post("/sites/new", response_class=HTMLResponse)
async def site_create(request: Request) -> HTMLResponse:
    _check_origin(request)
    form = dict(await request.form())
    sid = form.pop("id", "").strip().lower()
    try:
        token = await run_in_threadpool(_app().store().create_site, sid, {k: form.get(k) for k in SITE_FIELDS
                                                                         if k in form} | {"enabled": "1"})
    except ValidationError as e:
        return _render("site_new.html", row={**form, "id": sid}, err=str(e))
    log.info("admin: site %s created", sid)
    return _render("token.html", sid=sid, token=token, server=_server_url(request), created=True)


@router.get("/sites/{sid}", response_class=HTMLResponse)
async def site_detail(sid: str, msg: str = "", err: str = "") -> HTMLResponse:
    s = _app().store()
    site = await run_in_threadpool(s.site, sid)
    if site is None:
        raise HTTPException(404, "Standort nicht gefunden")
    ov = await run_in_threadpool(_overview, sid)
    tests = await run_in_threadpool(s.recent_tests, sid, 30)
    return _render("site.html", site=site, ov=ov, tests=tests, line={"target": "112", "sip_port": 5060,
                   "kind": "mobile", "register": True, "enabled": True}, msg=msg, err=err)


@router.post("/sites/{sid}")
async def site_update(request: Request, sid: str):
    _check_origin(request)
    form = dict(await request.form())
    try:
        await run_in_threadpool(_app().store().update_site, sid, {k: form[k] for k in SITE_FIELDS if k in form})
    except ValidationError as e:
        return _redirect(f"/sites/{sid}", err=str(e))
    return _redirect(f"/sites/{sid}", msg="Gespeichert.")


@router.post("/sites/{sid}/token", response_class=HTMLResponse)
async def site_token(request: Request, sid: str) -> HTMLResponse:
    _check_origin(request)
    token = await run_in_threadpool(_app().store().new_token, sid)
    log.info("admin: new token for %s", sid)
    return _render("token.html", sid=sid, token=token, server=_server_url(request), created=False)


@router.post("/sites/{sid}/testcall")
async def site_testcall(request: Request, sid: str):
    _check_origin(request)
    await run_in_threadpool(_app().store().request_testcall, sid)
    return _redirect(f"/sites/{sid}", msg="Testdurchlauf angefordert – die Probe beginnt innerhalb von etwa 20 s.")


@router.post("/sites/{sid}/wireguard/reset")
async def site_wg_reset(request: Request, sid: str):
    _check_origin(request)
    await run_in_threadpool(_app().store().wg_reset, sid)
    log.info("admin: wireguard of %s reset", sid)
    return _redirect(f"/sites/{sid}", msg="Tunnel zurückgesetzt – auf der Probe "
                     "im Ordner des Installationspakets „sudo ./install.sh --wireguard-renew“ ausführen.")


@router.post("/sites/{sid}/delete")
async def site_delete(request: Request, sid: str):
    _check_origin(request)
    if str((await request.form()).get("confirm", "")).strip() != sid:
        return _redirect(f"/sites/{sid}", err="Zum Löschen die Standort-ID exakt eintippen.")
    await run_in_threadpool(_app().store().delete_site, sid)
    log.info("admin: site %s deleted", sid)
    return _redirect("/", msg=f"Standort {sid} gelöscht. Testergebnisse bleiben erhalten.")


@router.post("/sites/{sid}/lines/new")
async def line_create(request: Request, sid: str):
    _check_origin(request)
    form = dict(await request.form())
    data = {k: form.get(k, "") for k in LINE_FIELDS if k != "position"}
    data["enabled"] = form.get("enabled", "0")
    data["register"] = form.get("register", "0")
    try:
        await run_in_threadpool(_app().store().add_line, sid, data)
    except ValidationError as e:
        return _redirect(f"/sites/{sid}", err=str(e))
    return _redirect(f"/sites/{sid}", msg="Leitung angelegt.")


@router.get("/lines/{lid}", response_class=HTMLResponse)
async def line_edit(lid: int, err: str = "") -> HTMLResponse:
    line = await run_in_threadpool(_app().store().line, lid)
    if line is None:
        raise HTTPException(404, "Leitung nicht gefunden")
    return _render("line.html", line=line, err=err)


@router.post("/lines/{lid}")
async def line_update(request: Request, lid: int):
    _check_origin(request)
    form = dict(await request.form())
    s = _app().store()
    line = await run_in_threadpool(s.line, lid)
    if line is None:
        raise HTTPException(404, "Leitung nicht gefunden")
    data = {k: form.get(k, "") for k in LINE_FIELDS if k != "position"}
    data["enabled"] = form.get("enabled", "0")
    data["register"] = form.get("register", "0")
    try:
        await run_in_threadpool(s.update_line, lid, data)
    except ValidationError as e:
        return _redirect(f"/lines/{lid}", err=str(e))
    return _redirect(f"/sites/{line['site_id']}", msg="Leitung gespeichert.")


@router.post("/lines/{lid}/delete")
async def line_delete(request: Request, lid: int):
    _check_origin(request)
    s = _app().store()
    line = await run_in_threadpool(s.line, lid)
    if line is None:
        raise HTTPException(404, "Leitung nicht gefunden")
    await run_in_threadpool(s.delete_line, lid)
    return _redirect(f"/sites/{line['site_id']}", msg="Leitung gelöscht.")


@router.get("/tests", response_class=HTMLResponse)
async def tests_page() -> HTMLResponse:
    s = _app().store()
    tests = await run_in_threadpool(s.recent_tests, None, 200)
    unmatched = await run_in_threadpool(s.unmatched_calls, 30)
    return _render("tests.html", tests=tests, unmatched=unmatched)


# ----------------------------------------------------------------------------- alerting & maintenance
def _parse_local(value: str) -> dt.datetime:
    """'2026-11-25T08:00' (datetime-local, local time) -> aware UTC datetime."""
    try:
        naive = dt.datetime.fromisoformat((value or "").strip().replace(" ", "T"))
    except ValueError:
        raise ValueError(f"ungültige Zeitangabe: {value!r}") from None
    if naive.tzinfo is None:
        naive = naive.replace(tzinfo=local_tz())
    return naive.astimezone(dt.timezone.utc)


def _alerting_ctx() -> dict:
    from . import alerter
    db, s = _app().db(), _app().store()
    now = dt.datetime.now(dt.timezone.utc)
    sites = s.sites()
    smtp = alerter.smtp_settings(_app().cfg(), s)
    return {"settings": alerter.load_settings(s), "meta": alerter.SETTINGS, "smtp": smtp,
            "smtp_form": {k: s.get_setting(k) or "" for k in alerter.SMTP_KEYS if k != "smtp_password"},
            "smtp_pw_set": bool(s.get_setting("smtp_password")), "smtp_ready": alerter.smtp_ready(smtp),
            "active": alerter.active_alerts(db), "log": alerter.recent_log(db, 40),
            "windows": alerter.windows(db, include_past=True, limit=30), "now": now,
            "networks": s.networks(), "sites": sites, "names": {x["id"]: x["name"] for x in sites},
            "stale_auto": round(3 * float(s.schedule(_app().cfg().schedule)["interval_s"]) / 60),
            "avail_effect": alerter.availability_effect(
                {r["network"]: r["n"] for r in db.query(
                    "SELECT l.network, count(*) AS n FROM lines l JOIN sites x ON x.id = l.site_id "
                    "WHERE l.enabled AND x.enabled AND l.network <> '' GROUP BY l.network")},
                float(alerter.load_settings(s)["alert_avail_hours"]), float(s.schedule(_app().cfg().schedule)["interval_s"])),
            "default_start": now.astimezone(local_tz()).strftime("%Y-%m-%dT%H:%M"),
            "default_end": (now + dt.timedelta(hours=2)).astimezone(local_tz()).strftime("%Y-%m-%dT%H:%M")}


@router.get("/alerting", response_class=HTMLResponse)
async def alerting_page(msg: str = "", err: str = "") -> HTMLResponse:
    ctx = await run_in_threadpool(_alerting_ctx)
    return _render("alerting.html", msg=msg, err=err, **ctx)


async def _save_settings(values: dict) -> None:
    def save():
        for k, v in values.items():
            _app().store().set_setting(k, v)
    await run_in_threadpool(save)


@router.post("/alerting")
async def alerting_save(request: Request):
    from . import alerter
    _check_origin(request)
    try:
        values = alerter.parse_settings(dict(await request.form()))
    except ValueError as e:
        return _redirect("/alerting", err=str(e))
    await _save_settings(values)
    log.info("admin: alerting settings saved")
    return _redirect("/alerting", msg="Einstellungen gespeichert.")


@router.post("/alerting/smtp")
async def alerting_smtp(request: Request):
    from . import alerter
    _check_origin(request)
    try:
        values = alerter.parse_smtp(dict(await request.form()))
    except ValueError as e:
        return _redirect("/alerting", err=str(e))
    await _save_settings(values)
    log.info("admin: mail server settings saved (%s)", values.get("smtp_host") or "cleared")
    return _redirect("/alerting", msg="Mailserver gespeichert – jetzt „Testmail senden“."
                     if values.get("smtp_host") else "Mailserver entfernt.")


@router.post("/alerting/test")
async def alerting_test(request: Request):
    from . import alerter
    _check_origin(request)
    s = await run_in_threadpool(alerter.load_settings, _app().store())
    to = alerter.recipients(s["alert_to"])
    if not to:
        return _redirect("/alerting", err="Keine Empfänger eingetragen.")
    body = ("Testmail von notrufmon (Verfügbarkeitsüberwachung Notruf 112).\n\n"
            "Wenn diese Nachricht ankommt, funktioniert der Versand. Alarme kommen erst nach den eingestellten "
            "Schwellwerten (Weboberfläche → Alarmierung).\n")
    try:
        smtp = await run_in_threadpool(alerter.smtp_settings, _app().cfg(), _app().store())
        await run_in_threadpool(alerter.send_mail, smtp, to, f"{alerter.PREFIX} Testmail", body)
    except Exception as e:
        log.warning("admin: test mail failed: %s", e)
        return _redirect("/alerting", err=f"Versand fehlgeschlagen: {e}")
    log.info("admin: test mail sent to %s", ", ".join(to))
    return _redirect("/alerting", msg=f"Testmail an {', '.join(to)} gesendet.")


@router.post("/maintenance/new")
async def maintenance_new(request: Request):
    from . import alerter
    _check_origin(request)
    form = dict(await request.form())
    try:
        start, end = _parse_local(form.get("start")), _parse_local(form.get("end"))
        await run_in_threadpool(alerter.add_window, _app().db(), start, end, form.get("site_id") or None,
                                form.get("network") or None, form.get("note") or "")
    except ValueError as e:
        return _redirect("/alerting", err=str(e))
    log.info("admin: maintenance window %s - %s (%s/%s)", start, end, form.get("site_id"), form.get("network"))
    return _redirect("/alerting", msg="Wartungsfenster eingetragen.")


@router.post("/maintenance/{wid}/end")
async def maintenance_end(request: Request, wid: int):
    from . import alerter
    _check_origin(request)
    await run_in_threadpool(alerter.end_window, _app().db(), wid)
    return _redirect("/alerting", msg="Wartungsfenster beendet.")


@router.post("/maintenance/{wid}/delete")
async def maintenance_delete(request: Request, wid: int):
    from . import alerter
    _check_origin(request)
    await run_in_threadpool(alerter.delete_window, _app().db(), wid)
    return _redirect("/alerting", msg="Wartungsfenster gelöscht.")


# ----------------------------------------------------------------------------- reports
def _report_args(first: str, last: str, preset: str, site: str, network: str, service: str = ""):
    from . import reports
    tz = local_tz()
    today = dt.datetime.now(tz).date()
    if first or last:
        try:
            p = reports.Period.days(dt.date.fromisoformat(first or last), dt.date.fromisoformat(last or first), tz)
        except ValueError as e:
            raise HTTPException(400, str(e) if "Ende" in str(e) or "400" in str(e) else "ungültiges Datum") from None
    elif preset == "this_month":
        p = reports.Period.days(today.replace(day=1), today, tz)
        p.label = f"{reports.MONTHS[today.month - 1]} {today.year} (bis heute)"
    elif preset == "7d":
        p = reports.Period.days(today - dt.timedelta(days=6), today, tz)
    else:                                          # default: the last full month
        p = reports.Period.month(*reports.previous_month(dt.datetime.now(tz)), tz)
    from .reports import SERVICE_CHOICES
    if service and service not in SERVICE_CHOICES:
        raise HTTPException(400, "unbekannte Notrufnummer")
    return p, (site or None), (network or None), (service or None)


def _fail_tests() -> int:
    from .alerter import load_settings
    try:
        return int(float(load_settings(_app().store())["alert_fail_tests"]))
    except Exception:
        return 2


@router.get("/reports", response_class=HTMLResponse)
async def reports_page(first: str = "", last: str = "", preset: str = "", site: str = "",
                       network: str = "", service: str = "") -> HTMLResponse:
    from . import reports
    from .results import service_short
    p, site_v, net_v, svc_v = _report_args(first, last, preset, site, network, service)

    def load():
        s = _app().store()
        return reports.build(_app().db(), p, site_v, net_v, _fail_tests(), service=svc_v), s.sites(), s.networks()
    rep, sites, networks = await run_in_threadpool(load)
    q = urlencode({"first": p.start.date().isoformat(),
                   "last": (p.end - dt.timedelta(seconds=1)).astimezone(local_tz()).date().isoformat(),
                   "site": site_v or "", "network": net_v or "", "service": svc_v or ""})
    return _render("report.html", rep=rep, sites=sites, networks=networks, q=q, sel_site=site_v or "",
                   sel_net=net_v or "", sel_svc=svc_v or "", services=reports.SERVICE_CHOICES,
                   svc=service_short, title=reports.service_label(svc_v), fmt_pct=reports._fmt_pct,
                   dur=reports.duration_text,
                   fail_classes=reports.FAIL_CLASSES, last_day=(p.end - dt.timedelta(seconds=1)).date())


@router.get("/reports/pdf")
async def reports_pdf(first: str = "", last: str = "", preset: str = "", site: str = "", network: str = "",
                      service: str = ""):
    from . import reports
    p, site_v, net_v, svc_v = _report_args(first, last, preset, site, network, service)

    def make():
        rep = reports.build(_app().db(), p, site_v, net_v, _fail_tests(), service=svc_v)
        name = (_app().store().site(site_v) or {}).get("name") if site_v else None
        return reports.render_pdf(rep, local_tz(), name), reports.filename(rep, "pdf")
    pdf, fname = await run_in_threadpool(make)
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@router.get("/reports/csv")
async def reports_csv(first: str = "", last: str = "", preset: str = "", site: str = "", network: str = "",
                      service: str = ""):
    from . import reports
    p, site_v, net_v, svc_v = _report_args(first, last, preset, site, network, service)
    text = await run_in_threadpool(reports.tests_csv, _app().db(), p, local_tz(), site_v, net_v, svc_v)
    fname = reports.filename({"period": p, "site": site_v, "network": net_v, "service": svc_v},
                             "csv").replace("verfuegbarkeit",
                                                                                              "testanrufe")
    return Response(text.encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ----------------------------------------------------------------------------- termination (registration)
def parse_term_form(form: dict) -> dict:
    """Web form -> settings. Empty password = keep the stored one (key omitted)."""
    import re
    on = form.get("term_reg_enabled") == "1"
    out = {"term_reg_enabled": "1" if on else "0"}
    user = (form.get("term_reg_username") or "").strip()
    domain = (form.get("term_reg_domain") or "").strip()
    proxy = (form.get("term_reg_proxy") or "").strip()
    if on and (not user or not domain):
        raise ValidationError("Rufnummer/Benutzer und Domain sind nötig, wenn die Registrierung aktiv ist")
    if user and not re.fullmatch(r"[A-Za-z0-9+._\-*#]{1,64}", user):
        raise ValidationError("Rufnummer/Benutzer: nur Ziffern, Buchstaben und + . _ - * #")
    for label, v in (("Domain", domain), ("Proxy", proxy)):
        if v and not re.fullmatch(r"[A-Za-z0-9.\-]{1,253}", v):
            raise ValidationError(f"{label}: nur Hostname oder IP-Adresse")
    try:
        port = int(form.get("term_reg_port") or 5060)
        expires = int(form.get("term_reg_expires") or 300)
    except ValueError:
        raise ValidationError("Port und Gültigkeit: ganze Zahlen") from None
    if not 1 <= port <= 65535:
        raise ValidationError("Port 1–65535")
    if not 60 <= expires <= 7200:
        raise ValidationError("Gültigkeit 60–7200 s")
    auth = (form.get("term_reg_auth_username") or "").strip()[:64]
    out.update(term_reg_username=user, term_reg_domain=domain, term_reg_proxy=proxy, term_reg_port=str(port),
               term_reg_auth_username=auth, term_reg_expires=str(expires))
    if form.get("term_reg_password"):
        out["term_reg_password"] = form["term_reg_password"]
    return out


def _term_ctx() -> dict:
    s, c = _app().store(), _app().cfg()
    vals = {k: s.get_setting(k) for k in _app().TERM_KEYS if k != "term_reg_password"}
    yaml_reg = c.termination.get("register")
    if vals["term_reg_enabled"] is None and yaml_reg:  # show what config.yaml says until saved here
        vals.update(term_reg_enabled="1", term_reg_username=yaml_reg.get("username"),
                    term_reg_domain=yaml_reg.get("domain"), term_reg_proxy=yaml_reg.get("proxy"),
                    term_reg_port=yaml_reg.get("port"), term_reg_auth_username=yaml_reg.get("auth_username"),
                    term_reg_expires=yaml_reg.get("expires"))
    return {"v": vals, "pw_set": bool(s.get_setting("term_reg_password")), "source": (
                "web" if vals.get("term_reg_enabled") is not None and s.get_setting("term_reg_enabled") is not None
                else ("config.yaml" if yaml_reg else None)),
            "trunk": {"peer": c.termination["peer"], "allowed": c.termination["allowed_sources"] or
                      [c.termination["peer"]], "port": c.termination["listen_port"]}}


@router.get("/termination", response_class=HTMLResponse)
async def termination_page(msg: str = "", err: str = "") -> HTMLResponse:
    ctx = await run_in_threadpool(_term_ctx)
    term = _app()._state.get("terminator")
    st = dict(term.reg_state) if term is not None else {}
    if term is not None:
        ctx["trunk"]["port"] = term.port                    # the port actually bound
    if st.get("since"):
        st["since_txt"] = _age(dt.datetime.fromtimestamp(st["since"], dt.timezone.utc))[0]
    return _render("termination.html", st=st, msg=msg, err=err, **ctx)


@router.post("/termination")
async def termination_save(request: Request):
    _check_origin(request)
    try:
        values = parse_term_form(dict(await request.form()))
    except ValidationError as e:
        return _redirect("/termination", err=str(e))

    def save():
        for k, v in values.items():
            _app().store().set_setting(k, v)
        return _app().term_register_config()
    reg = await run_in_threadpool(save)
    term = _app()._state.get("terminator")
    if term is not None:
        try:
            await term.reconfigure(reg)
        except Exception as e:
            log.exception("termination reconfigure failed")
            return _redirect("/termination", err=f"Gespeichert, aber Neustart der Terminierung fehlgeschlagen: {e}")
    log.info("admin: termination registration %s", "on" if reg else "off")
    return _redirect("/termination", msg="Gespeichert – die Terminierung registriert sich neu (Stand oben, "
                     "nach einigen Sekunden neu laden)." if reg else "Gespeichert – Registrierung aus.")


# ----------------------------------------------------------------------------- test schedule
@router.get("/schedule", response_class=HTMLResponse)
async def schedule_page(msg: str = "", err: str = "") -> HTMLResponse:
    from .store import SCHEDULE_FIELDS

    def load():
        s = _app().store()
        sched = s.schedule(_app().cfg().schedule)
        saved = any(s.get_setting(k) not in (None, "") for k in SCHEDULE_FIELDS)
        return sched, s.schedule_plan(sched), saved
    sched, plan, saved = await run_in_threadpool(load)
    return _render("schedule.html", sched=sched, plan=plan, saved=saved, fields=SCHEDULE_FIELDS, msg=msg, err=err)


@router.post("/schedule")
async def schedule_save(request: Request):
    from .store import parse_schedule
    _check_origin(request)
    try:
        values = parse_schedule(dict(await request.form()))
    except ValidationError as e:
        return _redirect("/schedule", err=str(e))

    def save():
        for k, v in values.items():
            _app().store().set_setting(k, v)
    await run_in_threadpool(save)
    log.info("admin: schedule saved %s", values)
    return _redirect("/schedule", msg="Gespeichert – die Probes übernehmen den Prüfplan innerhalb von etwa 20 s "
                     "(nach dem gerade laufenden Test).")


# ----------------------------------------------------------------------------- login, account, users, audit
def _safe_next(nxt: str | None) -> str:
    nxt = nxt or "/admin/"
    return nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else "/admin/"


def _set_session(resp, request: Request, user: dict) -> None:
    resp.set_cookie(auth.COOKIE, auth.make_cookie(_app().store(), user), max_age=auth.LIFETIME_S, path="/",
                    httponly=True, samesite="lax", secure=request.url.scheme == "https")


@router.get("/login", response_class=HTMLResponse)
async def login_page(next: str = "", err: str = "", msg: str = "") -> HTMLResponse:
    any_user = await run_in_threadpool(_app().users().any)
    return _render("login.html", next=_safe_next(next), err=err, msg=msg, no_users=not any_user)


@router.post("/login")
async def login(request: Request):
    _check_origin(request)
    form = dict(await request.form())
    username, nxt = str(form.get("username") or "").strip(), _safe_next(form.get("next"))
    try:
        user = await run_in_threadpool(_app().users().authenticate, username, str(form.get("password") or ""))
    except auth.AuthError as e:
        await run_in_threadpool(auth.audit, _app().db(), username[:64] or "-", "Anmeldung fehlgeschlagen",
                                request.client.host if request.client else "")
        return RedirectResponse(f"/admin/login?next={quote(nxt)}&err={quote(str(e))}", status_code=303)
    await run_in_threadpool(auth.audit, _app().db(), user["username"], "Anmeldung",
                            request.client.host if request.client else "")
    resp = RedirectResponse(nxt, status_code=303)
    await run_in_threadpool(_set_session, resp, request, user)
    return resp


@router.post("/logout")
async def logout(request: Request):
    _check_origin(request)
    resp = RedirectResponse("/admin/login?msg=" + quote("Abgemeldet."), status_code=303)
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


@router.get("/account", response_class=HTMLResponse)
async def account_page(msg: str = "", err: str = "") -> HTMLResponse:
    return _render("account.html", msg=msg, err=err)


@router.post("/account")
async def account_save(request: Request):
    _check_origin(request)
    form = dict(await request.form())
    me = auth.current_user.get()
    if not auth.check_password(str(form.get("old") or ""), me["password_hash"]):
        return _redirect("/account", err="Das bisherige Passwort stimmt nicht")
    if form.get("new") != form.get("new2"):
        return _redirect("/account", err="Die beiden neuen Passwörter sind nicht gleich")
    try:
        await run_in_threadpool(_app().users().set_password, me["username"], str(form.get("new") or ""))
    except auth.AuthError as e:
        return _redirect("/account", err=str(e))
    resp = _redirect("/account", msg="Passwort geändert. Andere Sitzungen dieses Benutzers sind abgemeldet.")
    user = await run_in_threadpool(_app().users().get, me["username"])
    await run_in_threadpool(_set_session, resp, request, user)      # stay logged in here
    return resp


@router.get("/users", response_class=HTMLResponse)
async def users_page(msg: str = "", err: str = "") -> HTMLResponse:
    rows = await run_in_threadpool(_app().users().list)
    return _render("users.html", rows=rows, roles=auth.ROLE_LABELS, now=dt.datetime.now(dt.timezone.utc),
                   min_pw=auth.MIN_PASSWORD, msg=msg, err=err)


async def _users_call(fn, *args, ok: str):
    try:
        await run_in_threadpool(fn, *args)
    except auth.AuthError as e:
        return _redirect("/users", err=str(e))
    return _redirect("/users", msg=ok)


@router.post("/users/new")
async def users_new(request: Request):
    _check_origin(request)
    f = dict(await request.form())
    return await _users_call(_app().users().create, str(f.get("username") or ""), str(f.get("password") or ""),
                             str(f.get("role") or ""), ok=f"Benutzer {f.get('username')} angelegt.")


@router.post("/users/{username}")
async def users_update(request: Request, username: str):
    _check_origin(request)
    f = dict(await request.form())
    return await _users_call(_app().users().update, username, str(f.get("role") or ""), f.get("enabled") == "1",
                             ok=f"Benutzer {username} gespeichert.")


@router.post("/users/{username}/password")
async def users_password(request: Request, username: str):
    _check_origin(request)
    f = dict(await request.form())
    return await _users_call(_app().users().set_password, username, str(f.get("password") or ""),
                             ok=f"Neues Passwort für {username} gesetzt; seine Sitzungen sind abgemeldet.")


@router.post("/users/{username}/delete")
async def users_delete(request: Request, username: str):
    _check_origin(request)
    if username == auth.current_user.get()["username"]:
        return _redirect("/users", err="Den eigenen Benutzer kann man nicht löschen")
    return await _users_call(_app().users().delete, username, ok=f"Benutzer {username} gelöscht.")


@router.get("/audit", response_class=HTMLResponse)
async def audit_page() -> HTMLResponse:
    rows = await run_in_threadpool(auth.recent_audit, _app().db(), 300)
    return _render("audit.html", rows=rows)

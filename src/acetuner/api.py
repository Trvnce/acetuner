"""La API de la interfaz web (/api/*): estado, canales y sus cambios a mano.

Lo que se cambia aquí es la capa manual de /data/channels.json (None = automático). Los números de
canal no se tocan nunca: el DVR de Plex los tiene mapeados. Las escrituras exigen la cabecera
`X-AceTuner: 1` y un Host de la LAN (ver `guard`), para que una web ajena no pueda escribir.
"""

import asyncio
import ipaddress
import json
import re
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from . import __version__, webconfig
from .auth import COOKIE, MAX_AGE, require_edit
from .catalog import OVERRIDES, VARIANT_MODES, Channel, separate_limit
from .settings import file_rules

CID = re.compile(r"^[0-9a-f]{40}$")
# Una variante que abrió bien hace menos de esto cuenta como viva aunque no salga en el índice de Ace:
# el índice solo lista los canales «publicados», y muchos de las listas no lo están y se ven bien.
LIVE_RECENT = 2 * 3600


def live_of(st, cid: str, playing: set[str], kind: str = "p2p") -> tuple[bool | None, str | None]:
    """¿Viva? True con su razón ("playing", "index", "responds", "opened"), False si falló lo último que se
    probó hace poco ("failed") o, si es IPTV, si no respondió en la última comprobación ("silent"); None si
    no se sabe (no está en el índice y no se ha probado hace poco)."""
    if cid in playing:
        return True, "playing"
    if kind == "p2p" and st.live is not None and cid in st.live:
        return True, "index"
    iptv_live = getattr(st, "iptv_live", None)
    if kind == "iptv" and iptv_live is not None:
        return (True, "responds") if cid in iptv_live else (False, "silent")
    h = st.history.data.get(cid, {})
    now = time.time()
    ok, fail = h.get("last_ok") or 0, h.get("last_fail") or 0
    if ok and now - ok < LIVE_RECENT and ok >= fail:
        return True, "opened"
    if fail and now - fail < LIVE_RECENT and fail > ok:
        return False, "failed"
    return None, None


def playing_cids(st) -> set[str]:
    return {x.cid for x in st.tuner.sessions.values() if x.cid and x.state == "emitiendo"}


CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def check_host(request: Request):
    """Para todo /api, también las lecturas: Host de la LAN. Con DNS rebinding una web ajena llegaría
    aquí con su propio nombre en Host y podría leer las direcciones de las listas."""
    host = request.headers.get("host", "")
    try:
        name = (urlsplit("//" + host).hostname or "").lower()
    except ValueError:
        name = ""
    allowed = [h.lower() for h in request.app.state.settings["server"]["allowed_hosts"]]
    try:
        ipaddress.ip_address(name)
        return
    except ValueError:
        pass
    if name == "localhost" or (name and "." not in name) or name in allowed:
        return
    raise HTTPException(403, f"Host {name!r} no admitido (añádelo a server.allowed_hosts)")


def guard(request: Request):
    """Para los POST/PATCH/DELETE: cabecera propia (obliga a un preflight CORS que nadie contesta) y
    Origin igual a Host si viene. El Host de la LAN ya lo exige `check_host` en todo /api."""
    if request.headers.get("x-acetuner") != "1":
        raise HTTPException(403, "falta la cabecera X-AceTuner")
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
        raise HTTPException(403, "origen distinto")


MASK = "…"


URL_PARTS = re.compile(r"(https?://)([^\s'\"/?#@]*@)?([^\s'\"?#]*)(\?[^\s'\"#]*)?", re.IGNORECASE)


def mask_url(text):
    """Una dirección (o un texto que las lleve, como un error de descarga) sin lo que puede llevar
    credenciales: `usuario:clave@` y la query (`get.php?username=…&password=…`). Es lo que ve quien no
    puede editar."""
    if not isinstance(text, str):
        return text
    return URL_PARTS.sub(
        lambda m: m[1] + (MASK + "@" if m[2] else "") + m[3] + ("?" + MASK if m[4] else ""), text
    )


def shower(request: Request):
    """`mask_url` para quien solo mira (hay contraseña y no ha entrado); tal cual para quien edita."""
    return (lambda u: u) if request.app.state.auth.can_edit(request) else mask_url


router = APIRouter(prefix="/api", dependencies=[Depends(check_host)])
write = [Depends(guard), Depends(require_edit)]


# ------------------------------------------------------------------ lectura


async def upload_view(st, sessions: list[dict], ask: bool) -> dict:
    """Qué se comparte con otros peers y a cuánto. Solo pregunta al motor si se pide y hay algo abierto."""
    rates = (await st.engine.upload() if ask else None) if sessions else {}
    max_rate = (st.settings["aceclient"].get("upload") or {}).get("max_rate")
    return {
        "sharing": sorted({x["channel"] for x in sessions}),
        "rate": None if rates is None else sum(rates.values()),
        "max_rate": max_rate if isinstance(max_rate, int | float) and max_rate > 0 else None,
    }


@router.get("/status")
async def status(request: Request, upload: bool = False):
    """`?upload=1` añade la subida P2P (lee /status.json de aceclient): solo la pide la pestaña Estado."""
    st = request.app.state
    s = st.settings
    sessions = st.tuner.view()
    playing = playing_cids(st)
    show = shower(request)
    epg = st.guide.status()
    for g in epg["sources"]:
        g.update(url=show(g["url"]), error=show(g["error"]))
    return JSONResponse(
        {
            "version": __version__,
            "device_id": st.state.device_id,
            "engine": st.engine.status(),
            "vpn": st.vpn.view(),
            "live_index": {
                "variants": len(st.live) if st.live is not None else None,
                "ago": round(time.time() - st.live_at) if st.live_at else None,
            },
            "lists": {"next_in": max(0, round(st.refresher.next_refresh - time.monotonic()))},
            "sources": [
                {
                    "name": x.name,
                    "location": show(x.location),
                    "entries": len(x.entries),
                    "iptv": sum(e.kind == "iptv" for e in x.entries),
                    "last_ok": x.last_ok,
                    "last_ok_ago": round(time.time() - x.last_ok) if x.last_ok else None,
                    "from_disk": x.from_disk,
                    "error": show(x.last_error),
                }
                for x in st.sources.states.values()
            ],
            "channels": {
                "total": len(st.catalog.channels),
                "enabled": sum(c.enabled for c in st.catalog.channels),
                "without_variants": sum(not c.variants for c in st.catalog.channels),
                "live": sum(
                    any(live_of(st, v.cid, playing, v.kind)[0] for v in c.variants)
                    for c in st.catalog.channels
                ),
                "conflicts": st.catalog.conflicts,
            },
            "epg": epg,
            "tuners": {"count": int(s["server"]["tuner_count"]), "sessions": sessions},
            "upload": await upload_view(st, sessions, upload),
            "next": {
                "lists_in": max(0, round(st.refresher.next_refresh - time.monotonic())),
                "live_in": max(0, round(float(s["tune"]["live_every"]) - (time.time() - st.live_at)))
                if st.live_at and float(s["tune"]["live_every"]) > 0
                else None,
            },
            "auth": {"password": st.auth.required},
            "settings": {
                "device_name": s["server"]["device_name"],
                "tuner_count": int(s["server"]["tuner_count"]),
                "variants": s["channels"]["variants"],
                "variants_max": int(s["channels"]["variants_max"]),
                "guide_names": bool(s["epg"]["names"]),
            },
        }
    )


def channel_view(st, c: Channel, show=lambda u: u) -> dict:
    now = time.time()
    sub_limit = separate_limit(st.settings)
    order = {v.cid: i for i, v in enumerate(st.tuner.order(c))}
    subs = {v.cid: f"{c.number}.{k}" for k, v in enumerate(c.subs(sub_limit), 1)}
    in_use = {x.cid for x in st.tuner.sessions.values() if x.channel.uid == c.uid}
    playing = playing_cids(st)
    rec = st.catalog.records.get(c.uid) or {}
    m = st.guide.matches.get(c.uid)
    epg = m.view() if m else None
    if epg is not None:
        epg["source"] = show(epg["source"])
        epg["guide_name"] = (rec.get("guide") or {}).get("name")
    # epg_id a mano que no casa: "empty" = está en una guía pero sin programas; "unknown" = no está
    epg_id_problem = None
    if c.epg_id and c.epg_id != "-" and (not m or m.by != "epg_id"):
        epg_id_problem = "empty" if c.epg_id in st.guide.known_ids() else "unknown"

    def until(t):
        return round(t - now) if t and t > now else None

    variants = []
    for v in c.variants:
        h = st.history.data.get(v.cid, {})
        live, live_why = live_of(st, v.cid, playing, v.kind)
        variants.append(
            {
                "cid": v.cid,
                "name": v.entry.name,
                "source": v.entry.source,
                "kind": v.kind,
                "quality": v.name.quality,
                "uhd": v.name.uhd,
                "stars": v.name.stars,
                "option": v.name.option,
                "ghost": v.ghost,
                "disabled": v.disabled,
                "live": live,
                "live_why": live_why,
                "health": st.history.health(v.cid),
                "sessions": len(h.get("sessions") or []),
                "cooldown_in": until(h.get("cooldown_until")),
                "veto_in": until(h.get("veto_until")),
                "fails": h.get("fails", 0),
                "last_fail_why": h.get("last_fail_why"),
                "last_ok": h.get("last_ok"),
                "ttfb": h.get("ttfb"),
                "order": order.get(v.cid),
                "sub": subs.get(v.cid),
                "in_use": v.cid in in_use,
            }
        )
    return {
        "uid": c.uid,
        "number": c.number,
        "name": c.name,
        "group": c.group,
        "logo": c.logo,
        "tvg_id": c.tvg_id,
        "enabled": c.enabled,
        "variant_mode": c.variant_mode,
        "epg_id": c.epg_id,
        "epg": epg,
        "epg_id_problem": epg_id_problem,
        "epg_pending": st.guide.built_at is None and bool(st.settings["epg"]["enabled"]),
        "auto": c.auto,
        "manual": st.catalog.manual(c.uid),
        "last_seen": c.last_seen,
        "in_use": bool(in_use),
        "variants": variants,
    }


@router.get("/channels")
async def channels(request: Request):
    st = request.app.state
    show = shower(request)
    return [channel_view(st, c, show) for c in st.catalog.channels]


def find(st, uid: str) -> Channel:
    c = next((c for c in st.catalog.channels if c.uid == uid), None)
    if not c:
        raise HTTPException(404, "no existe ese canal")
    return c


@router.get("/channels/{uid}")
async def channel(uid: str, request: Request):
    st = request.app.state
    return channel_view(st, find(st, uid), shower(request))


@router.get("/epg/channels")
async def epg_channels(request: Request, q: str = ""):
    """Buscar en todas las guías un canal, para fijar el epg_id de un canal a mano."""
    return await asyncio.to_thread(request.app.state.guide.search, q)  # lee un JSON de disco


# ------------------------------------------------------------------ escritura

MAX_BODY = 1024 * 1024


async def body_json(request: Request):
    """El cuerpo JSON de una escritura, con tope de tamaño; si no es JSON, 422 en vez de un 500."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY:
        raise HTTPException(413, "cuerpo demasiado grande")
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise HTTPException(413, "cuerpo demasiado grande")
    try:
        return json.loads(raw)
    except ValueError:
        raise HTTPException(422, "se esperaba JSON") from None


def _text(k, v, limit):
    if v is None:
        return None
    if not isinstance(v, str):
        raise HTTPException(422, f"{k}: tiene que ser texto")
    v = v.strip()
    if not v:
        return None
    if len(v) > limit or CONTROL.search(v):
        raise HTTPException(422, f"{k}: demasiado largo o con caracteres raros")
    return v


def clean(body) -> dict:
    """Valida un cambio a mano. Clave ausente = no tocar; null = volver a automático."""
    if not isinstance(body, dict):
        raise HTTPException(422, "se esperaba un objeto JSON")
    out = {}
    for k, v in body.items():
        if k == "number":
            raise HTTPException(422, "los números de canal no se cambian (Plex los tiene mapeados)")
        if k not in OVERRIDES:
            raise HTTPException(422, f"campo desconocido: {k}")
        if k in ("name", "group"):
            v = _text(k, v, 80)
        elif k == "logo":
            v = _text(k, v, 500)
            if v is not None and not v.lower().startswith(("http://", "https://")):
                raise HTTPException(422, "logo: tiene que ser una URL http(s)")
        elif k == "epg_id":
            v = _text(k, v, 200)
        elif k == "variant_mode":
            if v is not None and v not in VARIANT_MODES:
                raise HTTPException(422, f"variant_mode: {', '.join(VARIANT_MODES)} o null")
        elif k == "enabled":
            if v is not None and not isinstance(v, bool):
                raise HTTPException(422, f"{k}: tiene que ser true, false o null")
        elif k == "disabled_variants" and v is not None:
            if not isinstance(v, list) or not all(isinstance(x, str) and CID.match(x) for x in v):
                raise HTTPException(422, "disabled_variants: lista de content ids")
            v = sorted(set(v)) or None
        out[k] = v
    return out


def apply(st, uids: list[str], values: dict) -> list[str]:
    """Aplica a los canales y reconstruye una vez. Sin await entre medias: no se cruza con el Refresher."""
    warnings = []
    if values.get("epg_id") not in (None, "-") and values["epg_id"] not in st.guide.known_ids():
        warnings.append("ese id no está en ninguna guía descargada: el canal se queda sin guía")
    for uid in uids:
        st.catalog.set_manual(uid, values)
    st.refresher.rebuild()
    if values.keys() & {"epg_id", "enabled", "variant_mode", "disabled_variants"}:  # cambian el lineup
        st.guide.request_build()
    return warnings


@router.patch("/channels/{uid}", dependencies=write)
async def patch_channel(uid: str, request: Request):
    st = request.app.state
    find(st, uid)
    values = clean(await body_json(request))
    warnings = apply(st, [uid], values)
    return {**channel_view(st, find(st, uid)), "warnings": warnings}


@router.post("/channels/bulk", dependencies=write)
async def bulk(request: Request):
    st = request.app.state
    body = await body_json(request)
    if not isinstance(body, dict) or not isinstance(body.get("uids"), list):
        raise HTTPException(422, "se esperaba {uids: [...], set: {...}}")
    uids = [find(st, u).uid for u in body["uids"]]
    values = clean(body.get("set") or {})
    if "disabled_variants" in values:
        raise HTTPException(422, "las variantes se apartan canal a canal")
    return {"changed": len(uids), "warnings": apply(st, uids, values)}


@router.post("/variants/{cid}/forgive", dependencies=write)
async def forgive(cid: str, request: Request):
    if not CID.match(cid):
        raise HTTPException(422, "content id no válido")
    st = request.app.state
    st.history.forgive(cid)
    st.history.save()
    return {"ok": True}


@router.delete("/sessions/{session_id}", dependencies=write)
async def kill_session(session_id: int, request: Request):
    if not await request.app.state.tuner.kill(session_id):
        raise HTTPException(404, "no hay ninguna sesión emitiendo con ese id")
    return {"ok": True}


# ------------------------------------------------------------------ ajustes y sesión


def settings_view(st, show=lambda u: u) -> dict:
    s = st.settings
    file, web = s.file, s.web
    values = {}
    for (section, key), (kind, lo, hi) in webconfig.VALUES.items():
        values[f"{section}.{key}"] = {
            "value": s[section][key],
            "file": file[section][key],
            "web": web["values"].get(section, {}).get(key),
            "kind": kind if isinstance(kind, str) else kind.__name__,
            "min": None if kind == "choice" else lo,
            "max": hi,
            "options": list(lo) if kind == "choice" else None,
        }
    own_file = list(file["epg"]["sources"])
    ignored = set(s["epg"]["ignored"])
    guide_meta = st.guide.meta
    guides = [
        {"url": u, "origin": "file" if u in own_file else "web", "ignored": u in ignored}
        for u in [*own_file, *web["epg"]["added"]]
    ]
    guides += [
        {"url": u, "origin": "list", "ignored": u in ignored}
        for u in st.guide.announced()
        if u not in own_file and u not in web["epg"]["added"]
    ]
    for g in guides:
        m = guide_meta.get(g["url"], {})
        g.update(
            used=m.get("used"), channels=m.get("channels"), error=show(m.get("error")), url=show(g["url"])
        )
    states = st.sources.states
    lists = []
    for x in s.lists_view():
        state = states.get(x["name"])
        lists.append({
            **x,
            "url": show(x["url"]),
            "entries": len(state.entries) if state else None,
            "iptv": sum(e.kind == "iptv" for e in state.entries) if state else None,
            "error": show(state.last_error) if state else None,
            "last_ok": state.last_ok if state else None,
        })  # fmt: skip
    rules = [{**r, "origin": "file"} for r in file_rules(file)]
    rules += [{**r, "origin": "web"} for r in web["rules"]]
    return {
        "values": values,
        "lists": lists,
        "guides": guides,
        "rules": rules,
        "rules_preview": st.catalog.rules_preview(s["channels"]["entry"], s["channels"]["rules"]),
        "web": {
            **web,
            "lists": {**web["lists"], "added": {n: show(u) for n, u in web["lists"]["added"].items()}},
            "epg": {k: [show(u) for u in v] for k, v in web["epg"].items()},
        },
        "fixed": {
            "device_name": s["server"]["device_name"],
            "tuner_count": int(s["server"]["tuner_count"]),
            "port": int(s["server"]["port"]),
            "config": str(s.path) if s.path else None,
        },
    }


@router.get("/settings")
async def get_settings(request: Request):
    return settings_view(request.app.state, shower(request))


@router.put("/settings", dependencies=write)
async def put_settings(request: Request):
    st = request.app.state
    s = st.settings
    try:
        web = webconfig.validate(await body_json(request), s.file)
    except webconfig.Invalid as e:
        raise HTTPException(422, str(e)) from None
    before_lists = dict(s["sources"]["lists"])
    gone = set(s.web["lists"]["added"]) - set(web["lists"]["added"])
    s.save_web(web)
    lists_changed = dict(s["sources"]["lists"]) != before_lists
    st.refresher.apply_settings(lists_changed)
    if st.sources.dir:
        for name in gone:  # una lista de la web que se quita no deja su copia en disco
            (st.sources.dir / f"{name}.m3u").unlink(missing_ok=True)
    return settings_view(st)


@router.post("/rules/preview", dependencies=[Depends(guard)])
async def rules_preview(request: Request):
    """Cuántos canales entrarían con un modo y unas reglas web, antes de guardarlos."""
    st = request.app.state
    body = await body_json(request)
    if not isinstance(body, dict):
        raise HTTPException(422, "se esperaba un objeto")
    mode = body.get("entry", st.settings["channels"]["entry"])
    try:
        if mode not in webconfig.VALUES[("channels", "entry")][1]:
            raise webconfig.Invalid("entry: all, rules o none")
        rules = webconfig.check_rules(body.get("rules") or [])
    except webconfig.Invalid as e:
        raise HTTPException(422, str(e)) from None
    return st.catalog.rules_preview(mode, [*file_rules(st.settings.file), *rules])


@router.get("/session")
async def session(request: Request):
    auth = request.app.state.auth
    return {"auth_required": auth.required, "can_edit": auth.can_edit(request)}


@router.post("/login", dependencies=[Depends(guard)])
async def login(request: Request):
    auth = request.app.state.auth
    body = await body_json(request)
    given = body.get("password") if isinstance(body, dict) else None
    if not auth.required:
        return {"auth_required": False, "can_edit": True}
    if not isinstance(given, str) or not await auth.login(given):
        raise HTTPException(401, "contraseña incorrecta")
    r = JSONResponse({"auth_required": True, "can_edit": True})
    r.set_cookie(COOKIE, auth.make_token(), max_age=MAX_AGE, httponly=True, samesite="strict", path="/api")
    return r


@router.post("/logout", dependencies=[Depends(guard)])
async def logout():
    r = JSONResponse({"ok": True})
    r.delete_cookie(COOKIE, path="/api", httponly=True, samesite="strict")
    return r


@router.post("/refresh", dependencies=write)
async def refresh(request: Request, what: str = "all"):
    st = request.app.state
    if what not in ("all", "lists", "epg"):
        raise HTTPException(422, "what: all, lists o epg")
    if what in ("all", "lists"):
        st.refresher.next_refresh = 0
    if what in ("all", "epg"):
        for m in st.guide.meta.values():
            m["next"] = 0
        st.guide.new_data = True
        st.guide.wake.set()
    return {"ok": True}

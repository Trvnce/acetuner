"""Lo que Plex ve: un HDHomeRun (discover, lineup, device.xml) y una URL por canal."""

import asyncio
import contextlib
import logging
from html import escape
from importlib import resources

from fastapi import APIRouter, Request, Response
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)

from . import xmltv
from .catalog import lineup as build_lineup
from .catalog import separate_limit
from .tuner import TunersFull, Unavailable

log = logging.getLogger("acetuner")

router = APIRouter()


def base_url(request: Request) -> str:
    fixed = request.app.state.settings["server"]["base_url"]
    if fixed:
        return fixed.rstrip("/")
    host = request.headers.get("host") or f"{request.url.hostname}:{request.url.port}"
    return f"{request.url.scheme}://{host}"


def sub_limit(request: Request) -> int:
    return separate_limit(request.app.state.settings)


def items(request: Request):
    return build_lineup(request.app.state.catalog.channels, sub_limit(request))


def discover(request: Request) -> dict:
    st = request.app.state
    base = base_url(request)
    return {
        "FriendlyName": st.settings["server"]["device_name"],
        "Manufacturer": "Silicondust",
        "ModelNumber": "HDTC-2US",
        "FirmwareName": "hdhomeruntc_atsc",
        "FirmwareVersion": "20200101",
        "DeviceID": st.state.device_id,
        "DeviceAuth": "acetuner",
        "BaseURL": base,
        "LineupURL": f"{base}/lineup.json",
        "TunerCount": int(st.settings["server"]["tuner_count"]),
    }


@router.get("/discover.json")
async def discover_json(request: Request):
    return discover(request)


@router.get("/lineup_status.json")
async def lineup_status():
    return {"ScanInProgress": 0, "ScanPossible": 1, "Source": "Cable", "SourceList": ["Cable"]}


@router.get("/lineup.json")
async def lineup(request: Request):
    base = base_url(request)
    return [
        {"GuideNumber": it.number, "GuideName": it.name, "URL": f"{base}/auto/v{it.number}"}
        for it in items(request)
    ]


@router.api_route("/lineup.post", methods=["GET", "POST"])
async def lineup_post():
    return Response(status_code=200)


@router.get("/")
async def root(request: Request):
    """Un navegador va a la interfaz; Plex y el resto siguen recibiendo device.xml."""
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse("/ui/", status_code=302)
    return await device_xml(request)


WEB = {"": ("index.html", "text/html"), "app.js": ("app.js", "text/javascript"),
       "style.css": ("style.css", "text/css"), "favicon.svg": ("favicon.svg", "image/svg+xml"),
       "fonts/funnel-display-latin.woff2": ("fonts/funnel-display-latin.woff2", "font/woff2"),
       "fonts/funnel-display-latin-ext.woff2": ("fonts/funnel-display-latin-ext.woff2", "font/woff2")}  # fmt: skip
WEB_HEADERS = {
    "Cache-Control": "no-cache",
    # la fuente (Funnel Display, OFL 1.1) va dentro del paquete: el panel no pide nada fuera
    "Content-Security-Policy": "default-src 'self'; img-src * data:; frame-ancestors 'none'; "
    "style-src 'self'; font-src 'self'",
    "X-Content-Type-Options": "nosniff",
}


@router.get("/ui/{name:path}")
async def web(name: str):
    if name not in WEB:
        return Response(status_code=404)
    file, media = WEB[name]
    body = resources.files("acetuner.web").joinpath(file).read_bytes()
    return Response(body, media_type=media, headers=WEB_HEADERS)


@router.get("/ui")
async def web_slash():
    return RedirectResponse("/ui/", status_code=301)


@router.get("/device.xml")
async def device_xml(request: Request):
    d = discover(request)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
  <URLBase>{escape(d["BaseURL"])}</URLBase>
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <device>
    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>
    <friendlyName>{escape(d["FriendlyName"])}</friendlyName>
    <manufacturer>{d["Manufacturer"]}</manufacturer>
    <modelName>{d["ModelNumber"]}</modelName>
    <modelNumber>{d["ModelNumber"]}</modelNumber>
    <serialNumber>{d["DeviceID"]}</serialNumber>
    <UDN>uuid:{d["DeviceID"]}</UDN>
  </device>
</root>
"""
    return Response(xml, media_type="application/xml")


@router.get("/playlist.m3u")
async def playlist(request: Request):
    """Los mismos canales que ve Plex, para probarlos en VLC."""
    base = base_url(request)
    lines = ["#EXTM3U"]
    for it in items(request):
        c = it.channel
        attrs = f'tvg-chno="{it.number}" tvg-name="{escape(it.name)}"'
        if c.tvg_id and not it.fixed:
            attrs += f' tvg-id="{escape(c.tvg_id)}"'
        if c.logo:
            attrs += f' tvg-logo="{escape(c.logo)}"'
        if c.group:
            attrs += f' group-title="{escape(c.group)}"'
        lines += [f"#EXTINF:-1 {attrs},{it.name}", f"{base}/auto/v{it.number}"]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="audio/x-mpegurl")


async def _until_disconnect(request: Request):
    while not await request.is_disconnected():  # noqa: ASYNC110 - Starlette no da un evento
        await asyncio.sleep(0.5)


@router.get("/auto/v{number}")
async def tune(number: str, request: Request):
    st = request.app.state
    item = st.catalog.resolve(number, sub_limit(request))
    if not item:
        return Response(status_code=404)
    channel = item.channel
    client = request.client.host if request.client else "?"
    opening = asyncio.create_task(st.tuner.open(channel, client, item.fixed))
    watcher = asyncio.create_task(_until_disconnect(request))
    try:
        done, _ = await asyncio.wait({opening, watcher}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        watcher.cancel()
    if opening not in done:  # Plex se fue antes de que hubiera vídeo: libera el sintonizador
        opening.cancel()
        with contextlib.suppress(BaseException):
            await opening
        return Response(status_code=499)
    try:
        first, rest = opening.result()
    except TunersFull as e:
        st.log.warning("%s %s: %s", channel.number, channel.name, e)
        return Response(status_code=503, headers={"X-HDHomeRun-Error": "805 All Tuners In Use"})
    except Unavailable as e:
        st.log.warning("%s", e)
        return Response(status_code=503, headers={"X-HDHomeRun-Error": "807 No Video Data"})

    async def body():
        try:
            yield first
            async for data in rest:
                yield data
        finally:  # también si Plex corta la conexión
            await rest.aclose()

    return StreamingResponse(body(), media_type="video/mp2t", headers={"Cache-Control": "no-store"})


@router.get("/xmltv.xml")
async def guide(request: Request):
    """La guía construida (epg.py) desde disco; sin ella todavía, el relleno de bloques de 6 h."""
    g = request.app.state.guide
    # para saber cuándo relee Plex la guía: la cachea y solo la vuelve a pedir al actualizarla
    log.info("guía XMLTV pedida por %s%s", request.client.host if request.client else "?",
             f" ({request.url.query})" if request.url.query else "")  # fmt: skip
    if g.path.exists():
        gz = g.path.with_name("guide.xml.gz")
        if "gzip" in request.headers.get("accept-encoding", "") and gz.exists():
            return FileResponse(
                gz,
                media_type="application/xml",
                headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
            )
        return FileResponse(g.path, media_type="application/xml", headers={"Vary": "Accept-Encoding"})
    return Response(xmltv.build(items(request)), media_type="application/xml")


@router.get("/healthz")
async def healthz():
    return PlainTextResponse("ok\n")


@router.get("/engine/status.json")
async def engine_status(request: Request):
    data = await request.app.state.engine.status_json()
    return JSONResponse(data if data is not None else {"error": "el motor no responde"},
                        status_code=200 if data is not None else 503)  # fmt: skip

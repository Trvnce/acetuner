"""Variantes IPTV: lectura de la lista, listas de respaldo, preferencia de tipo y apertura con ffmpeg."""

import asyncio
import sys
import time

from acetuner import iptv
from acetuner.catalog import Catalog
from acetuner.engine import Opened
from acetuner.ranking import History, rank
from acetuner.settings import Settings, compose, empty_web
from acetuner.sources import iptv_id, parse_m3u
from acetuner.tuner import Tuner

from .conftest import M3U, FakeEngine
from .test_failover import MemState, run, settings

IPTV = """#EXTM3U
#EXTINF:-1 tvg-id="M+ LaLiga HD" group-title="Deportes",M+ LaLiga (IPTV)
#EXTVLCOPT:http-user-agent=MiReproductor/1.0
#EXTVLCOPT:http-referrer=https://ejemplo.es/
https://cdn.ejemplo.es/laliga/index.m3u8
#EXTINF:-1 group-title="Generalistas",La 1
https://rtve.ejemplo.es/la1/main.m3u8
#EXTINF:-1,Proxy de Ace por http
http://192.168.1.10:6878/ace/getstream?id=5555555555555555555555555555555555555555
#EXTINF:-1,Algo que no es http
rtmp://ejemplo.es/directo
"""


def test_parse_iptv_entries():
    entries, _ = parse_m3u(IPTV, "tv")
    assert [e.kind for e in entries] == ["iptv", "iptv", "p2p"]  # el rtmp no se lee
    laliga, la1, ace = entries
    assert laliga.url == "https://cdn.ejemplo.es/laliga/index.m3u8" and laliga.cid == iptv_id(laliga.url)
    assert laliga.attrs["http-user-agent"] == "MiReproductor/1.0"
    assert laliga.attrs["http-referrer"] == "https://ejemplo.es/"
    assert "http-user-agent" not in la1.attrs  # las opciones son de su entrada, no de las siguientes
    assert ace.cid == "5" * 40 and ace.url is None  # una dirección http con content id sigue siendo de Ace
    cmd = iptv.command(laliga, "ffmpeg", Settings(None)["remux"]["args"])
    assert cmd[cmd.index("-user_agent") + 1] == "MiReproductor/1.0"
    assert cmd[cmd.index("-headers") + 1] == "Referer: https://ejemplo.es/\r\n"
    assert cmd[cmd.index("-i") + 1] == laliga.url and "pipe:0" not in cmd and cmd[-1] == "pipe:1"


def _settings(backup=()):
    web = empty_web()
    web["lists"]["backup"] = list(backup)
    s = Settings(None)
    s.data = compose(s.file, web)
    return s


def test_backup_list_only_adds_variants():
    ace, _ = parse_m3u(M3U, "ace")
    tv, _ = parse_m3u(IPTV, "tv")
    for backup, names in (((), {"M+ LALIGA", "M+ LALIGA 2", "LA 1", "PROXY DE ACE POR HTTP"}),
                          (("tv",), {"M+ LALIGA", "M+ LALIGA 2"})):  # fmt: skip
        c = Catalog(None)
        c.rebuild(ace + tv, ["ace", "tv"], _settings(backup))
        assert {ch.name.upper() for ch in c.channels} == names
        laliga = next(ch for ch in c.channels if ch.name.upper() == "M+ LALIGA")
        assert "iptv" in {
            v.kind for v in laliga.variants
        }  # la de IPTV se suma como respaldo en los dos casos


def test_prefer_kind_orders_variants():
    ace, _ = parse_m3u(M3U, "ace")
    tv, _ = parse_m3u(IPTV, "tv")
    c = Catalog(None)
    c.rebuild(ace + tv, ["ace", "tv"], _settings())
    laliga = next(ch for ch in c.channels if ch.name.upper() == "M+ LALIGA")
    h = History(MemState())
    assert rank(laliga.variants, h, None, prefer="iptv")[0].kind == "iptv"
    assert rank(laliga.variants, h, None, prefer="p2p")[-1].kind == "iptv"
    # una IPTV que acaba de fallar va detrás aunque se prefiera IPTV
    iptv_v = next(v for v in laliga.variants if v.kind == "iptv")
    h.failed(iptv_v.cid, "respondió 503")
    assert rank(laliga.variants, h, None, prefer="iptv")[-1] is iptv_v


def test_open_stream_with_ffmpeg(monkeypatch):
    entry = parse_m3u(IPTV, "tv")[0][0]
    script = "import sys; sys.stdout.buffer.write(b'G' * 200000)"
    monkeypatch.setattr(iptv, "command", lambda *a: [sys.executable, "-c", script])

    async def go():
        opened = await iptv.open_stream(entry, "ffmpeg", [])
        got = b"".join([c async for c in opened.chunks])
        await opened.close()
        return opened.status, len(got)

    assert run(go()) == (200, 200000)
    monkeypatch.setattr(iptv, "command", lambda *a: [sys.executable, "-c", "import sys; sys.exit(1)"])
    assert run(iptv.open_stream(entry, "ffmpeg", [])).status == 503


def test_tuner_opens_iptv_without_engine(tmp_path, monkeypatch):
    ace, _ = parse_m3u(M3U, "ace")
    tv, _ = parse_m3u(IPTV, "tv")
    c = Catalog(None)
    c.rebuild(ace + tv, ["ace", "tv"], _settings())
    laliga = next(ch for ch in c.channels if ch.name.upper() == "M+ LALIGA")
    opened = []

    async def fake_open(entry, ffmpeg, args, guard=True):
        opened.append(entry.url)

        async def chunks():
            yield b"G" * 1000

        async def close():
            pass

        return Opened(200, chunks(), close)

    monkeypatch.setattr(iptv, "open_stream", fake_open)
    engine = FakeEngine({})  # el motor de Ace no sabe nada de este canal: si se le pidiera, fallaría
    tuner = Tuner(settings(tmp_path, 'prefer = "iptv"'), engine)

    async def go():
        first, rest = await tuner.open(laliga, "plex")
        view = tuner.view()[0]
        await rest.aclose()
        return first, view

    first, view = run(go())
    assert first == b"G" * 1000 and view["kind"] == "iptv"
    assert opened == ["https://cdn.ejemplo.es/laliga/index.m3u8"]


def test_probe_reads_only_the_start():
    import httpx

    def handler(request):
        if "laliga" in request.url.path:
            return httpx.Response(200, content=b"#EXTM3U\n#EXT-X-VERSION:3\n")
        return httpx.Response(200, content=b"<html>caducado</html>", headers={"content-type": "text/html"})

    entries = parse_m3u(IPTV, "tv")[0][:2]

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await iptv.probe(client, entries)

    assert asyncio.run(go()) == {entries[0].cid}


def test_a_token_in_an_iptv_url_is_not_a_content_id():
    token = "da39a3ee5e6b4b0d3255bfef95601890afd80709"
    text = (
        "#EXTM3U\n"
        f"#EXTINF:-1,Con token\nhttps://cdn.ejemplo.es/hls/{token}/index.m3u8\n"
        f"#EXTINF:-1,Proxy sin id=\nhttp://192.168.1.10:6878/ace/manifest.m3u8/{token}\n"
        f"#EXTINF:-1,Id suelto\n{token}\n"
    )
    a, b, c = parse_m3u(text, "tv")[0]
    assert a.kind == "iptv" and a.url.endswith("/index.m3u8") and a.cid == iptv_id(a.url)
    assert (b.kind, b.cid) == ("p2p", token) and (c.kind, c.cid) == ("p2p", token)


def test_iptv_output_has_no_map():
    """Con `-map 0:v:0 -map 0:a`, de un HLS con varias calidades saldría la primera y todos los audios."""
    out = iptv.output_args(Settings(None)["remux"]["args"])
    assert "-map" not in out and "0:a?" not in out and out[:2] == ["-c", "copy"] and out[-1] == "pipe:1"
    assert "-map" not in iptv.output_args(["-i", "otra-cosa"])  # sin pipe:0: la salida por defecto


def test_probe_survives_odd_entries():
    """Una dirección o una cabecera que httpx no admite cuenta como «no responde», no rompe la vuelta."""
    import httpx

    from acetuner.sources import Entry

    async def go():
        entries = [
            Entry("tv", 0, "Puerto raro", "a" * 40, {}, "http://host:puerto/x.m3u8"),
            Entry(
                "tv", 1, "UA con tilde", "b" * 40, {"http-user-agent": "Televisión"}, "http://127.0.0.1:9/x"
            ),
        ]
        async with httpx.AsyncClient() as client:
            return await iptv.probe(client, entries, guard=False)

    assert run(go()) == set()


def test_pace_is_not_for_iptv():
    """El ritmo (-readrate) es para lo que viene del motor: en un directo por http haría perder segmentos."""
    entry = parse_m3u(IPTV, "tv")[0][0]
    cmd = iptv.command(entry, "ffmpeg", Settings(None)["remux"]["args"])
    assert "-readrate" not in cmd and "-re" not in cmd


KODI = """#EXTM3U
#EXTINF:-1 group-title="Deportes",Uno
#EXTVLCOPT:http-user-agent=DeLaOpcion/1.0
http://tv.example/uno.m3u8?token=abc|User-Agent=Mozilla%2F5.0%20(X11)&Referer=https://tv.example/ver&Cookie=s%3D1%3B%20t%3D2&Origin=https://tv.example
#EXTINF:-1,Dos
http://tv.example/dos.m3u8|user-agent=VLC/3.0&verifypeer=false&Host=127.0.0.1&X-Mal=a%0d%0aX-Colada:%201&X-Bien=ok
#EXTINF:-1,Tres
http://tv.example/tres.m3u8?a=1|esto no son cabeceras
#EXTINF:-1,Cuatro
http://tv.example/cuatro.m3u8|
"""


def test_kodi_headers_in_the_url():
    uno, dos, tres, cuatro = parse_m3u(KODI, "tv")[0]
    assert uno.url == "http://tv.example/uno.m3u8?token=abc" and uno.cid == iptv_id(uno.url)
    assert uno.attrs["http-user-agent"] == "Mozilla/5.0 (X11)"  # la de la línea manda sobre #EXTVLCOPT
    assert uno.attrs["http-referrer"] == "https://tv.example/ver"
    assert uno.attrs["http-headers"] == {"Cookie": "s=1; t=2", "Origin": "https://tv.example"}
    assert iptv.headers_of(uno) == {
        "User-Agent": "Mozilla/5.0 (X11)", "Referer": "https://tv.example/ver",
        "Cookie": "s=1; t=2", "Origin": "https://tv.example",
    }  # fmt: skip
    cmd = iptv.command(uno, "ffmpeg", [])
    assert cmd[cmd.index("-i") + 1] == uno.url and cmd[cmd.index("-user_agent") + 1] == "Mozilla/5.0 (X11)"
    assert cmd[cmd.index("-headers") + 1] == (
        "Referer: https://tv.example/ver\r\nCookie: s=1; t=2\r\nOrigin: https://tv.example\r\n"
    )

    # ni opciones de Kodi, ni Host, ni un valor con salto de línea (%0d%0a colaría otra cabecera)
    assert dos.url == "http://tv.example/dos.m3u8" and dos.attrs["http-user-agent"] == "VLC/3.0"
    assert dos.attrs["http-headers"] == {"X-Bien": "ok"}
    headers = iptv.command(dos, "ffmpeg", [])
    assert headers[headers.index("-headers") + 1] == "X-Bien: ok\r\n" and "X-Colada" not in " ".join(headers)

    # si lo que sigue al | no son cabeceras, la línea es la dirección, como siempre
    assert tres.url == "http://tv.example/tres.m3u8?a=1|esto no son cabeceras" and tres.old_cid is None
    assert tres.cid == iptv_id(tres.url) and "http-headers" not in tres.attrs
    assert cuatro.url == "http://tv.example/cuatro.m3u8" and "-headers" not in iptv.command(
        cuatro, "ffmpeg", []
    )

    # el id sale de la dirección limpia: cambiar las cabeceras no cambia la variante
    other = parse_m3u(KODI.replace("Cookie=s%3D1%3B%20t%3D2", "Cookie=otra"), "tv")[0][0]
    assert other.cid == uno.cid and other.attrs["http-headers"]["Cookie"] == "otra"
    # y recuerda el id que tenía antes de 0.10.3, cuando el |… contaba
    assert uno.old_cid == iptv_id(KODI.splitlines()[3]) != uno.cid


def test_headers_from_a_saved_entry_cannot_inject_lines():
    """Lo que llega a ffmpeg no lleva saltos de línea aunque el atributo venga de channels.json."""
    from acetuner.sources import Entry

    attrs = {"http-referrer": "https://a/\r\nX-Colada: 1", "http-headers": {"Cookie": "a=1", "X\r\nY": "z"}}
    e = Entry("tv", 0, "Raro", "a" * 40, attrs, "http://tv.example/x.m3u8")
    assert iptv.headers_of(e) == {"User-Agent": iptv.BROWSER_UA, "Cookie": "a=1"}
    cmd = iptv.command(e, "ffmpeg", [])
    assert cmd[cmd.index("-headers") + 1] == "Cookie: a=1\r\n"


def test_probe_sends_the_kodi_headers():
    import httpx

    got = {}

    def handler(request):
        got.update(
            url=str(request.url), cookie=request.headers.get("cookie"), ua=request.headers["user-agent"]
        )
        return httpx.Response(200, content=b"#EXTM3U\n")

    uno = parse_m3u(KODI, "tv")[0][0]

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await iptv.probe(client, [uno])

    assert run(go()) == {uno.cid}
    assert got == {"url": uno.url, "cookie": "s=1; t=2", "ua": "Mozilla/5.0 (X11)"}


def test_set_aside_variant_survives_the_id_change():
    """Lo apartado a mano con el id de antes de 0.10.3 (dirección con |…) pasa al id nuevo."""
    entries = parse_m3u(KODI, "tv")[0]
    uno = entries[0]
    c = Catalog(None)
    c.rebuild(entries, ["tv"], _settings())
    ch = next(x for x in c.channels if x.name.upper() == "UNO")
    rec = c.records[ch.uid]
    rec["disabled_variants"] = [uno.old_cid, "f" * 40]
    rec["seen"][uno.old_cid] = {"name": "Uno", "source": "tv", "index": 0, "attrs": {}, "t": time.time(),
                                "url": KODI.splitlines()[3]}  # fmt: skip
    c.rebuild(entries, ["tv"], _settings())
    ch = next(x for x in c.channels if x.uid == ch.uid)
    assert rec["disabled_variants"] == [uno.cid, "f" * 40]
    assert [(v.cid, v.disabled, v.ghost) for v in ch.variants] == [(uno.cid, True, False)]


def test_live_check_leaves_watched_iptv_alone(monkeypatch):
    """La comprobación periódica no pide lo que se está viendo o abriendo (proveedores de una conexión)."""
    from types import SimpleNamespace

    from acetuner import app as app_module

    entries = [e for e in parse_m3u(KODI, "tv")[0]]
    c = Catalog(None)
    c.rebuild(entries, ["tv"], _settings())
    uno, dos, tres, cuatro = (e.cid for e in entries)
    probed = []

    async def probe(client, es, guard=True):
        probed.append({e.cid for e in es})
        return {e.cid for e in es if e.cid != cuatro}

    class Engine:
        async def wait_ready(self, t):
            return False

    monkeypatch.setattr(app_module.iptv, "probe", probe)
    sessions = {}
    st = SimpleNamespace(settings=_settings(), catalog=c, engine=Engine(), iptv_live=None, live=None,
                         tuner=SimpleNamespace(sessions=sessions))  # fmt: skip
    r = app_module.Refresher(st)
    run(r.check_live(None))
    assert probed == [{uno, dos, tres, cuatro}] and st.iptv_live == {uno, dos, tres}

    def session(state, kind, cid, tried):
        return SimpleNamespace(state=state, kind=kind, cid=cid, tried=tried)

    # se ve `uno` (tras probar `tres`, que perdió la carrera) y se están abriendo `dos` y `cuatro`
    sessions[1] = session("emitiendo", "iptv", uno, [tres, uno])
    sessions[2] = session("abriendo", None, None, [dos, cuatro])
    sessions[3] = session("emitiendo", "p2p", "9" * 40, ["9" * 40])
    run(r.check_live(None))
    assert probed[-1] == {tres}
    # la que emite está viva; las que se abren conservan lo que se sabía de ellas
    assert st.iptv_live == {uno, dos, tres}

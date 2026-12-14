"""SSRF: lo que no es de config.toml no puede apuntar a esta máquina ni a enlace local (net.py)."""

import httpx
import pytest

from acetuner import iptv, net, webconfig
from acetuner.settings import DEFAULTS, Settings, merge
from acetuner.sources import Entry, Sources

from .test_failover import run

REAL_RESOLVE = net.resolve  # la de verdad: conftest la cambia en cada prueba para no salir a la red

LOCAL = [
    "http://127.0.0.1:6878/ace/manifest.m3u8",  # el motor
    "http://127.8.9.10/l.m3u",
    "http://localhost/l.m3u",
    "http://LocalHost.:8000/v1/publicip/ip",
    "http://algo.localhost/l.m3u",
    "http://[::1]:6878/l.m3u",
    "http://[::ffff:127.0.0.1]/l.m3u",
    "http://169.254.169.254/latest/meta-data/",  # metadatos de la nube
    "http://[fe80::1]/l.m3u",
    "http://0.0.0.0:6878/l.m3u",
    "http://2130706433/l.m3u",  # 127.0.0.1 escrito como un número
    "http://127.1/l.m3u",
    "http://0x7f.0.0.1/l.m3u",
]
FINE = [
    "http://192.168.1.50:8080/tv.m3u",  # una IPTV de casa
    "http://10.0.0.7/l.m3u",
    "http://172.16.3.4/l.m3u",
    "http://nas:8080/l.m3u",
    "https://example.org/l.m3u",
    "http://[fd00::7]/l.m3u",
]


@pytest.mark.parametrize("url", LOCAL)
def test_local_addresses_are_blocked(url):
    assert net.is_local(url)
    with pytest.raises(webconfig.Invalid, match="esta misma máquina"):
        webconfig.check_url(url)
    assert webconfig.check_url(url, local_ok=True) == url
    with pytest.raises(net.Blocked):
        run(net.check(url))


@pytest.mark.parametrize("url", FINE)
def test_lan_and_public_addresses_are_fine(url):
    assert not net.is_local(url) and webconfig.check_url(url) == url
    run(net.check(url))


def test_the_interface_cannot_add_local_lists_or_guides():
    file = merge(DEFAULTS, {})
    for body in ({"lists": {"added": {"motor": LOCAL[0]}}}, {"epg": {"added": [LOCAL[7]]}}):
        with pytest.raises(webconfig.Invalid):
            webconfig.validate(body, file)
    web = webconfig.validate({"lists": {"added": {"casa": FINE[0]}}}, file)
    assert web["lists"]["added"] == {"casa": FINE[0]}
    file["server"]["allow_loopback"] = True  # quien lo quiere lo dice en config.toml
    web = webconfig.validate({"lists": {"added": {"motor": LOCAL[0]}}, "epg": {"added": [LOCAL[1]]}}, file)
    assert web["lists"]["added"] == {"motor": LOCAL[0]} and web["epg"]["added"] == [LOCAL[1]]


def test_a_name_that_resolves_to_this_machine_is_blocked(monkeypatch):
    names = {"rebote.example": ["127.0.0.1"], "nube.example": ["93.184.216.34", "169.254.169.254"],
             "casa.example": ["192.168.1.50"], "v6.example": ["::1"]}  # fmt: skip
    asked = []

    async def resolve(host):
        asked.append(host)
        return names.get(host, [])

    monkeypatch.setattr(net, "resolve", resolve)
    for host in ("rebote.example", "nube.example", "v6.example"):
        with pytest.raises(net.Blocked):
            run(net.check(f"http://{host}/l.m3u"))
    run(net.check("http://casa.example/l.m3u"))
    run(net.check("http://no-resuelve.example/l.m3u"))  # fallará la petición, no la comprobación

    async def twice():
        cache = {}
        for _ in range(3):
            await net.check("http://casa.example/a", cache)
            with pytest.raises(net.Blocked):
                await net.check("http://rebote.example/a", cache)

    asked.clear()
    run(twice())
    assert sorted(asked) == ["casa.example", "rebote.example"]  # con caché, una consulta por nombre


def test_resolve_for_real():
    assert any(net.local_ip(ip) for ip in run(REAL_RESOLVE("localhost")))
    assert run(REAL_RESOLVE("no existe")) == []


def _client(routes, seen):
    def handler(request):
        seen.append(str(request.url))
        return routes[str(request.url)]

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_redirects_are_checked_at_every_hop(monkeypatch):
    async def resolve(host):
        return ["127.0.0.1"] if host == "rebote.example" else ["93.184.216.34"]

    monkeypatch.setattr(net, "resolve", resolve)
    routes = {
        "http://tv.example/a": httpx.Response(302, headers={"location": "/b"}),
        "http://tv.example/b": httpx.Response(302, headers={"location": "http://cdn.example/c"}),
        "http://cdn.example/c": httpx.Response(200, content=b"#EXTM3U\n"),
        "http://tv.example/motor": httpx.Response(302, headers={"location": "http://127.0.0.1:6878/x"}),
        "http://tv.example/nombre": httpx.Response(307, headers={"location": "http://rebote.example/x"}),
        "http://127.0.0.1:6878/x": httpx.Response(200, content=b"secreto"),
        "http://rebote.example/x": httpx.Response(200, content=b"secreto"),
        "http://tv.example/bucle": httpx.Response(302, headers={"location": "/bucle"}),
    }

    async def get(url, guard=True):
        seen = []
        async with _client(routes, seen) as client:
            try:
                async with net.stream(client, url, guard=guard, headers={"User-Agent": "x"}, timeout=5) as r:
                    return r.status_code, await r.aread(), seen
            except (net.Blocked, httpx.TooManyRedirects) as e:
                return type(e).__name__, None, seen

    assert run(get("http://tv.example/a")) == (
        200, b"#EXTM3U\n", ["http://tv.example/a", "http://tv.example/b", "http://cdn.example/c"],
    )  # fmt: skip
    for path in ("motor", "nombre"):  # a la dirección local ni se llega a llamar
        assert run(get(f"http://tv.example/{path}")) == ("Blocked", None, [f"http://tv.example/{path}"])
    assert run(get("http://tv.example/bucle"))[0] == "TooManyRedirects"
    assert run(get("http://127.0.0.1:6878/x")) == ("Blocked", None, [])
    # sin guardia (config.toml o allow_loopback) todo sigue como antes
    assert run(get("http://tv.example/motor", guard=False))[:2] == (200, b"secreto")


def test_probe_and_open_skip_local_iptv(monkeypatch):
    seen = []
    routes = {
        "http://127.0.0.1:6878/webui/api/service": httpx.Response(200, content=b"#EXTM3U\n"),
        "http://192.168.1.50/tv.m3u8": httpx.Response(200, content=b"#EXTM3U\n"),
    }
    entries = [Entry("tv", i, f"c{i}", str(i) * 40, {}, url) for i, url in enumerate(routes)]

    async def probe(guard):
        async with _client(routes, seen) as client:
            return await iptv.probe(client, entries, guard)

    assert run(probe(True)) == {"1" * 40} and seen == ["http://192.168.1.50/tv.m3u8"]
    assert run(probe(False)) == {"0" * 40, "1" * 40}

    def command(*a):
        raise AssertionError("no se llega a lanzar ffmpeg")

    monkeypatch.setattr(iptv, "command", command)
    assert run(iptv.open_stream(entries[0], "ffmpeg", [])).status == 503


def test_only_lists_and_guides_from_config_toml_are_trusted(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[sources.lists]\nmia = "http://127.0.0.1:8080/mia.m3u"\n[epg]\nsources = ["http://127.0.0.1:8080/g.xml"]\n',
        encoding="utf-8",
    )
    s = Settings(cfg)
    s.reload_if_changed(force=True)
    web = s.web
    web["lists"]["added"] = {"ajena": "http://tv.example/l.m3u"}
    s.save_web(web)
    assert s.guarded_lists() == {"ajena"}
    assert not s.guarded_guide("http://127.0.0.1:8080/g.xml") and s.guarded_guide("http://otra.example/g.xml")

    async def resolve(host):
        return ["127.0.0.1"]

    monkeypatch.setattr(net, "resolve", resolve)
    seen = []
    m3u = b"#EXTM3U\n#EXTINF:-1,Uno\nacestream://" + b"1" * 40 + b"\n"
    routes = {u: httpx.Response(200, content=m3u) for u in s["sources"]["lists"].values()}
    sources = Sources(None)
    sources.configure(s["sources"]["lists"], s.guarded_lists())

    async def go():
        async with _client(routes, seen) as client:
            return await sources.refresh(client)

    assert run(go()) is False
    assert seen == ["http://127.0.0.1:8080/mia.m3u"]  # la de config.toml se lee; la otra ni se pide
    assert len(sources.states["mia"].entries) == 1 and "Blocked" in sources.states["ajena"].last_error

    s.file["server"]["allow_loopback"] = True
    assert s.guarded_lists() == set() and not s.guarded_guide("http://otra.example/g.xml")

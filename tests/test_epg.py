"""F3: guía. Lectura en streaming, emparejado, limpieza, salida XMLTV y la tarea dentro de la app."""

import datetime as dt
import gzip
import itertools
import time
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

from acetuner import epg
from acetuner.app import create_app
from acetuner.catalog import Channel, LineupItem, Variant
from acetuner.normalize import parse_name
from acetuner.sources import Entry

from .conftest import FakeEngine

NOW = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.UTC)
WIN = (NOW - dt.timedelta(hours=2), NOW + dt.timedelta(days=7))


def ts(hours: float, tz="+0100") -> str:
    t = NOW + dt.timedelta(hours=hours)
    off = dt.timedelta(hours=int(tz[1:3])) * (1 if tz[0] == "+" else -1)
    return (t + off).strftime("%Y%m%d%H%M%S ") + tz


GUIDE = f"""<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="M+ LaLiga HD"><display-name>M+ LaLiga</display-name><display-name>M+ LaLiga HD</display-name>
    <icon src="https://e/laliga.png"/></channel>
  <channel id="La 1 HD"><display-name>La 1</display-name></channel>
  <channel id="Otro"><display-name>Otro canal</display-name></channel>
  <programme start="{ts(-1)}" stop="{ts(1)}" channel="M+ LaLiga HD">
    <title>Partido &amp; previa</title><desc>Deportes,Fútbol | 2026 | TP
Descripción\x01 del partido</desc></programme>
  <programme start="{ts(1)}" channel="M+ LaLiga HD"><title>Sin fin</title></programme>
  <programme start="{ts(2)}" stop="{ts(3)}" channel="M+ LaLiga HD"><title>Tercero</title>
    <category lang="es">Cine</category><episode-num system="onscreen">T1 E2</episode-num><new/></programme>
  <programme start="{ts(-30)}" stop="{ts(-29)}" channel="M+ LaLiga HD"><title>Viejo</title></programme>
  <programme start="{ts(0)}" stop="{ts(1)}" channel="Otro"><title>No interesa</title></programme>
  <programme start="{ts(0)}" stop="{ts(2)}" channel="La 1 HD"><title>Telediario</title></programme>
  <channel id="Tarde"><display-name>Canal tardío</display-name></channel>
  <programme start="{ts(0)}" stop="{ts(2)}" channel="Tarde"><title>Llega tarde</title></programme>
</tv>
"""


def channel(uid, number, name, tvg=None, epg_id=None):
    e = Entry("p", number, name, uid * 40, {"tvg-id": tvg} if tvg else {})
    return Channel(uid, number, name, None, None, tvg, True, [Variant(e, parse_name(name), 0)], epg_id=epg_id)


def write(tmp_path, text, name="g.xml", gz=False):
    p = tmp_path / name
    p.write_bytes(gzip.compress(text.encode()) if gz else text.encode())
    return p


def test_parse_time():
    assert epg.parse_time("20261204130000 +0100") == NOW + dt.timedelta(hours=0)
    assert epg.parse_time("20261204120000") == NOW
    assert epg.parse_time("202612041200 -0130") == NOW + dt.timedelta(hours=1, minutes=30)
    assert epg.parse_time("basura") is None


def test_parse_filters_and_gzip(tmp_path):
    chans = [channel("a", 1000, "M+ LALIGA", tvg="M+ LaLiga HD")]
    for gz in (False, True):
        f = write(tmp_path, GUIDE, gz=gz)
        p = epg.parse_file(f, lambda ch: epg.wanted_ids(chans, ch), WIN, throttle=False)
        assert set(p.channels) == {"M+ LaLiga HD", "La 1 HD", "Otro", "Tarde"}
        assert [x.title[0] for x in p.programmes["M+ LaLiga HD"]] == [
            "Partido & previa",
            "Sin fin",
            "Tercero",
        ]
        assert "Otro" not in p.programmes and p.total_programmes == 7


def test_late_channel_gets_a_second_pass(tmp_path):
    chans = [channel("t", 1000, "CANAL TARDÍO")]
    p = epg.parse_file(write(tmp_path, GUIDE), lambda ch: epg.wanted_ids(chans, ch), WIN, throttle=False)
    assert [x.title[0] for x in p.programmes["Tarde"]] == ["Llega tarde"]


def test_match_levels_and_priority(tmp_path):
    f = write(tmp_path, GUIDE)
    other = write(tmp_path, GUIDE.replace("Telediario", "De la otra guía"), "h.xml")
    chans = [
        channel("a", 1000, "M+ LALIGA 1080P", tvg="M+ LaLiga HD"),  # tvg-id = id
        channel("b", 1001, "LA 1"),  # por nombre
        channel("c", 1002, "OTRO", epg_id="Otro"),  # manual
        channel("d", 1003, "M+ LALIGA", tvg="M+ LaLiga HD", epg_id="-"),  # sin guía a propósito
        channel("e", 1004, "NADA"),
    ]
    guides = [
        (u, epg.parse_file(p, lambda ch: epg.wanted_ids(chans, ch), WIN, throttle=False))
        for u, p in (("primera", f), ("segunda", other))
    ]
    m = epg.match(chans, guides)
    assert (m["a"].id, m["a"].by, m["a"].source) == ("M+ LaLiga HD", "tvg-id", "primera")
    assert (m["b"].id, m["b"].by) == ("La 1 HD", "nombre")
    assert (m["c"].id, m["c"].by) == ("Otro", "epg_id")
    assert "d" not in m and "e" not in m


def test_clean_and_render(tmp_path):
    chans = [channel("a", 1000, "M+ LALIGA", tvg="M+ LaLiga HD"), channel("e", 1001, "SIN GUÍA")]
    p = epg.parse_file(write(tmp_path, GUIDE), lambda ch: epg.wanted_ids(chans, ch), WIN, throttle=False)
    ps = epg.clean(p.programmes["M+ LaLiga HD"], WIN)
    # «Sin fin» acaba donde empieza el siguiente; «Viejo» queda fuera de la ventana
    assert [(x.title[0], x.stop - x.start) for x in ps] == [
        ("Partido & previa", dt.timedelta(hours=2)),
        ("Sin fin", dt.timedelta(hours=1)),
        ("Tercero", dt.timedelta(hours=1)),
    ]
    assert all(a.stop <= b.start for a, b in itertools.pairwise(ps))  # sin solapes y en orden
    items = [LineupItem("1000", "M+ LaLiga", chans[0]), LineupItem("1000.1", "M+ LaLiga (1)", chans[0]),
             LineupItem("1001", "SIN GUÍA", chans[1])]  # fmt: skip
    text = epg.render(items, lambda ch: ps if ch.uid == "a" else None, WIN)
    root = ET.fromstring(text.encode())  # XML válido: sin el carácter de control de la descripción
    progs = root.findall("programme")
    first = next(x for x in progs if x.get("channel") == "1000")
    assert first.get("start") == ts(-1, "+0000")
    cats = [c.text for c in first.findall("category")]
    assert cats == ["Deportes", "Fútbol", "Sports"]
    third = [x for x in progs if x.get("channel") == "1000"][2]
    assert third.find("episode-num").text == "T1 E2" and third.find("new") is not None
    assert [c.text for c in third.findall("category")] == ["Cine", "Movie"]
    assert len([x for x in progs if x.get("channel") == "1000.1"]) == 3  # el subcanal repite la guía
    assert len([x for x in progs if x.get("channel") == "1001"]) >= 28  # relleno de 6 h, 7 días


def test_same_name():
    assert epg.same_name("M+ LaLiga", "M+ LALIGA 1080P **")
    assert not epg.same_name("Sky Sports 16.mx", "SKY SPORTS LALIGA")


def test_guide_in_the_app(tmp_path, m3u_file):
    now = dt.datetime.now(dt.UTC).replace(minute=0, second=0, microsecond=0)
    t = lambda h: (now + dt.timedelta(hours=h)).strftime("%Y%m%d%H%M%S +0000")
    guide = write(
        tmp_path,
        f"""<tv><channel id="M+ LaLiga HD"><display-name>M+ LaLiga</display-name></channel>
<programme start="{t(0)}" stop="{t(2)}" channel="M+ LaLiga HD"><title>El partido</title></programme></tv>""",
    )
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[sources.lists]\nprueba = "{m3u_file.as_posix()}"\n[remux]\nmode = "none"\n'
        f'[epg]\nfirst_delay = 0\nuse_url_tvg = false\nsources = ["{guide.as_posix()}"]\n',
        encoding="utf-8",
    )
    stale = tmp_path / "data" / "epg" / "guia-quitada-0a1b2c3d.xml"  # la copia de una guía que ya no se usa
    stale.parent.mkdir(parents=True)
    stale.write_text("<tv/>", encoding="utf-8")
    with TestClient(create_app(cfg, tmp_path / "data", engine=FakeEngine())) as c:
        for _ in range(100):
            if c.app.state.guide.built_at:
                break
            time.sleep(0.05)
        text = c.get("/xmltv.xml").text
        assert "El partido" in text
        assert not stale.exists() and (stale.parent / "guide.xml.gz").exists()
        lineup = {x["GuideNumber"]: x["GuideName"] for x in c.get("/lineup.json").json()}
        assert lineup["1000"] == "M+ LaLiga"  # nombre bonito de la guía
        chans = c.get("/api/channels").json()
        assert chans[0]["epg"]["id"] == "M+ LaLiga HD" and chans[1]["epg"] is None
        assert c.get("/api/status").json()["epg"]["with_guide"] == 1
        assert c.get("/api/epg/channels", params={"q": "laliga"}).json()[0]["id"] == "M+ LaLiga HD"
        r = c.get("/xmltv.xml", headers={"Accept-Encoding": "gzip"})
        assert "El partido" in r.text  # el cliente lo descomprime


def prog(title, desc=None, start=0.0, hours=1.0, icon=None):
    p = epg.Programme(NOW + dt.timedelta(hours=start), NOW + dt.timedelta(hours=start + hours), (title, None))
    if desc:
        p.fields.append(("desc", {}, desc))
    if icon:
        p.fields.append(("icon", {"src": icon}, None))
    return p


def test_tidy_doblem():
    p = prog("Cupertino T1 E2 · Vik y Bo", "Series,Drama | 2026 | +16 | *6.4/10\n· Sinopsis del episodio.\n"
             "· País: Estados Unidos\n· Reparto: Mike Colter, Rachel Keller.\n· Productora: CBS.")  # fmt: skip
    epg.tidy(p)
    f = {t: (a, x) for t, a, x in p.fields}
    assert p.title[0] == "Cupertino" and f["sub-title"][1] == "Vik y Bo"
    assert f["episode-num"] == ({"system": "xmltv_ns"}, "0.1.")
    assert (
        f["desc"][1] == "Sinopsis del episodio."
        and f["date"][1] == "2026"
        and f["country"][1] == "Estados Unidos"
    )
    assert f["rating"][1] == "+16" and f["star-rating"][1] == "6.4/10"
    assert [x for t, a, x in p.fields if t == "credit"] == ["Mike Colter", "Rachel Keller"]
    # deportes: temporada «T26/27», el programa va tras «·» y DIRECTO pasa a <live/>
    p = prog("DIRECTO Jornada 16: Deportivo - Athletic T26/27 · LALIGA EA SPORTS")
    epg.tidy(p)
    f = {t: x for t, a, x in p.fields}
    assert p.title[0] == "LALIGA EA SPORTS" and f["sub-title"] == "Jornada 16: Deportivo - Athletic"
    assert "live" in f and "episode-num" not in f
    p = prog("Una película normal", "Sin formato de dobleM")
    epg.tidy(p)
    assert p.title[0] == "Una película normal" and p.fields == [("desc", {}, "Sin formato de dobleM")]
    text = epg.render([LineupItem("1", "X", channel("a", 1, "X"))], lambda ch: [p], WIN)
    ET.fromstring(text.encode())


def test_enrich_from_other_guides():
    ps = [
        prog("Soy Leyenda", start=0),
        prog("Jornada 18: Leganés - Ceuta", start=1),
        prog("Otra cosa", start=2),
    ]
    donor = [prog("Soy leyenda: Eto'o", "Desc de la otra", start=0.1, icon="https://i/1.jpg"),
             prog("LaLiga HyperMotion", start=1, icon="https://i/2.jpg"),  # mismo hueco, otro título
             prog("Nada que ver", start=2.2, icon="https://i/3.jpg")]  # fmt: skip
    assert epg.enrich(ps, [donor]) == 2
    icons = [next((a["src"] for t, a, x in p.fields if t == "icon"), None) for p in ps]
    assert icons == ["https://i/1.jpg", "https://i/2.jpg", None]
    assert ("desc", {}, "Desc de la otra") in ps[0].fields


def test_movistar_aliases():
    assert epg.aliases("Acción por M+") == ["M+ Acción"]
    assert "M+ Golf" in epg.aliases("Movistar Golf") and epg.aliases("M+ LALIGA TV 2") == ["M+ LALIGA 2"]
    lk = epg.Lookup({"Estrenos.por.M+.es": epg.GuideChannel("Estrenos.por.M+.es", ["Estrenos por M+"], None)})
    assert lk.find("nombre", {"name": [parse_name("M+ ESTRENOS 1080P").key]}) == {"Estrenos.por.M+.es"}

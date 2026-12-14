"""Guía de programación (F3): descargar guías XMLTV, casar sus canales con los nuestros y escribir la guía
que se da a Plex en /xmltv.xml. Diseño en docs/ARQUITECTURA.md §5.

- Las guías se guardan en /data/epg/ tal cual llegan (gzip o no) y se leen en streaming en un hilo,
  quedándose solo con los programas de los canales que pueden casar.
- Emparejado por fuerza de la clave: epg_id manual > tvg-id = id de la guía > tvg-id = un nombre de la guía
  > nombre del canal = un nombre de la guía. A igual fuerza, gana la guía configurada antes.
- La guía resultante se escribe una vez por construcción (guide.xml y .gz) y se sirve desde disco.
"""

import contextlib
import datetime as dt
import gzip
import hashlib
import io
import logging
import os
import re
import threading
import time
import unicodedata
from bisect import bisect_left
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree.ElementTree import XMLPullParser
from xml.sax.saxutils import escape, quoteattr

import httpx

from . import __version__, net
from .normalize import parse_name, tvg_key
from .state import write_atomic

log = logging.getLogger("acetuner")

UTC = dt.UTC
CHUNK = 256 * 1024
USER_AGENT = f"AceTuner/{__version__} (XMLTV)"
RETRY = [900, 3600]  # tras un fallo al descargar una guía
UNUSED_EVERY = 7 * 24 * 3600  # una guía que no aporta ningún canal se vuelve a mirar cada semana
DESC_MAX = 2000
BAD_BYTES = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
TIME_RE = re.compile(r"^\s*(\d{8,14})\s*([+-]\d{2}:?\d{2})?")
LEVELS = ("epg_id", "tvg-id", "tvg-id≈nombre", "nombre")
FLAGS = ("new", "premiere", "previously-shown", "live")
# Plex clasifica (Deportes, Películas…) mirando categorías en inglés: se añaden junto a las originales
CATEGORY_EN = {
    "deportes": "Sports", "deporte": "Sports", "futbol": "Sports", "fútbol": "Sports",
    "cine": "Movie", "pelicula": "Movie", "película": "Movie", "peliculas": "Movie", "películas": "Movie",
    "noticias": "News", "informativos": "News", "informativo": "News",
    "infantil": "Children", "series": "Series", "serie": "Series", "documental": "Documentary",
}  # fmt: skip


class TooBig(Exception):
    pass


# ---------------------------------------------------------------- lectura


@dataclass
class GuideChannel:
    id: str
    names: list[str]
    icon: str | None


@dataclass
class Programme:
    start: dt.datetime
    stop: dt.datetime | None
    title: tuple[str, str | None]  # (texto, lang)
    fields: list[tuple[str, dict, str | None]] = field(default_factory=list)  # (etiqueta, atributos, texto)


@dataclass
class Parsed:
    channels: dict[str, GuideChannel] = field(default_factory=dict)
    programmes: dict[str, list[Programme]] = field(default_factory=dict)
    total_programmes: int = 0


def parse_time(s: str | None) -> dt.datetime | None:
    m = TIME_RE.match(s or "")
    if not m:
        return None
    digits = m.group(1).ljust(14, "0")[:14]
    try:
        t = dt.datetime.strptime(digits, "%Y%m%d%H%M%S")
    except ValueError:
        return None
    off = (m.group(2) or "+0000").replace(":", "")
    sign = -1 if off[0] == "-" else 1
    tz = dt.timezone(sign * dt.timedelta(hours=int(off[1:3]), minutes=int(off[3:5])))
    return t.replace(tzinfo=tz).astimezone(UTC)


def _text(el) -> str | None:
    t = (el.text or "").strip()
    return t or None


def _programme(el) -> Programme | None:
    start = parse_time(el.get("start"))
    title = el.find("title")
    if start is None or title is None or not _text(title):
        return None
    p = Programme(start, parse_time(el.get("stop")), (_text(title), title.get("lang")))
    for child in el:
        tag = child.tag
        if tag in ("sub-title", "desc"):
            if text := _text(child):
                if tag == "desc" and len(text) > DESC_MAX:
                    text = text[: DESC_MAX - 1].rstrip() + "…"
                p.fields.append((tag, {"lang": child.get("lang")}, text))
        elif tag in ("category", "date"):
            if text := _text(child):
                p.fields.append((tag, {"lang": child.get("lang")} if tag == "category" else {}, text))
        elif tag == "episode-num":
            if text := _text(child):
                p.fields.append((tag, {"system": child.get("system")}, text))
        elif tag == "icon" and child.get("src") and not any(f[0] == "icon" for f in p.fields):
            p.fields.append(("icon", {"src": child.get("src")}, None))
        elif tag == "rating":
            value = child.find("value")
            if value is not None and _text(value):
                p.fields.append(("rating", {"system": child.get("system")}, _text(value)))
        elif tag in FLAGS:
            p.fields.append((tag, {}, None))
    if not any(f[0] == "category" for f in p.fields):
        p.fields += [("category", {"lang": "es"}, c) for c in categories_in_desc(p)]
    tidy(p)
    return p


DESC_CATS = re.compile(r"^([^|\n]{2,80}?)\s*\|")


def categories_in_desc(p: Programme) -> list[str]:
    """dobleM no da <category>: la pone al principio de la descripción, «Deportes,Fútbol | 2026 | TP»."""
    desc = next((t for tag, _, t in p.fields if tag == "desc"), None)
    m = DESC_CATS.match(desc or "")
    if not m:
        return []
    cats = [c.strip() for c in m.group(1).split(",") if c.strip()]
    return cats if all(len(c) <= 30 and not any(ch.isdigit() for ch in c) for c in cats) else []


# ---------------------------------------------------------------- arreglos de dobleM

# «Serie T1 E2 · Título del episodio». En deportes la temporada es «T26/27» y tras «·» va el programa:
# «DIRECTO Jornada 16: Deportivo - Athletic T26/27 · LALIGA EA SPORTS».
DOBLEM_TITLE = re.compile(
    r"^(?P<left>.+?) T(?P<season>\d+(?:/\d+)?)(?: ?E(?P<ep>\d+))?(?: · (?P<right>.+))?$"
)
LIVE_PREFIX = re.compile(r"^DIRECTO\s+")
YEAR = re.compile(r"^(19|20)\d\d$")
STARS = re.compile(r"^\*(\d+(?:[.,]\d+)?)/10$")
AGE = re.compile(r"^(TP|\+?\d{1,2}|[A-Z]{1,3})$")
CREDIT_ROLES = {"dirección": "director", "reparto": "actor", "guion": "writer", "producción": "producer",
                "música": "composer", "presenta": "presenter"}  # fmt: skip
CREDITS_ORDER = ("director", "actor", "writer", "producer", "composer", "presenter")


def _set(p: Programme, tag: str, attrs: dict, text: str | None):
    if not any(f[0] == tag for f in p.fields):
        p.fields.append((tag, attrs, text))


def tidy(p: Programme):
    """dobleM mete temporada y episodio en el título y año, edad, nota y reparto en la descripción:
    Plex no los ve ahí. Se pasan a sus etiquetas XMLTV y la descripción se queda con la sinopsis."""
    title, lang = p.title
    if m := LIVE_PREFIX.match(title):
        title = title[m.end() :]
        _set(p, "live", {}, None)
    if m := DOBLEM_TITLE.match(title):
        left, season, ep, right = m["left"].strip(), m["season"], m["ep"], m["right"]
        sub = None
        if "/" in season or len(season) >= 4:  # temporada deportiva: no es una serie
            title, sub, season_n = (right, left, None) if right else (left, None, None)
        else:
            title, sub, season_n = left, right, int(season)
        if sub:
            _set(p, "sub-title", {"lang": lang}, sub.strip())
        if season_n or ep:
            s_part = str(season_n - 1) if season_n else ""
            e_part = str(int(ep) - 1) if ep else ""
            _set(p, "episode-num", {"system": "xmltv_ns"}, f"{s_part}.{e_part}.")
    p.title = (title.strip() or p.title[0], lang)

    i = next((k for k, f in enumerate(p.fields) if f[0] == "desc"), None)
    if i is None:
        return
    _, attrs, desc = p.fields[i]
    lines = [x.strip() for x in desc.split("\n") if x.strip()]
    if not lines or not any(x.startswith("·") for x in lines[1:]):
        return
    if "|" in lines[0]:
        for part in [x.strip() for x in lines[0].split("|")[1:]]:
            if YEAR.match(part):
                _set(p, "date", {}, part)
            elif m := STARS.match(part):
                _set(p, "star-rating", {}, m[1].replace(",", ".") + "/10")
            elif AGE.match(part):
                _set(p, "rating", {"system": "ES"}, part)
        lines = lines[1:]
    body = []
    for line in lines:
        line = line.lstrip("·").strip()
        key, sep, value = line.partition(":")
        role = CREDIT_ROLES.get(key.strip().casefold()) if sep and len(key) < 20 else None
        if role:
            for name in value.strip().rstrip(".").split(","):
                if name.strip():
                    p.fields.append(("credit", {"role": role}, name.strip()))
        elif sep and key.strip().casefold() == "país":
            _set(p, "country", {}, value.strip().rstrip("."))
        elif sep and len(key) < 20 and key.strip().casefold() in ("productora",):
            continue
        else:
            body.append(line)
    if body:
        p.fields[i] = ("desc", attrs, "\n".join(body))
    else:
        del p.fields[i]


# ---------------------------------------------------------------- imágenes de otras guías


def _key(s: str) -> str:
    s = unicodedata.normalize("NFD", s.casefold())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join(re.findall(r"[a-z0-9]+", s))


def same_show(a: str, b: str) -> bool:
    """El mismo programa con el título escrito a su manera en cada guía."""
    ka, kb = _key(a), _key(b)
    if not ka or not kb:
        return False
    if ka in kb or kb in ka:
        return True
    ta, tb = set(ka.split()), set(kb.split())
    return len(ta & tb) / len(ta | tb) >= 0.5


SLOT = dt.timedelta(minutes=2)


def enrich(
    ps: list[Programme], donors: list[list[Programme]], slack: dt.timedelta = dt.timedelta(minutes=15)
) -> int:
    """Pone a cada programa sin imagen la del mismo programa en otra guía (misma hora, mismo título),
    y su descripción si no tiene. Devuelve cuántos ganaron imagen."""
    pool = sorted((q for d in donors for q in d), key=lambda q: q.start)
    starts = [q.start for q in pool]
    gained = 0
    for p in ps:
        has_icon = any(f[0] == "icon" for f in p.fields)
        has_desc = any(f[0] == "desc" for f in p.fields)
        if has_icon and has_desc:
            continue
        k = bisect_left(starts, p.start - slack)
        best = None
        while k < len(pool) and pool[k].start <= p.start + slack:
            q = pool[k]
            titles = [p.title[0]] + [t for tag, _, t in p.fields if tag == "sub-title" and t]
            closer = best is None or abs(q.start - p.start) < abs(best.start - p.start)
            # el mismo hueco (empieza y acaba igual) en el mismo canal es el mismo programa aunque cada guía
            # lo titule a su manera: «Jornada 18: Leganés - Ceuta» frente a «LaLiga HyperMotion»
            same_slot = abs(q.start - p.start) <= SLOT and q.stop is not None and abs(q.stop - p.stop) <= SLOT
            if closer and (same_slot or any(same_show(t, q.title[0]) for t in titles)):
                best = q
            k += 1
        if best is None:
            continue
        if not has_icon and (icon := next((f for f in best.fields if f[0] == "icon"), None)):
            p.fields.append(icon)
            gained += 1
        if not has_desc and (desc := next((f for f in best.fields if f[0] == "desc"), None)):
            p.fields.append(desc)
    return gained


def same_name(guide_name: str, own: str) -> bool:
    """El nombre de la guía es el mismo canal, solo que mejor escrito (mayúsculas, tildes, «HD»)."""
    a, b = parse_name(guide_name), parse_name(own)
    return bool(a.key) and a.key == b.key


def _chunks(path: Path, max_bytes: int, throttle: bool) -> Iterable[bytes]:
    with path.open("rb") as raw:
        magic = raw.read(2)
        raw.seek(0)
        f = gzip.GzipFile(fileobj=raw) if magic == b"\x1f\x8b" else raw
        total = 0
        while chunk := f.read(CHUNK):
            total += len(chunk)
            if total > max_bytes:
                raise TooBig(f"más de {max_bytes // 2**20} MB descomprimido")
            yield BAD_BYTES.sub(b"", chunk)  # un carácter de control haría fallar la guía entera
            if throttle:
                time.sleep(0.005)  # suelta el GIL: el vídeo pasa por el bucle de asyncio


def _lower_priority():
    # solo Linux: el hilo de la guía cede la CPU a ffmpeg, aceclient y Plex
    with contextlib.suppress(AttributeError, OSError):
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)


def parse_file(
    path: Path,
    want: Callable[[dict[str, GuideChannel]], set[str]],
    window: tuple[dt.datetime, dt.datetime],
    max_bytes: int = 500 * 2**20,
    throttle: bool = True,
) -> Parsed:
    """Primera pasada: los canales (para al llegar al primer programa). Luego `want(canales)` dice qué ids
    interesan y la segunda pasada guarda solo sus programas en `window`. Un canal que aparece tras los
    programas provoca una pasada más."""
    out = Parsed()
    begin, end = window

    def channel(el):
        names = [t for d in el.findall("display-name") if (t := _text(d))]
        icon = el.find("icon")
        out.channels.setdefault(
            el.get("id"), GuideChannel(el.get("id"), names, icon.get("src") if icon is not None else None)
        )

    def scan(wanted: set[str] | None, only_channels: bool):
        parser = XMLPullParser(events=("end",))
        late = False
        for chunk in _chunks(path, max_bytes, throttle):
            parser.feed(chunk)
            for _, el in parser.read_events():
                if el.tag == "channel" and el.get("id"):
                    if el.get("id") not in out.channels and wanted is not None:
                        late = True
                    channel(el)
                    el.clear()
                elif el.tag == "programme":
                    if only_channels:
                        return False
                    out.total_programmes += 1
                    cid = el.get("channel")
                    if wanted is not None and cid in wanted:
                        p = _programme(el)
                        if p and p.start < end and (p.stop or p.start + dt.timedelta(hours=24)) > begin:
                            out.programmes.setdefault(cid, []).append(p)
                    el.clear()
        parser.close()
        return late

    scan(None, only_channels=True)
    wanted = want(out.channels)
    if scan(wanted, only_channels=False):
        more = want(out.channels) - wanted
        if more:
            out.programmes = {k: v for k, v in out.programmes.items() if k in wanted}
            out.total_programmes = 0
            scan(wanted | more, only_channels=False)
    return out


# ---------------------------------------------------------------- emparejado


@dataclass
class Match:
    source: str
    id: str
    by: str
    programmes: int
    alternatives: list[str] = field(default_factory=list)
    donors: list[tuple[str, str]] = field(default_factory=list)  # el mismo canal en otras guías: (guía, id)

    def view(self):
        return {"source": self.source, "id": self.id, "by": self.by, "programmes": self.programmes,
                "alternatives": self.alternatives}  # fmt: skip


# Otras formas de llamar a los canales de Movistar en las guías (epgshare): «Acción por M+», «Movistar Golf»,
# «M+ LALIGA TV 2», «#Vamos». Se buscan también como «M+ Acción», «M+ Golf», «M+ LaLiga 2», «M+ Vamos».
ALIASES = (
    (re.compile(r"^(.+?) por M\+$", re.IGNORECASE), r"M+ \1"),
    (re.compile(r"^Movistar (?!Plus)(.+)$", re.IGNORECASE), r"M+ \1"),
    (re.compile(r"^(M\+ LaLiga) TV\b(.*)$", re.IGNORECASE), r"\1\2"),
    (re.compile(r"^#(Vamos.*)$", re.IGNORECASE), r"M+ \1"),
    (re.compile(r"^Movistar (.+?) 1$", re.IGNORECASE), r"M+ \1"),  # «Movistar Deportes 1» = «M+ Deportes»
    (re.compile(r"^Movistar Plus\+?$", re.IGNORECASE), "Movistar Plus"),
    (re.compile(r"^laSexta(.*)$"), r"La Sexta\1"),
    (re.compile(r"^Canal (HISTORIA|Historia)$"), r"\1"),
)


def aliases(name: str) -> list[str]:
    return [rx.sub(to, name).strip() for rx, to in ALIASES if rx.match(name)]


class Lookup:
    """Índices de los canales de una guía para buscar por cada clave."""

    def __init__(self, channels: dict[str, GuideChannel]):
        self.ids = set(channels)
        self.by_tvg: dict[str, set[str]] = {}
        self.by_name_tvg: dict[str, set[str]] = {}
        self.by_name: dict[str, set[str]] = {}
        for c in channels.values():
            if k := tvg_key(c.id):
                self.by_tvg.setdefault(k, set()).add(c.id)
            for n in c.names:
                if k := tvg_key(n):
                    self.by_name_tvg.setdefault(k, set()).add(c.id)
                for alias in (n, *aliases(n)):
                    if k := parse_name(alias).key:
                        self.by_name.setdefault(k, set()).add(c.id)

    def find(self, level: str, keys: dict[str, list[str]]) -> set[str]:
        if level == "epg_id":
            found = set()
            for e in keys["epg_id"]:
                found |= {e} if e in self.ids else self.by_tvg.get(tvg_key(e) or "", set())
            return found
        if level == "tvg-id":
            return set().union(*(self.by_tvg.get(k, set()) for k in keys["tvg"]))
        if level == "tvg-id≈nombre":
            return set().union(*(self.by_name_tvg.get(k, set()) for k in keys["tvg"]))
        return set().union(*(self.by_name.get(k, set()) for k in keys["name"]))


def channel_keys(channel) -> dict[str, list[str]]:
    """Claves de un canal lógico: su epg_id manual y los tvg-id y nombres de sus variantes (las de ahora
    antes que las fantasma, las más repetidas primero)."""
    current = [v for v in channel.variants if not v.ghost] or channel.variants

    def ordered(values):
        counts = {}
        for v in values:
            if v:
                counts[v] = counts.get(v, 0) + 1
        return sorted(counts, key=lambda k: -counts[k])

    epg = channel.epg_id
    return {
        "epg_id": [epg] if epg and epg != "-" else [],
        "tvg": ordered([tvg_key(v.entry.tvg_id) for v in current] + [tvg_key(channel.tvg_id)]),
        "name": ordered([v.name.key for v in current] + [parse_name(channel.name).key]),
    }


def wanted_ids(channels, channels_index: dict[str, GuideChannel]) -> set[str]:
    lk = Lookup(channels_index)
    out = set()
    for c in channels:
        if c.epg_id == "-":
            continue
        keys = channel_keys(c)
        for level in LEVELS:
            out |= lk.find(level, keys)
    return out


def match(channels, guides: list[tuple[str, Parsed]]) -> dict[str, Match]:
    """{uid: Match} con la guía de cada canal lógico. Solo cuenta un canal de guía con programas."""
    lookups = [(name, Lookup(p.channels), p) for name, p in guides]
    out = {}
    for c in channels:
        if c.epg_id == "-":
            continue
        keys = channel_keys(c)
        found = None
        for level in LEVELS:
            for name, lk, parsed in lookups:
                cands = [i for i in lk.find(level, keys) if parsed.programmes.get(i)]
                if cands:
                    order = list(parsed.channels)
                    cands.sort(key=lambda i: (-len(parsed.programmes[i]), order.index(i)))
                    found = Match(name, cands[0], level, len(parsed.programmes[cands[0]]), cands[1:])
                    break
            if found:
                break
        if c.epg_id and c.epg_id != "-" and (not found or found.by != "epg_id"):
            log.warning("guía: %s %s: no hay guía con epg_id %r", c.number, c.name, c.epg_id)
        if found:
            # el mismo canal en las demás guías, para sacar de ahí imágenes y descripciones que falten
            for name, lk, parsed in lookups:
                if name == found.source:
                    continue
                for level in LEVELS:
                    cands = [i for i in lk.find(level, keys) if parsed.programmes.get(i)]
                    if cands:
                        found.donors.append((name, max(cands, key=lambda i: len(parsed.programmes[i]))))
                        break
            out[c.uid] = found
    return out


# ---------------------------------------------------------------- escritura


def clean(programmes: list[Programme], window: tuple[dt.datetime, dt.datetime]) -> list[Programme]:
    """Ordenados, sin huecos de `stop`, sin repetidos ni solapes, y dentro de la ventana."""
    begin, end = window
    ps = sorted(programmes, key=lambda p: p.start)
    out: list[Programme] = []
    for i, p in enumerate(ps):
        if out and p.start == out[-1].start:
            continue
        stop = p.stop
        if stop is None:
            nxt = next((q.start for q in ps[i + 1 :] if q.start > p.start), None)
            if nxt is None:
                continue
            stop = nxt
        if out and out[-1].stop > p.start:
            out[-1].stop = p.start
            if out[-1].stop <= out[-1].start:
                out.pop()
        if stop > p.start:
            out.append(Programme(p.start, stop, p.title, p.fields))
    return [p for p in out if p.stop > begin and p.start < end]


def _ts(t: dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y%m%d%H%M%S +0000")


def _x(s: str) -> str:
    return escape(BAD_XML.sub("", s))


def _attrs(d: dict) -> str:
    return "".join(f" {k}={quoteattr(BAD_XML.sub('', v))}" for k, v in d.items() if v)


def _programme_xml(p: Programme, channel_id: str) -> list[str]:
    out = [
        f"  <programme start={quoteattr(_ts(p.start))} stop={quoteattr(_ts(p.stop))} channel={quoteattr(channel_id)}>"
    ]
    out.append(f"    <title{_attrs({'lang': p.title[1]})}>{_x(p.title[0])}</title>")
    order = ("sub-title", "desc", "credits", "date", "category", "icon", "country", "episode-num", *FLAGS, "rating",
             "star-rating")  # fmt: skip
    english = set()
    for tag in order:
        if tag == "credits":
            credits = [(attrs["role"], text) for t, attrs, text in p.fields if t == "credit"]
            if credits:
                out.append("    <credits>")
                for role in CREDITS_ORDER:
                    out += [f"      <{role}>{_x(name)}</{role}>" for r, name in credits if r == role]
                out.append("    </credits>")
            continue
        for t, attrs, text in p.fields:
            if t != tag:
                continue
            if tag == "icon":
                out.append(f"    <icon{_attrs(attrs)}/>")
            elif tag in ("rating", "star-rating"):
                out.append(f"    <{tag}{_attrs(attrs)}><value>{_x(text)}</value></{tag}>")
            elif tag in FLAGS:
                out.append(f"    <{tag}/>")
            else:
                out.append(f"    <{tag}{_attrs(attrs)}>{_x(text)}</{tag}>")
            if tag == "category" and (en := CATEGORY_EN.get(text.casefold())):
                english.add(en)
        if tag == "category":
            for en in sorted(english):
                out.append(f'    <category lang="en">{en}</category>')
    out.append("  </programme>")
    return out


def _filler(name: str, channel_id: str, window: tuple[dt.datetime, dt.datetime]) -> list[str]:
    """Bloques de 6 h con el nombre del canal, para que Plex muestre algo en canales sin guía."""
    begin, end = window
    start = begin.replace(hour=begin.hour - begin.hour % 6, minute=0, second=0, microsecond=0)
    out = []
    while start < end:
        stop = start + dt.timedelta(hours=6)
        out += [f"  <programme start={quoteattr(_ts(start))} stop={quoteattr(_ts(stop))} channel={quoteattr(channel_id)}>",
                f'    <title lang="es">{_x(name)}</title>', "  </programme>"]  # fmt: skip
        start = stop
    return out


def render(items, programmes_of: Callable[[object], list[Programme] | None], window) -> str:
    """XMLTV para Plex: id de canal = número del lineup (también los subcanales N.k)."""
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<tv generator-info-name="AceTuner">']
    for it in items:
        out.append(f"  <channel id={quoteattr(it.number)}>")
        out.append(f"    <display-name>{_x(it.name)}</display-name>")
        out.append(f"    <display-name>{it.number}</display-name>")
        if it.channel.logo:
            out.append(f"    <icon src={quoteattr(it.channel.logo)}/>")
        out.append("  </channel>")
    for it in items:
        ps = programmes_of(it.channel)
        if ps:
            for p in ps:
                out += _programme_xml(p, it.number)
        else:
            out += _filler(it.channel.name, it.number, window)
    out.append("</tv>")
    return "\n".join(out) + "\n"


def write_guide(directory: Path, text: str):
    data = text.encode("utf-8")
    write_atomic(directory / "guide.xml", text)
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        gz.write(data)
    tmp = directory / ".guide.xml.gz.part"
    tmp.write_bytes(buf.getvalue())
    os.replace(tmp, directory / "guide.xml.gz")


# ---------------------------------------------------------------- descarga


def slug(url: str) -> str:
    base = re.sub(r"[^A-Za-z0-9]+", "-", url.rsplit("/", 1)[-1])[:40].strip("-") or "guia"
    return f"{base}-{hashlib.sha1(url.encode()).hexdigest()[:8]}"


async def download(client: httpx.AsyncClient, url: str, dest: Path, meta: dict, max_bytes: int,
                   total_timeout: float = 300, guard: bool = False) -> bool:  # fmt: skip
    """Descarga `url` a `dest` si cambió (ETag / Last-Modified). True si hay copia nueva en `dest.part`."""
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    if dest.exists():  # noqa: ASYNC240 - un stat, despreciable
        if meta.get("etag"):
            headers["If-None-Match"] = meta["etag"]
        if meta.get("last_modified"):
            headers["If-Modified-Since"] = meta["last_modified"]
    part = dest.with_name(dest.name + ".part")
    deadline = time.monotonic() + total_timeout
    timeout = httpx.Timeout(15.0, read=60.0)
    async with net.stream(client, url, guard=guard, headers=headers, timeout=timeout) as r:
        if r.status_code == 304:
            return False
        r.raise_for_status()
        total = 0
        with part.open("wb") as f:
            async for chunk in r.aiter_raw():
                total += len(chunk)
                if total > max_bytes:
                    raise TooBig(f"más de {max_bytes // 2**20} MB")
                if time.monotonic() > deadline:
                    raise TimeoutError(f"más de {total_timeout:.0f} s descargando")
                f.write(chunk)
    meta["etag"] = r.headers.get("etag")
    meta["last_modified"] = r.headers.get("last-modified")
    meta["size"] = total
    return True


def validate(part: Path, max_bytes: int) -> int:
    """Lee la copia descargada entera; devuelve cuántos programas trae (0 = no vale)."""
    p = parse_file(part, lambda chans: set(), (dt.datetime.min.replace(tzinfo=UTC),) * 2, max_bytes)
    return p.total_programmes


def window(settings, now: dt.datetime | None = None) -> tuple[dt.datetime, dt.datetime]:
    now = now or dt.datetime.now(UTC)
    e = settings["epg"]
    return now - dt.timedelta(hours=float(e["past_hours"])), now + dt.timedelta(days=float(e["days"]))


def split_urls(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(u.strip() for v in values for u in (v or "").split(",") if u.strip()))

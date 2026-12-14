"""Guía XMLTV para Plex. F1: solo relleno (bloques de 6 h con el nombre del canal), con id = número
de canal, que Plex empareja solo con el GuideNumber del lineup. F3 la llenará con la programación real
en la misma URL, sin tener que reconfigurar Plex."""

import datetime as dt
import itertools
from xml.sax.saxutils import escape, quoteattr

BLOCK_HOURS = 6
DAYS = 3


def _ts(t: dt.datetime) -> str:
    return t.strftime("%Y%m%d%H%M%S %z")


def build(items, now: dt.datetime | None = None) -> str:
    """`items`: el lineup (canales y subcanales, ver catalog.lineup)."""
    now = now or dt.datetime.now().astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    blocks = [start + dt.timedelta(hours=BLOCK_HOURS * i) for i in range(DAYS * 24 // BLOCK_HOURS + 1)]
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<tv generator-info-name="AceTuner">']
    for it in items:
        out.append(f"  <channel id={quoteattr(it.number)}>")
        out.append(f"    <display-name>{escape(it.name)}</display-name>")
        out.append(f"    <display-name>{it.number}</display-name>")
        if it.channel.logo:
            out.append(f"    <icon src={quoteattr(it.channel.logo)}/>")
        out.append("  </channel>")
    for it in items:
        for a, b in itertools.pairwise(blocks):
            out.append(f'  <programme start="{_ts(a)}" stop="{_ts(b)}" channel={quoteattr(it.number)}>')
            out.append(f'    <title lang="es">{escape(it.channel.name)}</title>')
            out.append("  </programme>")
    out.append("</tv>")
    return "\n".join(out) + "\n"

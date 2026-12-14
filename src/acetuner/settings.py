"""Ajustes de config.toml, con valores por defecto, y recarga cuando cambia el fichero."""

import copy
import json
import logging
import os
import shutil
import sys
import tomllib
from pathlib import Path

from .state import write_json

log = logging.getLogger("acetuner")

DEFAULT_REMUX_ARGS = [
    "-hide_banner", "-loglevel", "warning",
    "-fflags", "+genpts+discardcorrupt",
    "-probesize", "1000000", "-analyzeduration", "1000000",
    "-f", "mpegts", "-i", "pipe:0",
    "-map", "0:v:0?", "-map", "0:a?", "-c", "copy", "-sn", "-dn",
    "-muxdelay", "0", "-muxpreload", "0", "-flush_packets", "1",
    "-mpegts_flags", "+resend_headers",
    "-f", "mpegts", "pipe:1",
]  # fmt: skip

DEFAULTS = {
    "server": {
        "port": 5004,
        # "" = se deduce de la cabecera Host de cada petición
        "base_url": "",
        "device_name": "AceTuner",
        # cambiarlo obliga a quitar y volver a añadir el sintonizador en Plex
        "tuner_count": 2,
        "log_level": "info",
        # nombres con punto (p. ej. "nas.casa.lan") desde los que se puede cambiar algo en la interfaz;
        # IPs, "localhost" y nombres sin punto ya valen
        "allowed_hosts": [],
        # contraseña para cambiar cosas en la interfaz ("" = cualquiera de la LAN puede);
        # la variable de entorno ACETUNER_PASSWORD manda sobre esto
        "password": "",
        # true = las listas y guías que no son de config.toml, y las direcciones IPTV, pueden apuntar a
        # esta misma máquina (127.0.0.1, localhost) o a enlace local (169.254.x). Ver net.py
        "allow_loopback": False,
    },
    "sources": {
        "refresh_every": 1800.0,
        # nombre = URL o ruta de una M3U con canales de Ace (P2P) o IPTV (http/https)
        "lists": {},
        # listas que solo dan variantes de respaldo a canales que ya hay (no crean canales)
        "backup": [],
    },
    "channels": {
        "first_number": 1000,
        # qué canales entran en Plex: "all" = todos, "rules" = los que cumplan las reglas, "none" = ninguno
        # (en todos los casos manda lo que se active o desactive a mano en cada canal)
        "entry": "rules",
        # reglas de config.toml, por grupo (subcadena, sin distinguir mayúsculas ni acentos); las de la web,
        # en /data/settings.json, se suman a estas
        "include_groups": [],
        "exclude_groups": [],
        # grupos "escaparate" que repiten canales de otros: no se usan como grupo del canal. Se detectan solos
        # (catalog.detect_showcase); aquí se añaden los que se escapen
        "showcase_groups": [],
        # cómo llegan a Plex las variantes de un canal: "backup" = un canal que salta solo a la siguiente
        # si una falla; "separate" = cada variante es un canal (N.1, N.2…), fija y sin saltos.
        # Es lo de por defecto: cada canal puede ir distinto (variant_mode en su ficha)
        "variants": "backup",
        "variants_max": 3,  # en "separate", canales por canal como mucho
    },
    "tune": {
        # segundos para que un canal dé vídeo antes de responder 503 a Plex
        "timeout": 20.0,
        # segundos sin bytes del motor a mitad de emisión antes de cortar
        "stall_close": 30.0,
        # si una variante no da vídeo en estos segundos se abre también la siguiente
        "hedge_after": 4.0,
        # variantes abriéndose a la vez como mucho
        "max_parallel": 2,
        # salir y volver a entrar a un canal en este plazo (s) = quiero otra variante...
        "retune_window": 120.0,
        # ...si la anterior llegó a dar al menos estos segundos de vídeo...
        "retune_min_served": 5.0,
        # ...y la que se veía queda apartada este tiempo (s)
        # (no se aparta si es la única que parece viva: el canal se quedaría sin nada que abrir)
        "retune_veto": 300.0,
        # qué se prueba antes cuando un canal tiene de los dos tipos: "iptv" o "p2p"
        "prefer": "iptv",
        # cada cuánto se pregunta al motor qué canales están vivos, y se comprueban los IPTV (0 = nunca)
        "live_every": 300.0,
        # solo para medir cuánto espera Plex: retrasa el primer byte
        "debug_first_byte_delay": 0.0,
    },
    "epg": {
        "enabled": True,
        # guías XMLTV (URL o ruta), por orden de preferencia; luego las que anuncian las listas (url-tvg)
        "sources": [],
        "use_url_tvg": True,
        # guías (URL) que no se descargan aunque las anuncie una lista
        "ignored": [],
        # segundos entre descargas de cada guía; la primera construcción, `first_delay` s tras arrancar
        "refresh_every": 43200.0,
        "first_delay": 120.0,
        # ventana de la guía que se da a Plex
        "days": 7,
        "past_hours": 2,
        # nombre del canal de la guía (si casó por id) como nombre automático
        "names": True,
        "max_download_mb": 150,
        "max_xml_mb": 500,
    },
    "vpn": {
        # cada cuánto (s) se mira si se sale por Cloudflare WARP; 0 = nunca
        "check_every": 600.0,
        "first_delay": 15.0,
        "trace_url": "https://www.cloudflare.com/cdn-cgi/trace",
    },
    "remux": {
        # "ffmpeg" o "none" (pasa los bytes tal cual, para diagnosticar)
        "mode": "ffmpeg",
        "ffmpeg": "ffmpeg",
        "args": DEFAULT_REMUX_ARGS,
        # ritmo: a Plex le llega una ráfaga inicial de `pace_burst` s de vídeo y el resto a velocidad normal
        # (hasta `pace_catchup`× para recuperar tras un parón); lo que el motor lleva de adelanto cubre sus
        # parones cortos. Solo con mode = "ffmpeg" y canales de Ace; false = todo según llega, a ráfagas
        # apagado por defecto: con la ráfaga corta Plex tarda más en arrancar y, tras un corte, el relleno a
        # pace_catchup× alarga el «almacenando en búfer»; sin ritmo Plex recibe de golpe lo que llega
        "pace": False,
        "pace_burst": 2.5,
        "pace_catchup": 1.5,
    },
    "engine": {
        # el aceclient instalado junto a AceTuner (mismo Python)
        "command": [sys.executable, "-m", "aceclient"],
        "port": 6878,
    },
    # se pasa tal cual al config.toml de aceclient
    "aceclient": {},
}


def merge(base, over):
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k != "lists":
            out[k] = merge(out[k], v)
        else:
            out[k] = v
    return out


EMPTY_WEB = {
    "version": 1,
    "values": {},
    "lists": {"added": {}, "off": [], "order": [], "backup": []},
    "epg": {"added": [], "ignored": []},
    # [{"action": "include"|"exclude", "field": "group"|"name"|"list"|"guide", "value": "…"}]
    "rules": [],
}


def file_rules(file: dict) -> list[dict]:
    """include_groups / exclude_groups de config.toml como reglas (solo lectura en la web)."""
    ch = file["channels"]
    return [{"action": a, "field": "group", "value": v} for a, k in (("include", "include_groups"),
            ("exclude", "exclude_groups")) for v in ch.get(k) or []]  # fmt: skip


def empty_web() -> dict:
    return copy.deepcopy(EMPTY_WEB)


def compose_lists(file_lists: dict, web_lists: dict) -> dict[str, str]:
    """Listas efectivas, en orden de preferencia: las de config.toml y las añadidas en la web,
    con el orden de la web delante y sin las desactivadas."""
    all_lists = dict(file_lists)
    for name, url in web_lists.get("added", {}).items():
        all_lists.setdefault(name, url)  # mismo nombre en config.toml: manda el fichero
    order = [n for n in web_lists.get("order", []) if n in all_lists]
    names = order + [n for n in all_lists if n not in order]
    off = set(web_lists.get("off", []))
    return {n: all_lists[n] for n in names if n not in off}


def compose(file: dict, web: dict) -> dict:
    """DEFAULTS + config.toml (`file`) con la capa de la interfaz (/data/settings.json) encima."""
    out = merge(file, web.get("values", {}))
    out["channels"]["rules"] = [*file_rules(file), *web.get("rules", [])]
    out["sources"]["lists"] = compose_lists(file["sources"]["lists"], web.get("lists", {}))
    out["sources"]["backup"] = list(dict.fromkeys([*file["sources"].get("backup", []),
                                                   *web.get("lists", {}).get("backup", [])]))  # fmt: skip
    added = [u for u in web.get("epg", {}).get("added", []) if u not in file["epg"]["sources"]]
    out["epg"]["sources"] = [*file["epg"]["sources"], *added]
    out["epg"]["ignored"] = [*file["epg"].get("ignored", []), *web.get("epg", {}).get("ignored", [])]
    return out


class Settings:
    """config.toml leído sobre DEFAULTS, más la capa de la interfaz (/data/settings.json).
    `reload_if_changed()` vuelve a leer config.toml por mtime; la capa solo la escribe este proceso."""

    def __init__(self, path: Path | None, overlay_path: Path | None = None):
        self.path = Path(path) if path else None
        self.overlay_path = Path(overlay_path) if overlay_path else None
        self.mtime = None
        self.file = copy.deepcopy(DEFAULTS)
        self.web = self._load_web()
        self.data = compose(self.file, self.web)
        self.reload_if_changed(force=True)

    def __getitem__(self, key):
        return self.data[key]

    def _load_web(self) -> dict:
        p = self.overlay_path
        if not p or not p.exists():
            return empty_web()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            web = empty_web()
            from .webconfig import VALUES  # aquí: webconfig importa este módulo

            values = data.get("values") or {}  # fuera las claves que ya no existen (p. ej. subchannels)
            web["values"] = {
                sec: kept for sec, keys in values.items()
                if (kept := {k: v for k, v in keys.items() if (sec, k) in VALUES})
            }  # fmt: skip
            web["lists"].update(data.get("lists") or {})
            web["epg"].update(data.get("epg") or {})
            web["rules"] = data.get("rules") or []
            return web
        except (ValueError, OSError, AttributeError) as e:
            log.error("%s no es válido (%s): se aparta a .bad y se sigue sin él", p, e)
            shutil.copyfile(p, p.with_name(p.name + ".bad"))
            return empty_web()

    def save_web(self, web: dict):
        self.web = web
        if self.overlay_path:
            write_json(self.overlay_path, web)
        self.data = compose(self.file, web)

    def password(self) -> str:
        return os.environ.get("ACETUNER_PASSWORD") or str(self.file["server"].get("password") or "")

    def guarded_lists(self) -> set[str]:
        """Las listas que no pueden apuntar a esta máquina: las que no vienen de config.toml."""
        if self.file["server"].get("allow_loopback"):
            return set()
        return set(self.data["sources"]["lists"]) - set(self.file["sources"]["lists"])

    def guarded_guide(self, url: str) -> bool:
        """Lo mismo para una guía: las de la interfaz y las que anuncian las listas."""
        return not self.file["server"].get("allow_loopback") and url not in self.file["epg"]["sources"]

    def lists_view(self) -> list[dict]:
        file_lists = self.file["sources"]["lists"]
        everything = compose_lists(file_lists, {**self.web["lists"], "off": []})
        off = set(self.web["lists"]["off"])
        backup = set(self.data["sources"]["backup"])
        return [
            {"name": n, "url": u, "origin": "file" if n in file_lists else "web", "enabled": n not in off,
             "mode": "backup" if n in backup else "channels"}
            for n, u in everything.items()
        ]  # fmt: skip

    def reload_if_changed(self, force=False) -> bool:
        if not self.path:
            return False
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            if force:
                log.warning("no hay %s: se usan los valores por defecto", self.path)
            return False
        if not force and mtime == self.mtime:
            return False
        self.mtime = mtime
        try:
            with self.path.open("rb") as f:
                self.file = merge(DEFAULTS, tomllib.load(f))
        except (tomllib.TOMLDecodeError, OSError) as e:
            log.error("%s no es válido, sigo con los ajustes anteriores: %s", self.path, e)
            return False
        self.data = compose(self.file, self.web)
        for name in set(self.file["sources"]["lists"]) & set(self.web["lists"]["added"]):
            log.warning("la lista %r está en config.toml y en la interfaz: se usa la de config.toml", name)
        log.info("ajustes leídos de %s", self.path)
        return True


def dump_toml(data: dict) -> str:
    """TOML mínimo (tablas, cadenas, números, booleanos y listas) para el config de aceclient."""

    def value(v):
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return repr(v)
        if isinstance(v, str):
            return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
        if isinstance(v, list):
            return "[" + ", ".join(value(x) for x in v) + "]"
        raise TypeError(f"valor no admitido en TOML: {v!r}")

    lines = []

    def table(prefix, d):
        scalars = {k: v for k, v in d.items() if not isinstance(v, dict)}
        if prefix and scalars:
            lines.append(f"[{prefix}]")
        for k, v in scalars.items():
            lines.append(f'"{k}" = {value(v)}' if not k.isidentifier() else f"{k} = {value(v)}")
        if scalars:
            lines.append("")
        for k, v in d.items():
            if isinstance(v, dict):
                table(f"{prefix}.{k}" if prefix else k, v)

    table("", data)
    return "\n".join(lines)

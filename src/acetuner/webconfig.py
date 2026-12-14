"""Lo que la interfaz puede cambiar de los ajustes, y su validación.

La capa de la web (/data/settings.json) solo admite las claves de VALUES y listas o guías por URL http(s):
ni rutas locales, ni `server.*`, ni `engine`/`remux`/`aceclient`, que siguen siendo solo de config.toml.
"""

import math
import re
from urllib.parse import urlsplit

from . import net
from .settings import empty_web
from .sources import SAFE_NAME_RE

MAX_LISTS = 20
MAX_GUIDES = 10
MAX_RULES = 50
RULE_FIELDS = ("group", "name", "list", "guide")
CONTROL = re.compile(r"[\x00-\x20\x7f]")
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

# (sección, clave): (tipo, mínimo, máximo); "bool" sin límites
VALUES = {
    ("sources", "refresh_every"): (float, 300, 86400),
    ("epg", "enabled"): ("bool", None, None),
    ("epg", "use_url_tvg"): ("bool", None, None),
    ("epg", "names"): ("bool", None, None),
    ("epg", "refresh_every"): (float, 3600, 604800),
    ("epg", "days"): (int, 1, 14),
    ("epg", "past_hours"): (int, 0, 24),
    ("channels", "entry"): ("choice", ("all", "rules", "none"), None),
    ("channels", "variants"): ("choice", ("backup", "separate"), None),
    ("channels", "variants_max"): (int, 1, 5),
    ("tune", "timeout"): (float, 5, 60),
    ("tune", "hedge_after"): (float, 1, 60),
    ("tune", "max_parallel"): (int, 1, 4),
    ("tune", "live_every"): (float, 0, 3600),
    ("tune", "prefer"): ("choice", ("iptv", "p2p"), None),
}


class Invalid(ValueError):
    pass


def check_url(url, local_ok: bool = False) -> str:
    if not isinstance(url, str):
        raise Invalid("la dirección tiene que ser texto")
    url = url.strip()
    if "…" in url:  # lo que ve quien no ha entrado (api.mask_url): guardarlo perdería la dirección
        raise Invalid(f"{url[:60]!r}: dirección incompleta; recarga la página y vuelve a intentarlo")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise Invalid(f"{url[:60]!r}: no es una dirección válida") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise Invalid(f"{url!r}: tiene que ser una dirección http(s)")
    if len(url) > 2000 or CONTROL.search(url):
        raise Invalid(f"{url[:60]!r}: dirección demasiado larga o con espacios")
    if not local_ok and net.is_local(
        url
    ):  # por nombre o por IP escrita; lo que resuelva se mira al descargar
        raise Invalid(f"{url[:60]!r}: apunta a esta misma máquina o a enlace local; {net.HINT}")
    return url


def _value(section, key, v):
    kind, lo, hi = VALUES[(section, key)]
    name = f"{section}.{key}"
    if kind == "choice":
        if v not in lo:
            raise Invalid(f"{name}: tiene que ser {' o '.join(lo)}")
        return v
    if kind == "bool":
        if not isinstance(v, bool):
            raise Invalid(f"{name}: tiene que ser sí o no")
        return v
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise Invalid(f"{name}: tiene que ser un número")
    if kind is int and v != int(v):
        raise Invalid(f"{name}: tiene que ser un número entero")
    if not lo <= v <= hi:
        raise Invalid(f"{name}: entre {lo} y {hi}")
    if section == "tune" and key == "live_every" and 0 < v < 60:
        raise Invalid("tune.live_every: 0 (nunca) o entre 60 y 3600")
    return kind(v)


def check_rules(rules) -> list[dict]:
    if not isinstance(rules, list):
        raise Invalid("rules: se esperaba una lista")
    if len(rules) > MAX_RULES:
        raise Invalid(f"como mucho {MAX_RULES} reglas")
    out = []
    for r in rules:
        if not isinstance(r, dict) or r.get("action") not in ("include", "exclude"):
            raise Invalid("regla: action tiene que ser include o exclude")
        if r.get("field") not in RULE_FIELDS:
            raise Invalid(f"regla: field tiene que ser {', '.join(RULE_FIELDS)}")
        value = r.get("value")
        if r["field"] == "guide":
            value = None
        elif (
            not isinstance(value, str) or not value.strip() or len(value) > 80 or CONTROL_CHARS.search(value)
        ):
            raise Invalid("regla: el texto tiene que tener entre 1 y 80 caracteres")
        rule = {"action": r["action"], "field": r["field"], "value": value.strip() if value else None}
        if rule not in out:
            out.append(rule)
    return out


def validate(body, file: dict) -> dict:
    """La capa nueva completa a partir de lo que manda la interfaz. `file` = DEFAULTS + config.toml."""
    if not isinstance(body, dict):
        raise Invalid("se esperaba un objeto")
    web = empty_web()

    values = body.get("values") or {}
    if not isinstance(values, dict):
        raise Invalid("values: se esperaba un objeto")
    for section, keys in values.items():
        if not isinstance(keys, dict):
            raise Invalid(f"{section}: se esperaba un objeto")
        for key, v in keys.items():
            if (section, key) not in VALUES:
                raise Invalid(f"{section}.{key}: no se puede cambiar desde la interfaz")
            if v is not None:  # null = lo de config.toml
                web["values"].setdefault(section, {})[key] = _value(section, key, v)
    web_tune = web["values"].get("tune", {})
    tune = {**file["tune"], **web_tune}
    if web_tune.keys() & {"hedge_after", "timeout"} and float(tune["hedge_after"]) > float(tune["timeout"]):
        raise Invalid("tune.hedge_after no puede ser mayor que tune.timeout")

    local_ok = bool(file["server"].get("allow_loopback"))
    lists = body.get("lists") or {}
    if not isinstance(lists, dict):
        raise Invalid("lists: se esperaba un objeto")
    file_lists = file["sources"]["lists"]
    added = lists.get("added") or {}
    if not isinstance(added, dict):
        raise Invalid("lists.added: se esperaba un objeto")
    taken = {n.casefold() for n in file_lists}
    for name, url in added.items():
        if not isinstance(name, str) or not SAFE_NAME_RE.match(name) or name.startswith("_"):
            raise Invalid(f"{name!r}: el nombre solo admite letras, cifras, - y _ (sin _ al principio)")
        if name.casefold() in taken:
            raise Invalid(f"ya hay una lista llamada {name!r}")
        taken.add(name.casefold())
        web["lists"]["added"][name] = check_url(url, local_ok)
    if len(taken) > MAX_LISTS:
        raise Invalid(f"como mucho {MAX_LISTS} listas")
    known = set(file_lists) | set(web["lists"]["added"])
    for k in ("off", "order", "backup"):
        names = lists.get(k) or []
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise Invalid(f"lists.{k}: se esperaba una lista de nombres")
        web["lists"][k] = list(dict.fromkeys(n for n in names if n in known))

    guides = body.get("epg") or {}
    if not isinstance(guides, dict):
        raise Invalid("epg: se esperaba un objeto")
    for k in ("added", "ignored"):
        urls = guides.get(k) or []
        if not isinstance(urls, list):
            raise Invalid(f"epg.{k}: se esperaba una lista de direcciones")
        web["epg"][k] = list(dict.fromkeys(check_url(u, local_ok) for u in urls))
    if len(web["epg"]["added"]) > MAX_GUIDES:
        raise Invalid(f"como mucho {MAX_GUIDES} guías propias")
    web["rules"] = check_rules(body.get("rules") or [])
    return web

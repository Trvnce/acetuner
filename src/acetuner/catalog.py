"""Canales lógicos: agrupa las entradas de las listas en canales con número estable.

Un canal se reconoce por sus alias (`tvg:<tvg-id>`, `name:<nombre normalizado>`), no por sus content ids,
así que los ids pueden rotar sin que Plex se entere. Ver docs/ARQUITECTURA.md §2.
"""

import collections
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from .normalize import Name, fold, parse_name, tvg_key
from .sources import Entry
from .state import read_json, write_json

log = logging.getLogger("acetuner")

# lo que el usuario puede fijar a mano en channels.json (None = automático)
OVERRIDES = ("name", "group", "logo", "enabled", "epg_id", "variant_mode", "disabled_variants")
VARIANT_MODES = ("backup", "separate")
GHOST_FOR = 24 * 3600  # una variante que desaparece de la lista sigue como último recurso
HIDE_AFTER = 7 * 24 * 3600  # un canal sin variantes se oculta solo pasado este tiempo


@dataclass
class Variant:
    entry: Entry
    name: Name
    source_rank: int
    ghost: bool = False  # ya no está en la lista: solo como último recurso
    disabled: bool = False  # apartada a mano: solo como último recurso, y nunca con número propio

    @property
    def cid(self):
        return self.entry.cid

    @property
    def kind(self) -> str:
        return self.entry.kind

    def sort_key(self, prefer_uhd=False):
        q = self.name.quality or 0
        return (
            self.ghost,
            self.name.uhd and not prefer_uhd,  # UHD detrás: pesa mucho para un P2P
            -q,  # 1080 antes que 720, sin dato al final
            self.name.stars or 9,  # "*" antes que "**"
            self.source_rank,
            self.entry.index,
        )

    def describe(self):
        tags = []
        if self.name.quality:
            tags.append(f"{self.name.quality}p")
        if self.name.stars:
            tags.append("*" * self.name.stars)
        if self.name.option:
            tags.append(f"op{self.name.option}")
        if self.ghost:
            tags.append("(ya no está en la lista)")
        if self.kind == "iptv":
            tags.append("IPTV")
        return f"{self.cid[:8]} {self.entry.name!r} [{self.entry.source}] {' '.join(tags)}".rstrip()


@dataclass
class Channel:
    uid: str
    number: int
    name: str
    group: str | None
    logo: str | None
    tvg_id: str | None
    enabled: bool
    variants: list[Variant] = field(default_factory=list)
    epg_id: str | None = None
    auto: dict = field(default_factory=dict)  # lo que saldría sin nada a mano (para la interfaz)
    last_seen: float | None = None
    variant_mode: str = "backup"  # "separate": cada variante es un canal (N.1, N.2…)

    def subs(self, limit: int) -> list[Variant]:
        """Con las variantes como canales: las que tienen número propio (N.1, N.2…), en orden fijo y sin
        saltos entre ellas. Con respaldos, o sin variantes de ahora: ninguna."""
        if self.variant_mode != "separate":
            return []
        current = [v for v in self.variants if not v.ghost and not v.disabled]
        return current[:limit]


def separate_limit(settings) -> int:
    """Cuántas variantes con número propio da como mucho un canal que va con «cada variante, un canal»."""
    return int(settings["channels"]["variants_max"])


@dataclass
class LineupItem:
    """Una entrada del lineup: un canal (fixed=None, con saltos de variante) o una variante con número
    propio (N.k, fixed=la variante)."""

    number: str
    name: str
    channel: Channel
    fixed: Variant | None = None


def lineup(channels: list[Channel], sub_limit: int) -> list[LineupItem]:
    """Respaldos: un número por canal. Variantes como canales: N.1, N.2… y, si el canal no tiene
    ninguna variante de ahora, N con lo que quede (para que no desaparezca de Plex)."""
    out = []
    for c in channels:
        if not c.enabled:
            continue
        subs = c.subs(sub_limit)
        if not subs:
            out.append(LineupItem(str(c.number), c.name, c))
        for k, v in enumerate(subs, 1):
            out.append(LineupItem(f"{c.number}.{k}", f"{c.name} ({k})", c, v))
    return out


class _Union:
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def join(self, a, b):
        self.parent[self.find(a)] = self.find(b)


def marks(name: Name) -> str:
    """HDR y UHD son canales aparte: el normal, el HDR y el 4K no se juntan aunque la lista les ponga
    el mismo tvg-id (el nombre ya los separa, porque HDR y UHD quedan en la clave)."""
    return ("|hdr" if name.hdr else "") + ("|uhd" if name.uhd else "")


def entry_keys(entry: Entry, name: Name) -> list[str]:
    keys = []
    if t := tvg_key(entry.tvg_id):
        keys.append(f"tvg:{t}{marks(name)}")
    if name.key:
        keys.append(f"name:{name.key}")
    return keys


def matches(group: str | None, patterns: list[str]) -> bool:
    g = (group or "").casefold()
    return any(p.casefold() in g for p in patterns)


def group_key(group: str | None) -> str:
    """«⭐ MÁXIMA CALIDAD» y « Maxima calidad» son el mismo grupo: sin emojis, signos, mayúsculas ni acentos."""
    return " ".join(re.findall(r"\w+", fold(group or "")))


def detect_showcase(groups_of: dict[str, set[str]], min_size: int = 3, overlap: float = 0.5,
                    spread: int = 3) -> set[str]:  # fmt: skip
    """Grupos «escaparate» (p. ej. «MÁXIMA CALIDAD»), que repiten canales de los grupos temáticos.
    `groups_of`: canal → claves de grupo (`group_key`) de sus variantes.

    Un escaparate tiene buena parte de sus canales (`overlap`) también en otros grupos, y esos otros son
    muchos (`spread`): los repite de todas partes. En una lista real: el escaparate, 28 de 39 canales repetidos
    en 10 grupos; cada temático, en 1. Un grupo temático también comparte canales, pero solo con el
    escaparate. Se marcan de uno en uno, el más repartido primero, sin contar los ya marcados: así dos
    escaparates no hacen pasar por escaparate a un temático que comparte canales con los dos."""
    members: dict[str, set[str]] = collections.defaultdict(set)
    for ch, gs in groups_of.items():
        for g in gs:
            members[g].add(ch)
    showcase: set[str] = set()
    while True:
        best = None
        for g, chs in members.items():
            if g in showcase or len(chs) < min_size:
                continue
            others = [groups_of[ch] - showcase - {g} for ch in chs]
            shared = sum(1 for o in others if o)
            reach = len(set().union(*others))
            if shared >= overlap * len(chs) and reach >= spread and (best is None or reach > best[0]):
                best = (reach, g)
        if best is None:
            return showcase
        showcase.add(best[1])


def rule_hits(rule: dict, rec: dict) -> bool:
    """¿Cumple el canal (su registro) esta regla? Textos: subcadena sin mayúsculas ni acentos."""
    auto, guide = rec.get("auto") or {}, rec.get("guide") or {}
    if rule["field"] == "guide":
        return bool(guide)
    if rule["field"] == "group":
        texts = [auto.get("group")]
    elif rule["field"] == "name":
        texts = [auto.get("name"), guide.get("name")]
    else:
        texts = auto.get("lists") or []
    want = fold(rule["value"])
    return any(want in fold(t) for t in texts if t)


def passes_rules(rec: dict, mode: str, rules: list[dict]) -> bool:
    """Entra si el modo es "all"; con "rules", si cumple alguna de incluir (o no hay) y ninguna de excluir."""
    if mode != "rules":
        return mode == "all"
    inc = [r for r in rules if r["action"] == "include"]
    exc = [r for r in rules if r["action"] == "exclude"]
    return (not inc or any(rule_hits(r, rec) for r in inc)) and not any(rule_hits(r, rec) for r in exc)


class Catalog:
    """Registros persistidos en /data/channels.json más las variantes del último refresco."""

    def __init__(self, data_dir: Path | None):
        self.path = Path(data_dir) / "channels.json" if data_dir else None
        data = read_json(self.path, {}) if self.path else {}
        self.records: dict[str, dict] = data.get("channels", {})
        self.aliases: dict[str, str] = data.get("aliases", {})
        if data and data.get("version", 1) < 2:
            self._split_marked()
        self.next_number: int = data.get("next_number", 0)
        self.channels: list[Channel] = []
        self._by_number: dict[str, Channel] = {}
        self.conflicts: list[str] = []
        self.showcase: set[str] = set()  # grupos escaparate detectados en el último rebuild

    def save(self):
        if self.path:
            write_json(
                self.path,
                {"version": 2, "next_number": self.next_number, "aliases": self.aliases,
                 "channels": self.records},
            )  # fmt: skip

    def _split_marked(self) -> None:
        """channels.json de antes de 0.6: un canal pudo juntar su versión HDR o UHD por compartir tvg-id.
        Si el canal tiene también nombres sin marca, sus nombres con marca se sueltan y esas variantes
        pasan a un canal propio. Un canal que solo es HDR o UHD no se toca (conserva su número)."""
        names = collections.defaultdict(list)
        for k, uid in self.aliases.items():
            if k.startswith("name:"):
                names[uid].append(k)
        for uid, keys in names.items():
            marked = [k for k in keys if marks(parse_name(k[5:]))]
            if marked and len(marked) < len(keys):
                for k in marked:
                    del self.aliases[k]
                log.info("canales: %s se separa de %s", ", ".join(marked), uid)

    def by_number(self, number: str) -> Channel | None:
        return self._by_number.get(str(number))

    def resolve(self, number: str, sub_limit: int) -> LineupItem | None:
        """`1044` → el canal, con saltos (siempre, por si Plex lo tenía de antes); `1044.2` → su segunda
        variante, fija, si las variantes son canales."""
        main, _, sub = str(number).partition(".")
        c = self.by_number(main)
        if not c or not c.enabled:
            return None
        if not sub:
            return LineupItem(str(c.number), c.name, c)
        subs = c.subs(sub_limit)
        if not sub.isdigit() or not 1 <= int(sub) <= len(subs):
            return None
        return LineupItem(f"{c.number}.{sub}", f"{c.name} ({sub})", c, subs[int(sub) - 1])

    def rebuild(self, entries: list[Entry], source_order: list[str], settings) -> None:
        """`settings["sources"]["backup"]`: listas que solo dan variantes de respaldo a los canales que tienen
        alguna variante de otra lista; lo que no case con ninguno no crea canal (y un canal que solo tenía
        variantes de una lista que pasa a respaldo se queda sin ellas, como si la lista se quitara)."""
        ch_cfg = settings["channels"]
        backup = set(settings["sources"].get("backup") or [])
        self.next_number = max(self.next_number, int(ch_cfg["first_number"]))
        rank = {s: i for i, s in enumerate(source_order)}
        variants = [Variant(e, parse_name(e.name), rank.get(e.source, 99)) for e in entries]
        # un mismo content id en dos listas: se queda la primera aparición
        seen, unique = set(), []
        for v in sorted(variants, key=lambda v: (v.source_rank, v.entry.index)):
            if v.cid not in seen:
                seen.add(v.cid)
                unique.append(v)

        union = _Union()
        keys_of = {}
        for i, v in enumerate(unique):
            keys_of[i] = entry_keys(v.entry, v.name) or [f"cid:{v.cid}"]
            for k in keys_of[i]:
                union.join(("v", i), ("k", k))
        components = collections.defaultdict(list)
        for i in keys_of:
            components[union.find(("v", i))].append(i)

        assigned: dict[str, list[Variant]] = collections.defaultdict(list)
        self.conflicts = []
        now = time.time()
        for members in sorted(components.values(), key=lambda m: min(m)):
            keys = list(dict.fromkeys(k for i in members for k in keys_of[i]))
            uids = list(dict.fromkeys(self.aliases[k] for k in keys if k in self.aliases))
            if len(uids) > 1:
                # lo que antes eran canales distintos ahora se tocan: no se fusionan solos
                self.conflicts.append(
                    f"{' / '.join(self.records[u]['auto']['name'] for u in uids)}: "
                    f"comparten {', '.join(keys)}; se dejan separados"
                )
                for i in members:
                    own = [self.aliases[k] for k in keys_of[i] if k in self.aliases]
                    assigned[own[0] if own else uids[0]].append(unique[i])
                continue
            if all(unique[i].entry.source in backup for i in members):
                continue  # solo de listas de respaldo: no hay variante de otra lista a la que respaldar
            uid = uids[0] if uids else self._new_record(now)
            for k in keys:
                self.aliases.setdefault(k, uid)
            assigned[uid].extend(unique[i] for i in members)

        groups_of = {
            uid: {group_key(v.entry.group) for v in vs if v.entry.group} for uid, vs in assigned.items()
        }
        showcase = detect_showcase(groups_of)
        if showcase != self.showcase:
            log.info("grupos escaparate detectados: %s", ", ".join(sorted(showcase)) or "ninguno")
        self.showcase = showcase

        guide_names = bool(settings["epg"]["names"])
        channels = []
        for uid, rec in self.records.items():
            current = assigned.get(uid, [])
            vs = sorted(current + self._ghosts(rec, current, now), key=lambda v: v.sort_key())
            off = set(rec.get("disabled_variants") or [])
            # IPTV con cabeceras de Kodi: hasta 0.10.3 su id incluía el `|…`; lo apartado a mano se conserva
            renamed = {v.entry.old_cid: v.cid for v in current if v.entry.old_cid in off}
            if renamed:
                rec["disabled_variants"] = list(
                    dict.fromkeys(renamed.get(c, c) for c in rec["disabled_variants"])
                )
                off = set(rec["disabled_variants"])
            for v in vs:
                v.disabled = v.cid in off
            if current:
                rec["auto"] = self._auto(vs, ch_cfg["showcase_groups"], showcase)
                rec["last_seen"] = now
            rec.pop("auto_enabled", None)  # de antes de 0.6, cuando las reglas solo valían al crear el canal
            auto = rec["auto"]

            guide = rec.get("guide") or {}  # su logo es el oficial: va antes que el de la lista
            automatic = {
                "name": guide.get("name") if guide_names and guide.get("name") else auto.get("name"),
                "group": auto.get("group"),
                "logo": guide.get("logo") or auto.get("logo"),
                "enabled": bool(
                    passes_rules(rec, ch_cfg["entry"], ch_cfg["rules"])
                    and now - rec.get("last_seen", now) < HIDE_AFTER
                ),
                "variant_mode": ch_cfg["variants"],  # el general; cada canal puede ir distinto
            }
            eff = {k: rec[k] if rec.get(k) is not None else v for k, v in automatic.items()}
            channels.append(
                Channel(uid, rec["number"], eff["name"], eff["group"], eff["logo"],
                        auto.get("tvg_id"), bool(eff["enabled"]), vs, rec.get("epg_id"),
                        auto=automatic, last_seen=rec.get("last_seen"), variant_mode=eff["variant_mode"])
            )  # fmt: skip
        self.channels = sorted(channels, key=lambda c: c.number)
        self._by_number = {str(c.number): c for c in self.channels}
        for c in self.conflicts:
            log.warning("canales: %s", c)

    @staticmethod
    def _ghosts(rec: dict, current: list[Variant], now: float) -> list[Variant]:
        """Recuerda las variantes de cada canal 24 h después de que desaparezcan de la lista."""
        seen = rec.setdefault("seen", {})
        for v in current:
            seen[v.cid] = {"name": v.entry.name, "source": v.entry.source, "index": v.entry.index,
                           "attrs": v.entry.attrs, "t": now}  # fmt: skip
            if v.entry.url:
                seen[v.cid]["url"] = v.entry.url
        live = {v.cid for v in current}
        for v in current:  # su id de antes de 0.10.3 (ver Entry.old_cid): no es una variante desaparecida
            seen.pop(v.entry.old_cid, None)
        ghosts = []
        for cid, info in list(seen.items()):
            if cid in live:
                continue
            if now - info["t"] > GHOST_FOR:
                del seen[cid]
                continue
            e = Entry(
                info["source"], info["index"], info["name"], cid, info.get("attrs") or {}, info.get("url")
            )
            ghosts.append(Variant(e, parse_name(e.name), 98, ghost=True))
        return ghosts

    def set_manual(self, uid: str, values: dict) -> None:
        """Capa manual de un canal: None = vuelve a automático. Hay que reconstruir después."""
        rec = self.records[uid]
        for k, v in values.items():
            if k not in OVERRIDES:
                raise KeyError(k)
            rec[k] = v

    def manual(self, uid: str) -> dict:
        rec = self.records.get(uid) or {}
        return {k: rec.get(k) for k in OVERRIDES}

    def set_guide(self, uid: str, info: dict | None) -> bool:
        """Nombre y logo que da la guía a un canal (capa automática, por debajo de los manuales).
        Devuelve True si cambió algo."""
        rec = self.records.get(uid)
        if rec is None or rec.get("guide") == info:
            return False
        rec["guide"] = info
        return True

    def rules_preview(self, mode: str, rules: list[dict]) -> dict:
        """Cuántos canales entrarían con este modo y estas reglas (sin contar lo puesto a mano)."""
        recs = [r for r in self.records.values() if r.get("auto")]
        return {"total": len(recs), "enabled": sum(passes_rules(r, mode, rules) for r in recs)}

    def free_number(self) -> int:
        used = {r["number"] for r in self.records.values()}
        n = self.next_number
        while n in used:
            n += 1
        self.next_number = n + 1
        return n

    def _new_record(self, now) -> str:
        uid = secrets.token_hex(4)
        while uid in self.records:
            uid = secrets.token_hex(4)
        self.records[uid] = {
            "uid": uid, "number": self.free_number(), "created": now, "last_seen": now,
            "auto": {}, **{k: None for k in OVERRIDES},
        }  # fmt: skip
        return uid

    @staticmethod
    def _auto(vs: list[Variant], showcase: list[str], detected: set[str] = frozenset()) -> dict:
        displays = collections.Counter(v.name.display for v in vs)
        name = min(displays, key=lambda d: (-displays[d], len(d), d))
        by_source = sorted(vs, key=lambda v: (v.source_rank, v.entry.index))
        groups = [v.entry.group for v in by_source if v.entry.group]
        group = next(
            (g for g in groups if not matches(g, showcase) and group_key(g) not in detected),
            groups[0] if groups else None,
        )
        logo = next((v.entry.logo for v in by_source if v.entry.logo), None)
        tvgs = collections.Counter(v.entry.tvg_id for v in vs if v.entry.tvg_id)
        return {
            "lists": sorted({v.entry.source for v in vs if not v.ghost}),
            "name": name,
            "group": group,
            "logo": logo,
            "tvg_id": tvgs.most_common(1)[0][0] if tvgs else None,
        }

    def explain(self) -> str:
        lines = []
        for c in self.channels:
            flag = "" if c.enabled else "  (desactivado)"
            lines.append(f"{c.number}  {c.name}  · {c.group} · tvg-id={c.tvg_id}{flag}")
            lines.extend(f"      {v.describe()}" for v in c.variants)
            if not c.variants:
                lines.append("      (sin variantes en las listas actuales)")
        lines.extend(f"conflicto: {c}" for c in self.conflicts)
        return "\n".join(lines)

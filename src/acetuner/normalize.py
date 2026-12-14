"""Nombres de canal: la clave para agrupar variantes y las etiquetas que se le quitan.

"M+ LALIGA 1080P **" y "M+ LaLiga *" son el mismo canal (clave "M+ LALIGA"); "M+ LALIGA 2" es otro,
y "M+ LaLiga HDR" también: los números y HDR/4K/UHD forman parte del nombre.
"""

import re
import unicodedata
from dataclasses import dataclass

# calidad que se quita del nombre (y se guarda como etiqueta)
QUALITY = {
    "2160P": 2160, "1080P": 1080, "1080": 1080, "FHD": 1080,
    "720P": 720, "720": 720, "HD": 720, "576P": 576, "480P": 480, "SD": 480,
}  # fmt: skip
QUALITY_RE = re.compile(r"(?<![A-Z0-9])(" + "|".join(QUALITY) + r")(?![A-Z0-9])")
UHD_RE = re.compile(r"(?<![A-Z0-9])(4K|UHD|2160P)(?![A-Z0-9])")
HDR_RE = re.compile(r"(?<![A-Z0-9])(HDR(?:10\+?)?|HLG)(?![A-Z0-9])")
OPTION_RE = re.compile(r"(?<![A-Z0-9])OP(?:CION)?\.?\s*(\d+)(?![A-Z0-9])")
STARS_RE = re.compile(r"\*+")
BRACKETS_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")
NOT_KEY_RE = re.compile(r"[^A-Z0-9+ ]")
VS16 = chr(0xFE0F)  # selector de variación que acompaña a los emojis


def fold(text: str) -> str:
    """Mayúsculas y sin acentos."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).upper()


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


@dataclass(frozen=True)
class Name:
    key: str  # para agrupar
    display: str  # para mostrar: el original sin calidad, opción ni asteriscos
    quality: int | None  # 1080, 720…; None si no lo dice
    uhd: bool
    hdr: bool  # HDR, HDR10, HDR10+ o HLG: con UHD, separa canales aunque compartan tvg-id
    stars: int  # "*" = 1, "**" = 2; 0 si no lleva
    option: int | None  # "OP. 3" = 3


def parse_name(name: str) -> Name:
    up = fold(name)
    qualities = [QUALITY[m] for m in QUALITY_RE.findall(up)]
    stars = max((len(s) for s in STARS_RE.findall(up)), default=0)
    opt = OPTION_RE.search(up)
    uhd = bool(UHD_RE.search(up))
    hdr = bool(HDR_RE.search(up))

    stripped = BRACKETS_RE.sub(" ", up)
    stripped = OPTION_RE.sub(" ", stripped)
    stripped = STARS_RE.sub(" ", stripped)
    stripped = UHD_RE.sub(" ", stripped)
    stripped = QUALITY_RE.sub(" ", stripped)
    if uhd:
        stripped += " UHD"  # 4K, UHD y 2160P cuentan como lo mismo
    key = squash(NOT_KEY_RE.sub(" ", stripped))

    display = _strip_display(name)
    return Name(
        key=key,
        display=display or squash(name),
        quality=max(qualities) if qualities else (2160 if uhd else None),
        uhd=uhd,
        hdr=hdr,
        stars=stars,
        option=int(opt.group(1)) if opt else None,
    )


def _strip_display(name: str) -> str:
    out = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", name)
    out = re.sub(r"(?i)(?<![a-z0-9])op(?:ci[oó]n)?\.?\s*\d+(?![a-z0-9])", " ", out)
    out = re.sub(r"\*+", " ", out)
    out = re.sub(r"(?i)(?<![a-z0-9])(1080p|1080|fhd|720p|720|hd|576p|480p|sd)(?![a-z0-9])", " ", out)
    # fuera emojis y símbolos sueltos ("⭐️ M+ LALIGA"), pero no el "+" de "M+"
    out = "".join(" " if unicodedata.category(c)[0] in "SC" and c != "+" or c == VS16 else c for c in out)
    return squash(out).strip(" -|·")


def tvg_key(tvg_id: str | None) -> str | None:
    if not tvg_id or not tvg_id.strip():
        return None
    return squash(fold(tvg_id))

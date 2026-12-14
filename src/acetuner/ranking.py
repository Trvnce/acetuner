"""Historial de cada content id y el orden en que se prueban las variantes de un canal.

Orden (docs/ARQUITECTURA.md §3), de más a menos peso:
  0. no apartada a mano en la interfaz
  1. sin veto por re-sintonización (el usuario salió y volvió a entrar: quiere otra)
  2. sin enfriamiento por fallos al abrir (10 min, doblando hasta 6 h)
  2b. del tipo preferido (tune.prefer: IPTV o P2P primero)
  3. en el índice de canales vivos de Ace (vivo > desconocido > ausente)
  4. salud histórica (proporción de tiempo parado en sus últimas sesiones)
  5. el orden estático de la variante: calidad, estrellas, lista
"""

import time

from .catalog import Variant

COOLDOWN_BASE = 600.0
COOLDOWN_MAX = 6 * 3600.0
SESSIONS_KEPT = 5
FORGET_AFTER = 30 * 24 * 3600.0
MIN_SERVED = 30.0  # segundos servidos para que una sesión cuente en la salud


class History:
    """Vive en state.json bajo "history": {cid: {...}}."""

    def __init__(self, state):
        self.state = state
        self.data: dict[str, dict] = state.data.setdefault("history", {})

    def get(self, cid: str) -> dict:
        return self.data.setdefault(cid, {})

    def opened(self, cid: str, after: float):
        h = self.get(cid)
        h.update(last_ok=time.time(), fails=0, cooldown_until=None, ttfb=round(after, 1))

    def failed(self, cid: str, why: str):
        h = self.get(cid)
        h["fails"] = h.get("fails", 0) + 1
        h["last_fail"] = time.time()
        h["last_fail_why"] = why
        wait = min(COOLDOWN_BASE * 2 ** (h["fails"] - 1), COOLDOWN_MAX)
        h["cooldown_until"] = time.time() + wait

    def session(self, cid: str, served: float, stalled: float):
        if served < MIN_SERVED:
            return
        h = self.get(cid)
        h["sessions"] = ([*h.get("sessions", []), [round(served), round(stalled)]])[-SESSIONS_KEPT:]

    def forgive(self, cid: str):
        """Quita veto, enfriamiento y fallos (desde la interfaz)."""
        h = self.get(cid)
        for k in ("veto_until", "cooldown_until"):
            h.pop(k, None)
        h["fails"] = 0

    def veto(self, cid: str, seconds: float):
        self.get(cid)["veto_until"] = time.time() + seconds

    def health(self, cid: str) -> int:
        """0 buena, 1 sin datos, 2 regular, 3 mala."""
        sessions = self.data.get(cid, {}).get("sessions") or []
        served = sum(s[0] for s in sessions)
        if not served:
            return 1
        ratio = sum(s[1] for s in sessions) / served
        return 0 if ratio < 0.05 else 2 if ratio < 0.2 else 3

    def prune(self, keep: set[str], now: float | None = None) -> int:
        """Olvida los ids que ya no están en ninguna lista y llevan `FORGET_AFTER` sin tocarse: los content
        ids de Ace rotan, y sin esto state.json no deja de crecer. Devuelve cuántos se han ido."""
        now = now or time.time()
        old = [
            cid for cid, h in self.data.items()
            if cid not in keep
            and max(h.get(k) or 0 for k in ("last_ok", "last_fail", "veto_until", "cooldown_until"))
            < now - FORGET_AFTER
        ]  # fmt: skip
        for cid in old:
            del self.data[cid]
        return len(old)

    def save(self):
        self.state.save()


def rank(
    variants: list[Variant],
    history: History,
    live: set[str] | None,
    prefer_uhd=False,
    prefer: str | None = None,
) -> list[Variant]:
    now = time.time()

    def key(v: Variant):
        h = history.data.get(v.cid, {})
        vetoed = (h.get("veto_until") or 0) > now
        cooling = (h.get("cooldown_until") or 0) > now
        live_rank = 1 if live is None else (0 if v.cid in live else 2)
        return (
            v.disabled,  # apartada a mano: solo si no queda otra
            vetoed,
            h["veto_until"] if vetoed else 0,  # con todas vetadas, primero la del veto más antiguo
            cooling,
            bool(prefer) and v.kind != prefer,
            live_rank,
            history.health(v.cid),
            v.sort_key(prefer_uhd),
        )

    return sorted(variants, key=key)

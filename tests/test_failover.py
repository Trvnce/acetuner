"""F2: saltos de variante, apertura escalonada, veto al re-sintonizar, variantes como canales."""

import asyncio
import time

from fastapi.testclient import TestClient

from acetuner.app import create_app
from acetuner.catalog import Channel, Variant, lineup
from acetuner.engine import Opened
from acetuner.normalize import parse_name
from acetuner.ranking import History, rank
from acetuner.settings import Settings
from acetuner.sources import Entry
from acetuner.tuner import Tuner, Unavailable

from .conftest import FakeEngine

A, B, C = "a" * 40, "b" * 40, "c" * 40


class MemState:
    def __init__(self):
        self.data = {}
        self.saves = 0

    def save(self):
        self.saves += 1


def channel(*cids, mode="backup"):
    vs = [Variant(Entry("p", i, f"CANAL {i}", cid), parse_name("CANAL"), 0) for i, cid in enumerate(cids)]
    return Channel("canal", 1000, "CANAL", None, None, None, True, vs, variant_mode=mode)


def settings(tmp_path, extra=""):
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'[remux]\nmode = "none"\n[tune]\ntimeout = 3\nhedge_after = 0.3\n{extra}', encoding="utf-8"
    )
    return Settings(cfg)


def run(coro):
    return asyncio.run(coro)


def test_failover_to_next_variant(tmp_path):
    engine = FakeEngine({A: 503, B: [b"b"]})
    hist = History(MemState())

    async def go():
        t = Tuner(settings(tmp_path), engine, hist)
        first, rest = await t.open(channel(A, B), "plex")
        await rest.aclose()
        return first

    assert run(go()) == b"b"
    assert engine.opened == [A, B]
    assert hist.data[A]["fails"] == 1 and hist.data[A]["cooldown_until"] > time.time()
    assert hist.data[B]["fails"] == 0
    # la que falló queda enfriándose: la próxima vez se prueba antes la buena
    assert [v.cid for v in rank(channel(A, B).variants, hist, None)] == [B, A]


def test_hedged_open_takes_the_fast_one(tmp_path):
    """La primera tarda: a los `hedge_after` s se abre también la segunda, que gana; la lenta se cierra."""
    engine = FakeEngine({A: (2.0, [b"a"]), B: [b"b"]})

    async def go():
        t = Tuner(settings(tmp_path), engine, History(MemState()))
        t0 = time.monotonic()
        first, rest = await t.open(channel(A, B), "plex")
        took = time.monotonic() - t0
        await rest.aclose()
        return first, took

    first, took = run(go())
    assert first == b"b" and took < 1.5
    assert engine.opened == [A, B]


def test_all_dead_is_unavailable_quickly(tmp_path):
    engine = FakeEngine({A: 503, B: 502, C: 503})

    async def go():
        t = Tuner(settings(tmp_path), engine, History(MemState()))
        t0 = time.monotonic()
        try:
            await t.open(channel(A, B, C), "plex")
        except Exception as e:  # noqa: BLE001
            return type(e).__name__, time.monotonic() - t0, t.sessions
        return None

    name, took, sessions = run(go())
    assert name == "Unavailable" and took < 1 and sessions == {}
    assert engine.opened == [A, B, C]


def test_retune_vetoes_the_variant_just_watched(tmp_path):
    engine = FakeEngine({A: [b"a"] * 3, B: [b"b"] * 3})
    hist = History(MemState())
    s = settings(tmp_path, "retune_min_served = 0\n")

    async def go():
        t = Tuner(s, engine, hist)
        ch = channel(A, B)
        first, rest = await t.open(ch, "plex")
        assert first == b"a"
        await rest.aclose()
        first, rest = await t.open(ch, "plex")  # vuelve a entrar enseguida: quiere otra
        await rest.aclose()
        return first

    assert run(go()) == b"b"
    assert hist.data[A]["veto_until"] > time.time() + 200


def test_close_cancelled_by_plex_still_counts(tmp_path):
    """Plex corta la conexión: el cierre llega cancelado a mitad, pero lo visto queda apuntado."""
    engine = FakeEngine({A: [b"a"] * 3, B: [b"b"] * 3})
    hist = History(MemState())
    s = settings(tmp_path, "retune_min_served = 0\n")

    async def go():
        t = Tuner(s, engine, hist)
        ch = channel(A, B)
        _, rest = await t.open(ch, "plex")

        async def slow_stop():
            await asyncio.sleep(5)

        rest.s.remux.stop = slow_stop
        task = asyncio.create_task(rest.aclose())
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert t.sessions == {} and "canal" in t.recent
        first, rest = await t.open(ch, "plex")
        await rest.aclose()
        return first

    assert run(go()) == b"b"


def test_zapping_away_and_back_keeps_the_variant(tmp_path):
    """Ir a otro canal y volver no es pedir otra variante."""
    engine = FakeEngine({A: [b"a"] * 3, B: [b"b"] * 3, C: [b"c"] * 3})
    hist = History(MemState())
    s = settings(tmp_path, "retune_min_served = 0\n")

    async def go():
        t = Tuner(s, engine, hist)
        ch = channel(A, B)
        other = Channel("otro", 1001, "OTRO", None, None, None, True, channel(C).variants)
        _, rest = await t.open(ch, "plex")
        await rest.aclose()
        _, rest = await t.open(other, "plex")
        await rest.aclose()
        first, rest = await t.open(ch, "plex")
        await rest.aclose()
        return first

    assert run(go()) == b"a"
    assert "veto_until" not in hist.data.get(A, {})


def test_second_viewer_shares_active_variant(tmp_path):
    engine = FakeEngine({A: [b"a"] * 3, B: [b"b"] * 3})
    hist = History(MemState())
    hist.failed(A, "prueba")  # A enfriándose: el orden normal empezaría por B

    async def go():
        t = Tuner(settings(tmp_path), engine, hist)
        ch = channel(A, B)
        hist.data[A]["cooldown_until"] = 0
        first1, rest1 = await t.open(ch, "plex")
        hist.failed(A, "prueba")  # ahora A estaría detrás, pero ya se está viendo
        first2, rest2 = await t.open(ch, "otro")
        await rest2.aclose()
        await rest1.aclose()
        return first1, first2

    assert run(go()) == (b"a", b"a")


def test_live_index_goes_first(tmp_path):
    hist = History(MemState())
    assert [v.cid for v in rank(channel(A, B, C).variants, hist, {C})] == [C, A, B]
    assert [v.cid for v in rank(channel(A, B, C).variants, hist, None)] == [A, B, C]


def test_variants_as_channels(tmp_path):
    ch = channel(A, B, C, mode="separate")
    items = lineup([ch], 2)
    assert [(i.number, i.name) for i in items] == [("1000.1", "CANAL (1)"), ("1000.2", "CANAL (2)")]
    assert items[1].fixed.cid == B
    assert [(i.number, i.fixed) for i in lineup([channel(A, B, C)], 2)] == [("1000", None)]  # respaldos
    assert [i.number for i in lineup([channel(A, mode="separate")], 3)] == ["1000.1"]  # una sola: también N.1
    assert [i.number for i in lineup([channel(mode="separate")], 3)] == [
        "1000"
    ]  # sin variantes: no desaparece

    engine = FakeEngine({A: 503, B: [b"b"]})

    async def go():
        t = Tuner(settings(tmp_path, ""), engine, History(MemState()))
        # el canal 1000.1 es la variante A, fija: no salta a B
        try:
            await t.open(ch, "plex", items[0].fixed)
        except Exception as e:  # noqa: BLE001
            return type(e).__name__

    assert run(go()) == "Unavailable"
    assert engine.opened == [A]


def test_variants_as_channels_in_http(tmp_path, m3u_file):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[sources.lists]\nprueba = "{m3u_file.as_posix()}"\n[remux]\nmode = "none"\n'
        '[tune]\ntimeout = 3\n[channels]\nvariants = "separate"\n',
        encoding="utf-8",
    )
    engine = FakeEngine({"1" * 40: [b"uno"], "2" * 40: [b"dos"]})
    with TestClient(create_app(cfg, tmp_path / "data", engine=engine)) as c:
        numbers = [x["GuideNumber"] for x in c.get("/lineup.json").json()]
        assert "1000.1" in numbers and "1000.2" in numbers and "1000" not in numbers
        assert 'channel="1000.2"' in c.get("/xmltv.xml").text
        r = c.get("/auto/v1000.2")
        assert r.status_code == 200
        assert c.get("/auto/v1000.9").status_code == 404
        assert c.get("/auto/v1000").status_code == 200  # el número de antes sigue sintonizando


def test_session_view_has_led_health(tmp_path):
    engine = FakeEngine({A: [b"a", b"b"]})

    async def go():
        t = Tuner(settings(tmp_path), engine, History(MemState()))
        _, rest = await t.open(channel(A), "plex")
        view = t.view()
        await rest.aclose()
        return view

    (v,) = run(go())
    assert v["state"] == "emitiendo" and v["health"] in ("ok", "waiting") and v["waiting"] >= 0


def test_hanging_up_while_opening_is_not_a_failure(tmp_path):
    """Plex cuelga antes de que haya vídeo (zapeo): la variante que se abría no queda enfriándose."""
    engine = FakeEngine({A: (5.0, [b"a"]), B: (5.0, [b"b"])})
    hist = History(MemState())

    async def go():
        t = Tuner(settings(tmp_path), engine, hist)
        task = asyncio.create_task(t.open(channel(A, B), "plex"))
        await asyncio.sleep(0.5)  # ya se abrieron las dos (hedge_after = 0,3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return t

    t = run(go())
    assert engine.opened == [A, B] and not t.sessions
    assert not any(h.get("fails") for h in hist.data.values())


def test_timeout_still_counts_as_failure(tmp_path):
    engine = FakeEngine({A: (5.0, [b"a"])})
    hist = History(MemState())

    async def go():
        t = Tuner(settings(tmp_path), engine, hist)
        t.settings.data["tune"]["timeout"] = 0.5
        try:
            await t.open(channel(A), "plex")
        except Unavailable:
            return True

    assert run(go()) and hist.data[A]["last_fail_why"] == "sin vídeo a tiempo"


def test_engine_down_is_not_the_variants_fault(tmp_path):
    """502 = el motor no responde (reiniciándose): no enfría las variantes del canal."""
    engine = FakeEngine({A: 502, B: 502, C: 503})
    hist = History(MemState())

    async def go():
        t = Tuner(settings(tmp_path), engine, hist)
        try:
            await t.open(channel(A, B, C), "plex")
        except Unavailable:
            return True

    assert run(go()) and engine.opened == [A, B, C]
    assert not hist.data.get(A, {}).get("fails") and not hist.data.get(B, {}).get("fails")
    assert hist.data[C]["fails"] == 1  # un 503 sí es de la variante


def test_second_winner_in_the_same_round_is_not_a_failure(tmp_path):
    engine = FakeEngine({A: (0.5, [b"a"]), B: (0.2, [b"b"])})
    hist = History(MemState())

    async def go():
        t = Tuner(settings(tmp_path), engine, hist)
        task = asyncio.create_task(t.open(channel(A, B), "plex"))
        await asyncio.sleep(0.35)  # B ya se lanzó (hedge_after = 0,3)
        time.sleep(0.5)  # noqa: ASYNC251 - el bucle parado: las dos terminan en la misma vuelta
        _, rest = await task
        await rest.aclose()

    run(go())
    assert engine.closed == 2  # la perdedora se cierra al perder y la ganadora al acabar la sesión
    assert not any(h.get("fails") for h in hist.data.values())


def test_winner_is_closed_if_plex_hangs_up_while_losers_die(tmp_path):
    closed = []

    class Slow(FakeEngine):
        async def open(self, cid):
            async def close():
                closed.append(cid)

            if cid == A:  # la mejor no llega a dar vídeo y, al cancelarla, tarda en morir
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    await asyncio.shield(asyncio.sleep(0.6))
                    raise
            await asyncio.sleep(0.1)

            async def chunks():
                while True:
                    yield b"b"
                    await asyncio.sleep(0.05)

            return Opened(200, chunks(), close)

    async def go():
        t = Tuner(settings(tmp_path), Slow(), History(MemState()))
        task = asyncio.create_task(t.open(channel(A, B), "plex"))
        await asyncio.sleep(0.7)  # B ganó a los ~0,4 s; se espera a que A termine de morir
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0.6)
        return t

    t = run(go())
    assert closed == [B] and not t.sessions


def test_killing_a_session_nobody_reads_does_not_hang(tmp_path):
    """Modo "none" con la cola llena (el cliente no lee): cerrar desde la interfaz termina y cierra el origen."""

    class Endless(FakeEngine):
        async def open(self, cid):
            async def close():
                self.closed += 1

            async def chunks():
                while True:
                    yield b"x" * 1000
                    await asyncio.sleep(0)

            return Opened(200, chunks(), close)

    engine = Endless()

    async def go():
        t = Tuner(settings(tmp_path), engine, History(MemState()))
        _, rest = await t.open(channel(A), "plex")
        s = next(iter(t.sessions.values()))
        while not s.remux.queue.full():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        assert await asyncio.wait_for(t.kill(s.id), 3)
        assert [x async for x in rest] == []  # quien siguiera leyendo ve el final, no se queda esperando

    run(go())
    assert engine.closed == 1


def test_retune_keeps_the_only_live_variant(tmp_path):
    """Volver a entrar pide otra variante, pero si la que se veía es la única viva no se aparta:
    el canal se quedaría dando 503 hasta que caducara el veto."""
    engine = FakeEngine({A: [b"a"] * 3, B: [b"b"] * 3})
    hist = History(MemState())
    s = settings(tmp_path, "retune_min_served = 0\n")
    assert Settings(None)["tune"]["retune_veto"] <= 300

    async def go(live, prepare=lambda: None):
        t = Tuner(s, engine, hist, live=lambda: live)
        ch = channel(A, B)
        prepare()
        _, rest = await t.open(ch, "plex")
        await rest.aclose()
        first, rest = await t.open(ch, "plex")
        await rest.aclose()
        return first

    assert run(go({A})) == b"a" and "veto_until" not in hist.data[A]  # B no está en el índice de vivos
    hist.data.clear()
    assert run(go({A, B}, lambda: hist.failed(B, "respondió 503"))) == b"a"  # B está enfriándose
    hist.data.clear()
    assert run(go({A, B})) == b"b" and hist.data[A]["veto_until"] > time.time()  # hay otra viva: salta
    hist.data.clear()
    # no sale en el índice, pero abrió bien hace poco: vale como alternativa
    assert run(go({A}, lambda: hist.opened(B, 1.0))) == b"b"

import asyncio
import time

from acetuner.remux import Remux


def test_health_for_the_tuner_led():
    r = Remux("none", "ffmpeg", [], 30)
    assert (r.health(), r.waiting()) == ("ok", 0.0)
    r.waiting_since = time.monotonic() - 5
    assert r.health() == "waiting" and 4 < r.waiting() < 6
    r.waiting_since = time.monotonic() - 20
    assert r.health() == "lost"


def test_waiting_resets_when_a_chunk_arrives():
    r = Remux("none", "ffmpeg", [], 30)

    async def chunks():
        yield b"x"

    async def go():
        it = chunks()
        assert await r._next(it) == b"x"

    asyncio.run(go())
    assert r.waiting_since is None and r.health() == "ok"


def test_stop_with_a_full_queue_does_not_hang():
    r = Remux("none", "ffmpeg", [], 30)

    async def chunks():
        while True:
            yield b"x"
            await asyncio.sleep(0)

    async def go():
        await r.start(chunks())
        while not r.queue.full():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        await asyncio.wait_for(r.stop(), 2)
        return await r.read()

    assert asyncio.run(go()) is None


def test_the_end_reaches_a_slow_reader():
    """Sin cerrar desde fuera, el final no se pierde aunque la cola esté llena cuando acaba la entrada."""
    r = Remux("none", "ffmpeg", [], 30)

    async def chunks():
        for _ in range(64):
            yield b"x"

    async def go():
        await r.start(chunks())
        await asyncio.sleep(0.1)
        got = []
        while (data := await asyncio.wait_for(r.read(), 2)) is not None:
            got.append(data)
        return len(got)

    assert asyncio.run(go()) == 64


def test_gaps_between_pieces_are_not_stalls():
    """Un P2P entrega una pieza cada pocos segundos: eso no es estar parado. Un hueco de verdad, sí."""
    r = Remux("none", "ffmpeg", [], 30)
    for _ in range(20):
        r._gap(3.5)  # una pieza de 1 MiB cada 3,5 s
        r._gap(0.01)  # y sus trozos, seguidos
    assert (r.stalled, r.stalls) == (0.0, 0) and 3.4 < r.piece_every < 3.6
    assert r.stall_gap() > 10  # 3 × lo normal entre piezas
    r._gap(9.0)  # dentro de lo normal para este canal
    assert r.stalls == 0
    r._gap(20.0)
    assert r.stalls == 1 and 15 < r.stalled < 17  # lo que tardó de más, no el hueco entero
    fast = Remux("none", "ffmpeg", [], 30)  # un canal que llega seguido: el mínimo son 8 s
    fast._gap(7.0)
    fast._gap(9.0)
    assert fast.stalls == 1 and fast.piece_every <= 5.0


def test_pace_goes_before_the_input_and_only_there():
    from acetuner.remux import pace_options, with_pace
    from acetuner.settings import Settings

    rx = Settings(None)["remux"]
    assert pace_options(rx) == []  # apagado por defecto
    rx = {**rx, "pace": True}
    pace = pace_options(rx)
    assert pace == ["-readrate", "1", "-readrate_initial_burst", "2.5", "-readrate_catchup", "1.5"]
    args = with_pace(rx["args"], pace)
    i = args.index("-i")
    assert args[i - 6 : i] == pace and args[i + 1] == "pipe:0" and args[-1] == "pipe:1"
    assert (
        args[args.index("-flush_packets") + 1] == "0"
        and rx["args"][rx["args"].index("-flush_packets") + 1] == "1"
    )
    assert Remux("ffmpeg", "ffmpeg", args, 30).paced and not Remux("none", "ffmpeg", args, 30).paced
    assert pace_options({**rx, "pace": False}) == [] and with_pace(rx["args"], []) == rx["args"]
    assert pace_options({**rx, "pace_burst": 0, "pace_catchup": 1}) == ["-readrate", "1"]
    own = ["-re", "-i", "pipe:0", "-f", "mpegts", "pipe:1"]  # quien ya lo pone a mano en config.toml
    assert with_pace(own, pace) == own and with_pace(["-i", "otra"], pace) == ["-i", "otra"]


def test_pace_falls_back_to_what_ffmpeg_accepts(monkeypatch):
    from acetuner import remux

    full = ["-readrate", "1", "-readrate_initial_burst", "2.5", "-readrate_catchup", "1.5"]
    asked = []

    async def accepts(ffmpeg, opts):
        asked.append(opts)
        return "-readrate_catchup" not in opts if ffmpeg == "viejo" else False

    monkeypatch.setattr(remux, "_accepts", accepts)
    monkeypatch.setattr(remux, "_pace_cache", {})

    async def go():
        a = await remux.usable_pace("viejo", full)
        b = await remux.usable_pace("viejo", full)  # la segunda vez no se vuelve a probar
        return a, b, await remux.usable_pace("muy-viejo", full)

    a, b, c = asyncio.run(go())
    assert a == b == full[:4] and c == [] and len(asked) == 4


def test_ffmpeg_warnings_reach_the_log_without_flooding(caplog):
    import logging

    r = Remux("ffmpeg", "ffmpeg", [], 30, "canal")
    with caplog.at_level(logging.INFO, logger="acetuner"):
        for i in range(50):
            r._warn(f"aviso {i}")
        assert len(caplog.records) == 3 and r.muted == 47
        r.warned = [t - 60 for t in r.warned]  # pasa la ventana
        r._warn("otro")
    assert caplog.records[-1].getMessage() == "canal ffmpeg: otro (y 47 avisos más sin mostrar)"

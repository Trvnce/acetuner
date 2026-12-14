import asyncio

import pytest
from fastapi.testclient import TestClient

from acetuner.app import create_app
from acetuner.settings import Settings
from acetuner.tuner import Tuner, TunersFull, Unavailable

from .conftest import FakeEngine

CID_1 = "1" * 40
CID_2 = "2" * 40


def client_for(config_file, tmp_path, engine):
    return TestClient(create_app(config_file, tmp_path / "data", engine=engine))


def test_hdhr_endpoints(config_file, tmp_path):
    with client_for(config_file, tmp_path, FakeEngine()) as c:
        d = c.get("/discover.json").json()
        assert d["TunerCount"] == 2 and len(d["DeviceID"]) == 8
        assert d["BaseURL"] == "http://testserver"
        lineup = c.get("/lineup.json").json()
        assert lineup == [
            {"GuideNumber": "1000", "GuideName": "M+ LALIGA", "URL": "http://testserver/auto/v1000"},
            {"GuideNumber": "1001", "GuideName": "M+ LALIGA 2", "URL": "http://testserver/auto/v1001"},
        ]
        assert c.get("/lineup_status.json").json()["ScanPossible"] == 1
        assert "<UDN>uuid:" + d["DeviceID"] in c.get("/device.xml").text
        assert "/auto/v1000" in c.get("/playlist.m3u").text
        assert c.get("/api/status").json()["channels"]["total"] == 2
        st = c.get("/api/status").json()
        assert st["vpn"]["state"] is None  # la primera comprobación espera 15 s
        # sin nadie viendo no se pregunta al motor qué se sube
        assert st["upload"] == {"sharing": [], "rate": 0, "max_rate": None}
        assert set(st["next"]) == {"lists_in", "live_in"} and st["auth"] == {"password": False}
        guide = c.get("/xmltv.xml").text
        assert '<channel id="1000">' in guide and 'channel="1001"' in guide
        # el DeviceID se conserva entre arranques
    with client_for(config_file, tmp_path, FakeEngine()) as c:
        assert c.get("/discover.json").json()["DeviceID"] == d["DeviceID"]


def test_tune_streams_best_variant(config_file, tmp_path):
    engine = FakeEngine({CID_2: [b"a" * 188, b"b" * 188]})
    with client_for(config_file, tmp_path, engine) as c:
        r = c.get("/auto/v1000")
        assert r.status_code == 200
        assert r.headers["content-type"] == "video/mp2t"
        assert r.content == b"a" * 188 + b"b" * 188
        assert engine.opened == [CID_2]  # "*" antes que "**"
        assert c.get("/api/status").json()["tuners"]["sessions"] == []


def test_tune_dead_channel_is_503(config_file, tmp_path):
    with client_for(config_file, tmp_path, FakeEngine({CID_2: 503})) as c:
        r = c.get("/auto/v1000")
        assert r.status_code == 503
        assert c.get("/auto/v9999").status_code == 404


def test_tune_timeout_is_503(config_file, tmp_path):
    with client_for(config_file, tmp_path, FakeEngine({CID_2: [b"x"]}, delay=10)) as c:
        assert c.get("/auto/v1000").status_code == 503


def _channel(uid, cid):
    from acetuner.catalog import Channel, Variant
    from acetuner.normalize import parse_name
    from acetuner.sources import Entry

    e = Entry("p", 0, uid, cid)
    return Channel(uid, 1, uid, None, None, None, True, [Variant(e, parse_name(uid), 0)])


def test_tuner_count(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[server]\ntuner_count = 1\n[remux]\nmode = "none"\n', encoding="utf-8")
    engine = FakeEngine({CID_1: [b"x"] * 3, CID_2: [b"y"]})

    async def go():
        t = Tuner(Settings(cfg), engine)
        a, b = _channel("a", CID_1), _channel("b", CID_2)
        first, rest = await t.open(a, "plex")
        assert first == b"x"
        with pytest.raises(TunersFull):
            await t.open(b, "plex")
        # el mismo canal no gasta otro sintonizador
        _first2, rest2 = await t.open(a, "otro")
        await rest2.aclose()
        await rest.aclose()
        assert t.sessions == {}
        _first3, rest3 = await t.open(b, "plex")  # liberado
        await rest3.aclose()
        with pytest.raises(Unavailable):
            await t.open(_channel("c", "3" * 40), "plex")
        assert t.sessions == {}

    asyncio.run(go())


def test_ffmpeg_remux(tmp_path, sample_ts):
    """Pasa un TS real por ffmpeg -c copy y comprueba que sale MPEG-TS."""
    cfg = tmp_path / "c.toml"
    cfg.write_text("[tune]\ntimeout = 10\n", encoding="utf-8")
    chunks = [sample_ts[i : i + 188 * 50] for i in range(0, len(sample_ts), 188 * 50)]
    engine = FakeEngine({CID_1: chunks})

    async def go():
        t = Tuner(Settings(cfg), engine)
        first, rest = await t.open(_channel("a", CID_1), "plex")
        out = first + b"".join([c async for c in rest])
        return out

    out = asyncio.run(go())
    assert len(out) > 188 * 10
    assert out[0] == 0x47 and out[188] == 0x47  # sincronismo MPEG-TS


def test_background_loop_survives_an_error(monkeypatch):
    """Un error inesperado en una vuelta de `watch_live` se registra y la tarea sigue."""
    from types import SimpleNamespace

    from acetuner import app as app_module

    r = app_module.Refresher(SimpleNamespace())
    calls = []

    async def check(client):
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("entrada rara")
        return 0.01

    real_sleep = asyncio.sleep
    monkeypatch.setattr(r, "check_live", check)
    monkeypatch.setattr(app_module.asyncio, "sleep", lambda s: real_sleep(0.01))

    async def go():
        task = asyncio.create_task(r.watch_live())
        await real_sleep(0.3)
        assert not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    assert len(calls) > 2

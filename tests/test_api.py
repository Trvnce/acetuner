"""F4: la API de la interfaz (capa manual, guardas de escritura) y los estáticos."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from acetuner.app import create_app

from .conftest import FakeEngine

CID_1, CID_2 = "1" * 40, "2" * 40
W = {"X-AceTuner": "1"}


@pytest.fixture
def client(config_file, tmp_path):
    with TestClient(create_app(config_file, tmp_path / "data", engine=FakeEngine())) as c:
        yield c


def uid_of(c, number):
    return next(x["uid"] for x in c.get("/api/channels").json() if x["number"] == number)


def numbers(c):
    return {x["uid"]: x["number"] for x in c.get("/api/channels").json()}


def test_patch_sets_and_restores(client, tmp_path):
    c = client
    uid = uid_of(c, 1000)
    before = numbers(c)
    r = c.patch(
        f"/api/channels/{uid}", json={"name": "  Mi LaLiga ", "group": "Fútbol", "enabled": False}, headers=W
    )
    assert r.status_code == 200, r.text
    ch = r.json()
    assert ch["name"] == "Mi LaLiga" and ch["group"] == "Fútbol" and ch["enabled"] is False
    assert ch["manual"]["name"] == "Mi LaLiga" and ch["auto"]["name"] == "M+ LALIGA"
    saved = json.loads((tmp_path / "data" / "channels.json").read_text(encoding="utf-8"))
    assert saved["channels"][uid]["name"] == "Mi LaLiga"
    # el lineup de Plex lo refleja (desactivado = fuera)
    assert [x["GuideNumber"] for x in c.get("/lineup.json").json()] == ["1001"]
    # clave ausente no toca; null vuelve a automático
    ch = c.patch(f"/api/channels/{uid}", json={"enabled": None}, headers=W).json()
    assert ch["enabled"] is True and ch["name"] == "Mi LaLiga"
    ch = c.patch(f"/api/channels/{uid}", json={"name": ""}, headers=W).json()
    assert ch["name"] == "M+ LALIGA" and ch["manual"]["name"] is None
    assert numbers(c) == before


def test_manual_survives_refresh(client):
    c = client
    uid = uid_of(c, 1001)
    c.patch(f"/api/channels/{uid}", json={"logo": "https://e/x.png"}, headers=W)
    c.app.state.refresher.rebuild()
    assert next(x for x in c.get("/api/channels").json() if x["uid"] == uid)["logo"] == "https://e/x.png"


@pytest.mark.parametrize(
    "body",
    [
        {"number": 1500},
        {"color": "rojo"},
        {"enabled": "sí"},
        {"logo": "javascript:alert(1)"},
        {"name": "x" * 81},
        {"name": "a\nb"},
        {"disabled_variants": ["nope"]},
        ["name"],
    ],
)
def test_patch_rejects(client, body):
    uid = uid_of(client, 1000)
    before = numbers(client)
    assert client.patch(f"/api/channels/{uid}", json=body, headers=W).status_code == 422
    assert numbers(client) == before


def test_patch_unknown_channel(client):
    assert client.patch("/api/channels/nope", json={"name": "x"}, headers=W).status_code == 404


def test_write_guard(client):
    c = client
    uid = uid_of(c, 1000)
    assert c.patch(f"/api/channels/{uid}", json={"name": "x"}).status_code == 403
    assert c.patch(f"/api/channels/{uid}", json={"name": "x"},
                   headers={**W, "Origin": "http://evil.example.com"}).status_code == 403  # fmt: skip
    assert c.patch(f"/api/channels/{uid}", json={"name": "x"},
                   headers={**W, "Host": "evil.example.com"}).status_code == 403  # fmt: skip
    assert c.patch(f"/api/channels/{uid}", json={"name": "x"},
                   headers={**W, "Host": "192.168.1.20:18410", "Origin": "http://192.168.1.20:18410"}).status_code == 200  # fmt: skip
    assert c.post("/api/refresh").status_code == 403
    assert c.post("/api/refresh", headers=W).status_code == 200
    # lo de Plex sigue abierto
    assert c.post("/lineup.post").status_code == 200
    assert c.get("/api/status").status_code == 200


def test_bulk(client):
    c = client
    before = numbers(c)
    r = c.post("/api/channels/bulk", json={"uids": list(before), "set": {"enabled": False}}, headers=W)
    assert r.json()["changed"] == 2
    assert c.get("/lineup.json").json() == []
    assert numbers(c) == before
    assert c.post("/api/channels/bulk", json={"uids": ["nope"], "set": {}}, headers=W).status_code == 404


def test_disabled_variant_goes_last(client):
    c = client
    uid = uid_of(c, 1000)
    st = c.app.state
    first = st.tuner.order(st.catalog.by_number("1000"))[0].cid
    assert first == CID_2
    ch = c.patch(f"/api/channels/{uid}", json={"disabled_variants": [CID_2]}, headers=W).json()
    order = st.tuner.order(st.catalog.by_number("1000"))
    assert order[-1].cid == CID_2 and order[0].cid != CID_2
    v = next(v for v in ch["variants"] if v["cid"] == CID_2)
    assert v["disabled"] and v["order"] == len(order) - 1
    # solo este canal con «cada variante, un canal»; la apartada no tiene número propio
    ch = c.patch(f"/api/channels/{uid}", json={"variant_mode": "separate"}, headers=W).json()
    assert ch["variant_mode"] == "separate" and ch["auto"]["variant_mode"] == "backup"
    assert [v["sub"] for v in ch["variants"] if v["cid"] == CID_2] == [None]
    numbers = [x["GuideNumber"] for x in c.get("/lineup.json").json()]
    assert "1000.1" in numbers and "1000" not in numbers and "1001" in numbers  # el otro, con respaldos
    ch = c.patch(f"/api/channels/{uid}", json={"variant_mode": None}, headers=W).json()
    assert ch["variant_mode"] == "backup"  # vuelve al general
    assert c.patch(f"/api/channels/{uid}", json={"variant_mode": "subcanales"}, headers=W).status_code == 422
    assert c.patch(f"/api/channels/{uid}", json={"subchannels": True}, headers=W).status_code == 422


def test_variant_view_and_forgive(client):
    c = client
    st = c.app.state
    st.history.get(CID_2).update(veto_until=time.time() + 600, fails=2, cooldown_until=time.time() + 60,
                                 sessions=[[100, 50]])  # fmt: skip
    st.live = {CID_1}
    ch = c.get(f"/api/channels/{uid_of(c, 1000)}").json()
    v2 = next(v for v in ch["variants"] if v["cid"] == CID_2)
    v1 = next(v for v in ch["variants"] if v["cid"] == CID_1)
    assert v2["veto_in"] > 500 and v2["cooldown_in"] > 0 and v2["health"] == 3
    assert v2["live"] is None  # fuera del índice y sin probar hace poco: no se sabe
    assert v1["live"] is True and v1["live_why"] == "index" and v1["order"] == 0
    # fuera del índice: viva si abrió bien hace poco, «falló» si lo último fue un fallo reciente
    st.history.get(CID_2).update(last_ok=time.time() - 60, last_fail=time.time() - 600)
    v2 = next(v for v in c.get(f"/api/channels/{uid_of(c, 1000)}").json()["variants"] if v["cid"] == CID_2)
    assert v2["live"] is True and v2["live_why"] == "opened"
    st.history.get(CID_2).update(last_fail=time.time() - 10)
    v2 = next(v for v in c.get(f"/api/channels/{uid_of(c, 1000)}").json()["variants"] if v["cid"] == CID_2)
    assert v2["live"] is False and v2["live_why"] == "failed"
    st.history.get(CID_2).update(last_ok=None, last_fail=time.time() - 3 * 3600)
    v2 = next(v for v in c.get(f"/api/channels/{uid_of(c, 1000)}").json()["variants"] if v["cid"] == CID_2)
    assert v2["live"] is None
    assert c.post(f"/api/variants/{CID_2}/forgive", headers=W).status_code == 200
    h = st.history.data[CID_2]
    assert "veto_until" not in h and "cooldown_until" not in h and h["fails"] == 0
    assert c.post("/api/variants/xyz/forgive", headers=W).status_code == 422


def test_epg_id_wakes_guide(client):
    c = client
    g = c.app.state.guide
    g.urgent = False
    r = c.patch(f"/api/channels/{uid_of(c, 1000)}", json={"epg_id": "No.Existe"}, headers=W).json()
    assert g.urgent and r["warnings"]
    assert r["epg_id"] == "No.Existe"


def test_kill_unknown_session(client):
    assert client.delete("/api/sessions/99", headers=W).status_code == 404


def test_root_and_ui(client):
    c = client
    r = c.get("/", headers={"Accept": "text/html,application/xhtml+xml"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/ui/"
    assert "<UDN>" in c.get("/").text  # Plex no pide HTML
    r = c.get("/ui/")
    assert r.status_code == 200 and "AceTuner" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert c.get("/ui/app.js").headers["content-type"].startswith("text/javascript")
    assert c.get("/ui/style.css").status_code == 200
    font = c.get("/ui/fonts/funnel-display-latin.woff2")
    assert font.headers["content-type"] == "font/woff2" and font.content[:4] == b"wOF2"
    assert "googleapis" not in c.get("/ui/").text
    assert c.get("/ui/../config.toml").status_code == 404
    assert c.get("/ui/__init__.py").status_code == 404

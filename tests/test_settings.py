"""F4b: capa de ajustes de la interfaz (/data/settings.json) sobre config.toml, y modo edición."""

import json

import pytest
from fastapi.testclient import TestClient

from acetuner.app import create_app
from acetuner.settings import Settings, compose_lists, empty_web
from acetuner.webconfig import Invalid, validate

from .conftest import FakeEngine

W = {"X-AceTuner": "1"}


def test_compose_lists_order_off_added():
    file = {"a": "http://a", "b": "http://b"}
    web = {"added": {"c": "http://c", "a": "http://otra"}, "off": ["b"], "order": ["c", "a"]}
    assert compose_lists(file, web) == {"c": "http://c", "a": "http://a"}
    # una lista nueva en config.toml aparece al final
    assert list(compose_lists({**file, "d": "http://d"}, web)) == ["c", "a", "d"]


def test_overlay_wins_and_survives_reload(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[sources.lists]\nuno = "http://u"\n[epg]\ndays = 5\n', encoding="utf-8")
    s = Settings(cfg, tmp_path / "settings.json")
    web = empty_web()
    web["values"] = {"epg": {"days": 3}}
    web["lists"]["added"] = {"dos": "http://d"}
    s.save_web(web)
    assert s["epg"]["days"] == 3 and list(s["sources"]["lists"]) == ["uno", "dos"]
    cfg.write_text('[sources.lists]\nuno = "http://u2"\n[epg]\ndays = 7\npast_hours = 1\n', encoding="utf-8")
    assert s.reload_if_changed(force=True)
    assert (
        s["epg"]["days"] == 3 and s["epg"]["past_hours"] == 1 and s["sources"]["lists"]["uno"] == "http://u2"
    )
    # y se lee de disco al arrancar
    s2 = Settings(cfg, tmp_path / "settings.json")
    assert s2["epg"]["days"] == 3 and "dos" in s2["sources"]["lists"]


def test_corrupt_overlay_is_set_aside(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text("{no es json", encoding="utf-8")
    s = Settings(None, p)
    assert s.web == empty_web()
    assert (tmp_path / "settings.json.bad").exists()


@pytest.mark.parametrize(
    "body",
    [
        {"values": {"server": {"port": 1}}},
        {"values": {"engine": {"command": ["sh"]}}},
        {"values": {"epg": {"days": 99}}},
        {"values": {"epg": {"days": True}}},
        {"values": {"tune": {"timeout": float("nan")}}},
        {"values": {"tune": {"hedge_after": 30, "timeout": 10}}},
        {"values": {"tune": {"live_every": 10}}},
        {"lists": {"added": {"../x": "http://x"}}},
        {"lists": {"added": {"_all": "http://x"}}},
        {"lists": {"added": {"amigos": "http://x"}}},  # ya está en config.toml
        {"lists": {"added": {"local": "/etc/passwd"}}},
        {"lists": {"added": {"rara": "file:///etc/passwd"}}},
        {"epg": {"added": ["ftp://x/g.xml"]}},
        {"epg": {"added": ["http://x/a b.xml"]}},
        {"lists": ["no", "es", "un", "objeto"]},
        {"epg": "tampoco"},
        {"epg": {"added": ["http://[::1/g.xml"]}},
    ],
)
def test_validate_rejects(body):
    file = Settings(None).data
    file["sources"]["lists"] = {"amigos": "http://a"}
    with pytest.raises(Invalid):
        validate(body, file)


def test_validate_drops_unknown_names():
    file = Settings(None).data
    file["sources"]["lists"] = {"amigos": "http://a"}
    web = validate({"lists": {"off": ["amigos", "nope"], "order": ["nope", "amigos"]}}, file)
    assert web["lists"]["off"] == ["amigos"] and web["lists"]["order"] == ["amigos"]


# ------------------------------------------------------------------ por HTTP


def app_with(config_file, tmp_path, extra=""):
    if extra:
        config_file.write_text(config_file.read_text(encoding="utf-8") + extra, encoding="utf-8")
    return TestClient(create_app(config_file, tmp_path / "data", engine=FakeEngine()))


def test_put_settings_adds_list_and_ignores_guide(config_file, tmp_path, m3u_file):
    # la lista de prueba apunta a esta máquina para fallar deprisa: hay que permitirlo (net.py)
    with app_with(config_file, tmp_path, "[server]\nallow_loopback = true\n") as c:
        st = c.app.state
        got = c.get("/api/settings").json()
        assert [x["name"] for x in got["lists"]] == ["prueba"]
        announced = [g for g in got["guides"] if g["origin"] == "list"]
        assert announced and announced[0]["url"] == "https://example.org/guia.xml"
        body = {
            "values": {"epg": {"days": 3}},
            "lists": {"added": {"otra": "http://127.0.0.1:9/otra.m3u"}, "order": ["otra", "prueba"]},
            "epg": {"ignored": ["https://example.org/guia.xml"]},
        }
        r = c.put("/api/settings", json=body, headers=W)
        assert r.status_code == 200, r.text
        assert st.sources.order() == ["otra", "prueba"]
        assert st.settings["epg"]["days"] == 3
        assert "https://example.org/guia.xml" not in st.guide.urls()
        saved = json.loads((tmp_path / "data" / "settings.json").read_text(encoding="utf-8"))
        assert saved["lists"]["added"] == {"otra": "http://127.0.0.1:9/otra.m3u"}
        # desactivar la de config.toml y quitar la de la web
        r = c.put("/api/settings", json={"lists": {"off": ["prueba"]}}, headers=W)
        assert st.sources.order() == [] and r.json()["lists"] == [
            {"name": "prueba", "url": str(m3u_file.as_posix()), "origin": "file", "enabled": False, "mode": "channels",
             "entries": None, "iptv": None, "error": None, "last_ok": None},
        ]  # fmt: skip
        assert c.put("/api/settings", json={"values": {"epg": {"days": 40}}}, headers=W).status_code == 422
        assert c.put("/api/settings", json={}).status_code == 403


def test_no_password_means_editable(config_file, tmp_path):
    with app_with(config_file, tmp_path) as c:
        assert c.get("/api/session").json() == {"auth_required": False, "can_edit": True}
        assert c.post("/api/refresh", headers=W).status_code == 200


def test_password_mode(config_file, tmp_path, monkeypatch):
    monkeypatch.setattr("acetuner.auth.FAIL_DELAY", 0)
    with app_with(config_file, tmp_path, '[server]\npassword = "secreta"\n') as c:
        assert c.get("/api/session").json() == {"auth_required": True, "can_edit": False}
        # leer y lo de Plex, abierto
        assert c.get("/api/status").status_code == 200
        assert c.get("/api/settings").status_code == 200
        assert "secreta" not in c.get("/api/settings").text
        assert c.get("/lineup.json").status_code == 200
        assert c.post("/lineup.post").status_code == 200
        # escribir, no
        assert c.post("/api/refresh", headers=W).status_code == 401
        assert c.put("/api/settings", json={}, headers=W).status_code == 401
        assert c.post("/api/login", json={"password": "secreta"}).status_code == 403  # sin cabecera
        assert c.post("/api/login", json={"password": "mal"}, headers=W).status_code == 401
        r = c.post("/api/login", json={"password": "secreta"}, headers=W)
        assert r.status_code == 200
        cookie = r.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie and "path=/api" in cookie
        assert c.get("/api/session").json()["can_edit"] is True
        assert c.post("/api/refresh", headers=W).status_code == 200
        # cookie manipulada
        token = c.cookies.get("acetuner_session")
        c.cookies.set("acetuner_session", token[:-1] + ("0" if token[-1] != "0" else "1"), path="/api")
        assert c.post("/api/refresh", headers=W).status_code == 401
        # cambiar la contraseña cierra las sesiones
        c.cookies.set("acetuner_session", token, path="/api")
        assert c.post("/api/refresh", headers=W).status_code == 200
        monkeypatch.setenv("ACETUNER_PASSWORD", "otra")
        assert c.post("/api/refresh", headers=W).status_code == 401
        c.post("/api/logout", headers=W)


def test_login_lockout(config_file, tmp_path, monkeypatch):
    monkeypatch.setattr("acetuner.auth.FAIL_DELAY", 0)
    with app_with(config_file, tmp_path, '[server]\npassword = "secreta"\n') as c:
        for _ in range(5):
            assert c.post("/api/login", json={"password": "x"}, headers=W).status_code == 401
        r = c.post("/api/login", json={"password": "secreta"}, headers=W)
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 0


def test_variants_mode_is_a_choice_and_old_keys_are_dropped(config_file, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "settings.json").write_text(
        '{"values": {"channels": {"subchannels": true, "variants_max": 2}}}', encoding="utf-8"
    )
    with app_with(config_file, tmp_path) as c:
        got = c.get("/api/settings").json()["values"]
        assert "channels.subchannels" not in got
        mode = got["channels.variants"]
        assert (mode["kind"], mode["value"], mode["options"]) == ("choice", "backup", ["backup", "separate"])
        assert got["channels.variants_max"]["value"] == 2
        assert c.app.state.settings.web["values"] == {"channels": {"variants_max": 2}}


def test_variants_mode_validation():
    file = Settings(None).file
    ok = validate({"values": {"channels": {"variants": "separate"}}}, file)
    assert ok["values"] == {"channels": {"variants": "separate"}}
    with pytest.raises(Invalid):
        validate({"values": {"channels": {"variants": "subcanales"}}}, file)
    with pytest.raises(Invalid):
        validate({"values": {"channels": {"subchannels": True}}}, file)


def test_entry_rules_over_http(config_file, tmp_path):
    with app_with(config_file, tmp_path) as c:
        st = c.app.state
        rule = {"action": "exclude", "field": "name", "value": "laliga 2"}
        assert c.post("/api/rules/preview", json={"rules": [rule]}, headers=W).json() == {
            "total": 2,
            "enabled": 1,
        }
        assert c.post("/api/rules/preview", json={"entry": "none"}, headers=W).json()["enabled"] == 0
        assert c.post("/api/rules/preview", json={"entry": "algunos"}, headers=W).status_code == 422
        r = c.put("/api/settings", json={"rules": [rule, rule]}, headers=W)
        assert r.status_code == 200, r.text
        assert r.json()["rules"] == [{**rule, "origin": "web"}]  # sin repetidas
        assert r.json()["rules_preview"] == {"total": 2, "enabled": 1}
        assert [ch.name for ch in st.catalog.channels if ch.enabled] == ["M+ LALIGA"]
        assert [x["GuideNumber"] for x in c.get("/lineup.json").json()] == ["1000"]
        bad = {"action": "include", "field": "grupo", "value": "x"}
        assert c.put("/api/settings", json={"rules": [bad]}, headers=W).status_code == 422
        empty = {"action": "include", "field": "name", "value": "  "}
        assert c.put("/api/settings", json={"rules": [empty]}, headers=W).status_code == 422


def test_reads_check_host_and_mask_urls_for_viewers(config_file, tmp_path, monkeypatch):
    """Leer /api pide un Host de la LAN, y quien no ha entrado no ve la query de las direcciones."""
    from acetuner.api import mask_url

    assert mask_url("http://u:p@tv.es:8080/get.php?username=a&password=b") == "http://…@tv.es:8080/get.php?…"
    assert (
        mask_url("https://tv.es/lista.m3u") == "https://tv.es/lista.m3u"
        and mask_url("/ruta/l.m3u") == "/ruta/l.m3u"
    )
    assert (
        mask_url("HTTPStatusError: 403 for url 'http://tv.es/g?k=1'")
        == "HTTPStatusError: 403 for url 'http://tv.es/g?…'"
    )

    monkeypatch.setattr("acetuner.auth.FAIL_DELAY", 0)
    secret = "http://127.0.0.1:9/get.php?username=yo&password=clave"
    guide = "http://127.0.0.1:9/guia.xml?token=abc"
    extra = f'[server]\npassword = "secreta"\n[epg]\nsources = ["{guide}"]\n'
    config_file.write_text(
        config_file.read_text(encoding="utf-8").replace(
            "[sources.lists]\n", f'[sources.lists]\nde_pago = "{secret}"\n'
        ),
        encoding="utf-8",
    )
    with app_with(config_file, tmp_path, extra) as c:
        for path in ("/api/status", "/api/settings", "/api/channels", "/api/session"):
            assert c.get(path, headers={"Host": "evil.example.com"}).status_code == 403
            assert c.get(path, headers={"Host": "192.168.1.20:18410"}).status_code == 200
        assert (
            c.get("/lineup.json", headers={"Host": "plex.example.com"}).status_code == 200
        )  # lo de Plex, no
        for path in ("/api/status", "/api/settings"):
            text = c.get(path).text
            assert "clave" not in text and "token=abc" not in text and "get.php?…" in text
        # lo enmascarado no se puede guardar de vuelta
        assert c.post("/api/login", json={"password": "secreta"}, headers=W).status_code == 200
        got = c.get("/api/settings").json()
        assert [x["url"] for x in got["lists"] if x["name"] == "de_pago"] == [secret]
        assert guide in [g["url"] for g in got["guides"]] and secret in c.get("/api/status").text
        bad = {"lists": {"added": {"otra": "http://127.0.0.1:9/l.m3u?…"}}}
        assert c.put("/api/settings", json=bad, headers=W).status_code == 422


def test_bad_bodies_are_422_not_500(config_file, tmp_path):
    with app_with(config_file, tmp_path) as c:
        h = {**W, "Content-Type": "application/json"}
        assert c.put("/api/settings", content=b"{esto no es json", headers=h).status_code == 422
        assert c.post("/api/login", content=b"", headers=h).status_code == 422
        assert c.put("/api/settings", json={"lists": [1]}, headers=W).status_code == 422
        big = b'{"x": "' + b"a" * (1024 * 1024) + b'"}'
        assert c.put("/api/settings", content=big, headers=h).status_code == 413

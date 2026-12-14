from acetuner.catalog import Catalog, detect_showcase, group_key
from acetuner.normalize import parse_name
from acetuner.settings import Settings, compose
from acetuner.sources import Entry, content_id, parse_m3u
from acetuner.state import hdhr_checksum_ok, new_device_id

from .conftest import M3U

S = Settings(None)
S.data["channels"]["showcase_groups"] = ["DESTACADOS"]


def test_parse_name():
    n = parse_name("M+ LALIGA 1080P **")
    assert (n.key, n.quality, n.stars, n.display) == ("M+ LALIGA", 1080, 2, "M+ LALIGA")
    assert parse_name("M+ LALIGA 2 **").key == "M+ LALIGA 2"
    assert parse_name("M+ LaLiga HDR").key == "M+ LALIGA HDR"
    assert parse_name("⭐️ M+ LALIGA OP. 7").key == "M+ LALIGA"
    assert parse_name("⭐️ M+ LALIGA OP. 7").display == "M+ LALIGA"
    assert parse_name("⭐️ M+ LALIGA OP. 7").option == 7
    assert parse_name("Acción HD").key == "ACCION"
    uhd = parse_name("DAZN 1 4K")
    assert uhd.uhd and uhd.key == "DAZN 1 UHD"


def test_parse_m3u():
    entries, header = parse_m3u(M3U, "prueba")
    assert header["url-tvg"] == "https://example.org/guia.xml"
    assert [e.cid[0] for e in entries] == ["1", "2", "3", "4"]  # la entrada sin Ace se ignora
    assert entries[0].name == "M+ LALIGA 1080P **"
    assert entries[0].group == "⭐ DESTACADOS [MÁXIMA CALIDAD]"
    assert content_id("acestream://" + "A" * 40) == "a" * 40


def test_grouping():
    entries, _ = parse_m3u(M3U, "prueba")
    c = Catalog(None)
    c.rebuild(entries, ["prueba"], S)
    assert [(ch.number, ch.name) for ch in c.channels] == [(1000, "M+ LALIGA"), (1001, "M+ LALIGA 2")]
    laliga = c.channels[0]
    # por tvg-id y por nombre normalizado; "*" antes que "**"; sin calidad al final
    assert [v.cid[0] for v in laliga.variants] == ["2", "1", "4"]
    assert laliga.group == "⚽ LA LIGA"  # DESTACADOS es un grupo escaparate


def test_numbers_survive_rotation_and_restart(tmp_path):
    entries, _ = parse_m3u(M3U, "prueba")
    c = Catalog(tmp_path)
    c.rebuild(entries, ["prueba"], S)
    c.save()

    # los ids rotan, aparece un canal nuevo y cambia el orden de la lista
    rotated = [Entry(e.source, 10 - e.index, e.name, e.cid.replace(e.cid[0], "9"), e.attrs) for e in entries]
    rotated.append(Entry("prueba", 20, "DAZN 1 HD", "a" * 40, {"tvg-id": "DAZN 1 HD"}))
    c2 = Catalog(tmp_path)  # como tras reiniciar
    c2.rebuild(rotated, ["prueba"], S)
    nums = {ch.name: ch.number for ch in c2.channels}
    assert nums == {"M+ LALIGA": 1000, "M+ LALIGA 2": 1001, "DAZN 1": 1002}

    # un canal que desaparece de la lista sigue con su número, sin variantes
    c3 = Catalog(tmp_path)
    c3.rebuild(rotated[:1], ["prueba"], S)
    current = {ch.number: sum(not v.ghost for v in ch.variants) for ch in c3.channels}
    assert current == {1000: 1, 1001: 0}
    # …pero las variantes que desaparecen quedan 24 h como último recurso
    ch1001 = c3.by_number("1001")
    assert ch1001.variants and all(v.ghost for v in ch1001.variants)


def test_ghosts_expire_and_hidden_after_a_week(tmp_path, monkeypatch):
    import acetuner.catalog as cat

    entries, _ = parse_m3u(M3U, "prueba")
    c = Catalog(tmp_path)
    c.rebuild(entries, ["prueba"], S)
    c.save()
    t0 = cat.time.time()
    monkeypatch.setattr(cat.time, "time", lambda: t0 + 8 * 24 * 3600)
    c2 = Catalog(tmp_path)
    c2.rebuild(entries[:1], ["prueba"], S)
    assert c2.by_number("1001").variants == []
    assert c2.by_number("1001").enabled is False  # sin variantes desde hace más de 7 días
    assert c2.by_number("1000").enabled is True


def test_exclude_groups(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        '[channels]\nexclude_groups = ["la liga"]\nshowcase_groups = ["DESTACADOS"]\n', encoding="utf-8"
    )
    entries, _ = parse_m3u(M3U, "prueba")
    c = Catalog(None)
    c.rebuild(entries, ["prueba"], Settings(cfg))
    assert not any(ch.enabled for ch in c.channels)


def test_device_id():
    for _ in range(50):
        d = new_device_id()
        assert len(d) == 8 and hdhr_checksum_ok(int(d, 16))


def _entry(i, name, cid, **attrs):
    return Entry("p", i, name, cid, {k.replace("_", "-"): v for k, v in attrs.items()})


def _build(tmp_path, entries, cat=None):
    cat = cat or Catalog(tmp_path)
    cat.rebuild(entries, ["p"], S)
    return cat


def test_guide_logo_wins_over_list_logo(tmp_path):
    la1 = [_entry(0, "LA 1", "a" * 40, tvg_logo="https://lista/la1.png")]
    cat = _build(tmp_path, la1)
    uid = cat.channels[0].uid
    assert cat.channels[0].logo == "https://lista/la1.png"
    cat.set_guide(uid, {"name": "La 1", "logo": "https://guia/la1.png"})
    assert _build(tmp_path, la1, cat).channels[0].logo == "https://guia/la1.png"
    cat.set_manual(uid, {"logo": "https://mano/la1.png"})
    assert _build(tmp_path, la1, cat).channels[0].logo == "https://mano/la1.png"  # lo puesto a mano manda


def test_hdr_and_uhd_never_join_the_normal_channel(tmp_path):
    same = {"tvg_id": "M+ LaLiga"}
    entries = [
        _entry(0, "M+ LALIGA 1080", "a" * 40, **same),
        _entry(5, "M+ LALIGA 720", "f" * 40, **same),
        _entry(1, "M+ LALIGA HDR", "b" * 40, **same),
        _entry(2, "M+ LALIGA 1080 HDR", "c" * 40, **same),
        _entry(3, "M+ LALIGA 4K", "d" * 40, **same),
        _entry(4, "LALIGA TV", "e" * 40, **same),  # otro nombre, mismo tvg-id: sí se junta
    ]
    cat = _build(tmp_path, entries)
    got = {c.name: sorted(v.cid[0] for v in c.variants) for c in cat.channels}
    assert got == {"M+ LALIGA": ["a", "e", "f"], "M+ LALIGA HDR": ["b", "c"], "M+ LALIGA 4K": ["d"]}
    assert {c.tvg_id for c in cat.channels} == {"M+ LaLiga"}  # todos siguen con la guía del normal


def test_old_mixed_channels_are_split_once(tmp_path):
    import json

    old = {
        "version": 1, "next_number": 1001,
        "aliases": {"tvg:M+ LALIGA": "u1", "name:M+ LALIGA": "u1", "name:M+ LALIGA UHD": "u1",
                    "name:DAZN 1 UHD": "u2"},
        "channels": {u: {"uid": u, "number": n, "auto": {}, "auto_enabled": True}
                     for u, n in (("u1", 1000), ("u2", 1001))},
    }  # fmt: skip
    (tmp_path / "channels.json").write_text(json.dumps(old), encoding="utf-8")
    entries = [
        _entry(0, "M+ LALIGA", "a" * 40, tvg_id="M+ LaLiga"),
        _entry(1, "M+ LALIGA UHD", "b" * 40, tvg_id="M+ LaLiga"),
        _entry(2, "DAZN 1 4K", "c" * 40),
    ]
    cat = _build(tmp_path, entries)
    by = {c.number: (c.name, [v.cid[0] for v in c.variants]) for c in cat.channels}
    assert by[1000] == ("M+ LALIGA", ["a"])
    assert by[1001] == ("DAZN 1 4K", ["c"])  # solo UHD: conserva su número
    assert by[1002] == ("M+ LALIGA UHD", ["b"])


def _settings(tmp_path, toml):
    cfg = tmp_path / "rules.toml"
    cfg.write_text(toml, encoding="utf-8")
    return Settings(cfg)


RULES_ENTRIES = [
    _entry(0, "DAZN 1", "a" * 40, group_title="Deportes"),
    _entry(1, "La 1", "b" * 40, group_title="Generalistas"),
    _entry(2, "Canal Sur Andalucía", "c" * 40, group_title="Autonómicas"),
    _entry(3, "DAZN 1 4K", "d" * 40, group_title="Deportes"),
]


def _enabled(cat):
    return sorted(c.name for c in cat.channels if c.enabled)


def test_entry_rules_apply_to_existing_channels(tmp_path):
    cat = Catalog(tmp_path)
    cat.rebuild(RULES_ENTRIES, ["p"], _settings(tmp_path, ""))
    assert len(_enabled(cat)) == 4  # sin reglas: todos
    s = _settings(tmp_path, '[channels]\ninclude_groups = ["deportes", "GENERALISTAS"]\n')
    s.web["rules"] = [{"action": "exclude", "field": "name", "value": "4k"}]
    s.data = compose(s.file, s.web)
    cat.rebuild(RULES_ENTRIES, ["p"], s)
    assert _enabled(cat) == ["DAZN 1", "La 1"]
    uid = next(c.uid for c in cat.channels if c.name == "Canal Sur Andalucía")
    cat.set_manual(uid, {"enabled": True})  # lo puesto a mano manda
    cat.rebuild(RULES_ENTRIES, ["p"], s)
    assert _enabled(cat) == ["Canal Sur Andalucía", "DAZN 1", "La 1"]
    s.data["channels"]["entry"] = "none"
    cat.rebuild(RULES_ENTRIES, ["p"], s)
    assert _enabled(cat) == ["Canal Sur Andalucía"]
    assert cat.rules_preview("all", []) == {"total": 4, "enabled": 4}


def test_rule_fields():
    from acetuner.catalog import passes_rules

    rec = {"auto": {"name": "M+ LALIGA", "group": "⚽ Fútbol", "lists": ["amigos"]},
           "guide": {"name": "M+ LaLiga TV"}}  # fmt: skip
    inc = lambda field, value=None: [{"action": "include", "field": field, "value": value}]
    assert passes_rules(rec, "rules", inc("group", "futbol"))  # sin acentos ni mayúsculas
    assert passes_rules(rec, "rules", inc("name", "laliga tv"))  # también el nombre de la guía
    assert passes_rules(rec, "rules", inc("list", "AMIGOS"))
    assert not passes_rules(rec, "rules", inc("list", "principal"))
    assert passes_rules(rec, "rules", inc("guide"))
    assert not passes_rules({"auto": rec["auto"]}, "rules", inc("guide"))


def test_a_huge_list_is_not_loaded(tmp_path):
    import asyncio

    import httpx

    from acetuner.sources import Sources

    body = ("#EXTM3U\n#EXTINF:-1,Canal\nacestream://" + "a" * 40 + "\n").encode()

    def handler(request):
        return httpx.Response(200, content=body + b"#" * (300 * 1024 if "grande" in str(request.url) else 0))

    async def go():
        s = Sources(tmp_path)
        s.max_bytes = 200 * 1024
        s.configure({"normal": "http://x/normal.m3u", "grande": "http://x/grande.m3u"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            ok = await s.refresh(client)
        return ok, s

    ok, s = asyncio.run(go())
    assert not ok and len(s.states["normal"].entries) == 1
    assert s.states["grande"].entries == [] and "pasa de" in s.states["grande"].last_error


def test_history_forgets_ids_that_left_the_lists():
    import time

    from acetuner.ranking import History

    class Mem:
        def __init__(self):
            self.data = {}

        def save(self):
            pass

    h = History(Mem())
    now = time.time()
    h.data.update(
        en_lista={"last_ok": now - 90 * 86400},
        reciente={"last_fail": now - 86400},
        vieja={"last_ok": now - 90 * 86400, "sessions": [[100, 0]]},
        sin_fechas={"fails": 0},
    )
    assert h.prune({"en_lista"}) == 2 and set(h.data) == {"en_lista", "reciente"}


def test_group_key_ignores_emojis_and_accents():
    assert (
        group_key("⭐ DESTACADOS [MÁXIMA CALIDAD]")
        == group_key(" Destacados [maxima calidad]")
        == "DESTACADOS MAXIMA CALIDAD"
    )


def test_detect_showcase():
    # «top» repite canales de cuatro grupos; cada temático solo comparte con «top»
    groups_of = {f"liga{i}": {"liga", "top"} for i in range(3)}
    groups_of |= {f"cine{i}": {"cine", "top"} for i in range(3)}
    groups_of |= {"f1": {"f1", "top"}, "nba": {"nba", "top"}, "solo": {"cine"}}
    assert detect_showcase(groups_of) == {"top"}
    # dos escaparates: ninguno de los temáticos pasa por escaparate aunque comparta con los dos
    both = {ch: gs | {"hd"} for ch, gs in groups_of.items() if "top" in gs}
    assert detect_showcase({**groups_of, **both}) == {"top", "hd"}
    # sin escaparate no se marca nada, ni con grupos que se solapan de dos en dos
    assert detect_showcase({"a": {"x", "y"}, "b": {"x", "y"}, "c": {"x", "y"}}) == set()

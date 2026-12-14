import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest

from acetuner.engine import Engine, Opened

M3U = """#EXTM3U url-tvg="https://example.org/guia.xml"
#EXTINF:-1 tvg-id="M+ LaLiga HD" tvg-logo="https://e/l.png" group-title="⭐ DESTACADOS [MÁXIMA CALIDAD]",M+ LALIGA 1080P **
http://127.0.0.1:6878/ace/getstream?id=1111111111111111111111111111111111111111
#EXTINF:-1 tvg-id="M+ LaLiga HD" tvg-logo="https://e/l.png" group-title="⚽ LA LIGA",M+ LALIGA 1080P *
http://127.0.0.1:6878/ace/getstream?id=2222222222222222222222222222222222222222
#EXTINF:-1 tvg-id="M+ LaLiga 2 HD" group-title="⚽ LA LIGA",M+ LALIGA 2 **
acestream://3333333333333333333333333333333333333333
#EXTINF:-1 group-title="⚽ LA LIGA",⭐️ M+ LALIGA OP. 7
http://x/ace/getstream?id=4444444444444444444444444444444444444444
#EXTINF:-1 group-title="Otros",Canal sin ace
rtmp://example.org/video
"""


class FakeEngine(Engine):
    """Motor falso: `plan[cid]` = código HTTP, o una lista de trozos de bytes que sirve con 200;
    o `(segundos, lo anterior)` para que esa variante tarde en responder."""

    def __init__(self, plan=None, delay=0.0):
        self.plan = plan or {}
        self.delay = delay
        self.opened = []
        self.closed = 0

    async def open(self, cid):
        self.opened.append(cid)
        what = self.plan.get(cid, 503)
        delay = self.delay
        if isinstance(what, tuple):
            delay, what = what
        await asyncio.sleep(delay)

        async def close():
            self.closed += 1

        if isinstance(what, int):
            return Opened(what, None, close)

        async def chunks():
            for c in what:
                yield c

        return Opened(200, chunks(), close)


@pytest.fixture(autouse=True)
def no_dns(monkeypatch):
    """La comprobación de direcciones (net.py) no sale a resolver nombres en las pruebas."""

    async def resolve(host):
        return []

    monkeypatch.setattr("acetuner.net.resolve", resolve)


@pytest.fixture
def m3u_file(tmp_path):
    p = tmp_path / "lista.m3u"
    p.write_text(M3U, encoding="utf-8")
    return p


@pytest.fixture
def config_file(tmp_path, m3u_file):
    p = tmp_path / "config.toml"
    p.write_text(
        f'[sources.lists]\nprueba = "{m3u_file.as_posix()}"\n[remux]\nmode = "none"\n'
        "[tune]\ntimeout = 3\nstall_close = 2\n",
        encoding="utf-8",
    )
    return p


@pytest.fixture(scope="session")
def sample_ts(tmp_path_factory):
    """Dos segundos de MPEG-TS de prueba (H.264 + AAC), si hay ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("sin ffmpeg")
    out = Path(tmp_path_factory.mktemp("ts")) / "muestra.ts"
    subprocess.run(
        [ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
         "-f", "lavfi", "-i", "sine=frequency=440", "-t", "2", "-c:v", "libx264", "-g", "25",
         "-c:a", "aac", "-f", "mpegts", str(out)],
        check=True,
    )  # fmt: skip
    return out.read_bytes()

"""El contrato con un motor: abrir un content id y recibir 200 + bytes, o un código de error."""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass


@dataclass
class Opened:
    status: int  # 200 si da vídeo; 503 canal muerto; 502/otros, error del motor
    chunks: AsyncIterator[bytes] | None
    close: Callable[[], Awaitable[None]]


class Engine:
    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def open(self, cid: str) -> Opened:
        """Espera hasta que el motor responde: con aceclient, el 200 llega con el primer vídeo."""
        raise NotImplementedError

    async def wait_ready(self, within: float) -> bool:
        """True cuando el motor ya acepta peticiones (o, pasados `within` s, False)."""
        return True

    def catalog_changed(self, items: list[tuple[str, str]]) -> None:
        """(nombre, content id) de todas las variantes del catálogo, por si el motor las quiere vigilar."""

    async def live(self) -> set[str] | None:
        """Content ids vivos ahora según el motor (de entre los del catálogo); None si no lo sabe."""
        return None

    async def upload(self) -> dict[str, int] | None:
        """KB/s que se suben ahora a otros peers, por content id abierto; None si no lo sabe."""
        return None

    def status(self) -> dict:
        return {}

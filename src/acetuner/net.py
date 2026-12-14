"""Direcciones a las que AceTuner no llama por cuenta de otro (SSRF).

Una lista de terceros, la guía que anuncia o una dirección puesta desde la interfaz podrían apuntar a esta
misma máquina (loopback: el motor en 127.0.0.1:6878, el control de gluetun…) o al rango de enlace local
(169.254.0.0/16 y fe80::/10, donde están los metadatos de las nubes). Eso se rechaza, por nombre, por IP y
en cada redirección. La red local (192.168.x, 10.x…) sí vale: una IPTV de casa es un caso legítimo.

Límites: la comprobación resuelve el nombre justo antes de la petición, pero no fija la IP, así que un DNS
que cambie de respuesta entre las dos consultas (rebinding) la esquiva; y lo que ffmpeg siga por su cuenta
(redirecciones, direcciones dentro de una playlist HLS) no pasa por aquí.
"""

import asyncio
import contextlib
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

RESOLVE_TIMEOUT = 5.0
MAX_REDIRECTS = 10
HINT = "si es a propósito, ponla en config.toml o activa server.allow_loopback"


class Blocked(ValueError):
    """La dirección apunta a esta máquina o a enlace local."""


def enabled(settings) -> bool:
    """False con `[server] allow_loopback = true`: entonces no se comprueba nada."""
    try:
        return not settings["server"]["allow_loopback"]
    except (KeyError, TypeError):
        return True


def local_ip(text: str) -> bool:
    """True si `text` es una IP de loopback, de enlace local o sin especificar (0.0.0.0, ::)."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        try:  # las formas raras que el sistema también entiende: 127.1, 2130706433, 0x7f.0.0.1
            ip = ipaddress.IPv4Address(socket.inet_aton(text))
        except (OSError, ValueError):
            return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def local_host(host: str) -> bool:
    """Lo que se sabe sin resolver nada: `localhost`, `algo.localhost` o una IP local escrita tal cual."""
    return host == "localhost" or host.endswith(".localhost") or local_ip(host)


def is_local(url: str) -> bool:
    return local_host(host_of(url))


async def resolve(host: str) -> list[str]:
    """Las IP de `host`; [] si no resuelve (la petición fallará por sí sola)."""
    try:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM), RESOLVE_TIMEOUT
        )
    except (OSError, TimeoutError, UnicodeError):
        return []
    return [str(i[4][0]) for i in infos]


async def check(url: str, cache: dict | None = None):
    """Lanza Blocked si `url` apunta a esta máquina o a enlace local, tal cual o al resolver su nombre.
    `cache` (nombre -> veredicto) ahorra consultas cuando se comprueban muchas direcciones seguidas."""
    host = host_of(url)
    bad = cache.get(host) if cache is not None else None
    if bad is None:
        bad = local_host(host)
        if not bad and host and not _is_ip(host):
            bad = any(local_ip(ip) for ip in await resolve(host))
        if cache is not None:
            cache[host] = bad
    if bad:
        raise Blocked(f"{host or url[:60]!r} apunta a esta máquina o a enlace local; {HINT}")


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


@contextlib.asynccontextmanager
async def stream(client: httpx.AsyncClient, url: str, *, guard: bool = True, cache: dict | None = None, **kw):
    """Un GET en streaming que sigue redirecciones. Con `guard`, cada salto pasa antes por `check`."""
    if not guard:
        async with client.stream("GET", url, follow_redirects=True, **kw) as r:
            yield r
        return
    request = client.build_request("GET", url, **kw)
    for _ in range(MAX_REDIRECTS + 1):
        await check(str(request.url), cache)
        r = await client.send(request, stream=True, follow_redirects=False)
        if r.next_request is None:
            break
        request = r.next_request
        await r.aclose()
    else:
        raise httpx.TooManyRedirects("demasiadas redirecciones", request=request)
    try:
        yield r
    finally:
        await r.aclose()

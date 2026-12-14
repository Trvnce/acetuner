import asyncio

import httpx

from acetuner.settings import Settings
from acetuner.vpn import VpnProbe, parse_trace

TRACE = "fl=12\nh=www.cloudflare.com\nip=203.0.113.9\ncolo=MAD\nwarp=on\ngateway=off\n"


def probe_with(handler):
    p = VpnProbe(Settings(None))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await p.check(client)

    asyncio.run(go())
    return p.view()


def test_parse_trace():
    assert parse_trace(TRACE)["warp"] == "on"


def test_warp_on_off_and_down():
    v = probe_with(lambda r: httpx.Response(200, text=TRACE))
    assert (v["state"], v["colo"], v["error"]) == ("on", "MAD", None)
    assert "ip" not in v  # la IP de salida no se enseña
    assert probe_with(lambda r: httpx.Response(200, text="colo=MAD\nwarp=off\n"))["state"] == "off"

    def fail(r):
        raise httpx.ConnectError("sin salida")

    v = probe_with(fail)
    assert (v["state"], v["error"], v["colo"]) == ("down", "ConnectError", None)

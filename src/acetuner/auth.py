"""Modo edición de la interfaz: sin contraseña configurada, cualquiera de la LAN puede cambiar cosas
(como en F4); con ella, mirar sigue abierto y cambiar pide entrar.

La sesión es una cookie firmada sin estado (`caduca.nonce.firma`), con una clave que sale de un secreto
de /data y de la propia contraseña: sobrevive a reinicios y cambiar la contraseña cierra todas.
Sin HTTPS la contraseña viaja en claro por la LAN: para abrirlo a internet hace falta un proxy con TLS.
"""

import asyncio
import hashlib
import hmac
import secrets
import time
from pathlib import Path

from fastapi import HTTPException, Request

COOKIE = "acetuner_session"
MAX_AGE = 30 * 24 * 3600
FREE_TRIES = 5
LOCK_BASE, LOCK_MAX = 30.0, 900.0
FAIL_DELAY = 0.5


class Auth:
    def __init__(self, settings, data_dir: Path):
        self.settings = settings
        self.secret_path = Path(data_dir) / "session.key"
        self._secret: bytes | None = None
        self.fails = 0
        self.locked_until = 0.0

    @property
    def required(self) -> bool:
        return bool(self.settings.password())

    def secret(self) -> bytes:
        if self._secret is None:
            p = self.secret_path
            if not p.exists():
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(secrets.token_bytes(32))
            self._secret = p.read_bytes()
        return self._secret

    def _key(self) -> bytes:
        return hmac.new(self.secret(), self.settings.password().encode(), hashlib.sha256).digest()

    def make_token(self, now: float | None = None) -> str:
        exp = int((now or time.time()) + MAX_AGE)
        msg = f"{exp}.{secrets.token_hex(8)}"
        return f"{msg}.{hmac.new(self._key(), msg.encode(), hashlib.sha256).hexdigest()}"

    def valid(self, token: str | None) -> bool:
        if not token or token.count(".") != 2:
            return False
        exp, nonce, sig = token.split(".")
        good = hmac.new(self._key(), f"{exp}.{nonce}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and exp.isdigit() and int(exp) > time.time()

    def can_edit(self, request: Request) -> bool:
        return not self.required or self.valid(request.cookies.get(COOKIE))

    def password_ok(self, given: str) -> bool:
        want = hashlib.sha256(self.settings.password().encode()).digest()
        return hmac.compare_digest(hashlib.sha256(given.encode()).digest(), want)

    async def login(self, given: str) -> bool:
        """Límite global (tras Docker las IP no sirven): 5 fallos y se bloquea 30 s, doblando hasta 15 min."""
        now = time.monotonic()
        if now < self.locked_until:
            raise HTTPException(
                429,
                "demasiados intentos; prueba más tarde",
                headers={"Retry-After": str(int(self.locked_until - now) + 1)},
            )
        if self.password_ok(given):
            self.fails = 0
            return True
        self.fails += 1
        await asyncio.sleep(FAIL_DELAY)
        if self.fails >= FREE_TRIES:
            wait = min(LOCK_BASE * 2 ** (self.fails - FREE_TRIES), LOCK_MAX)
            self.locked_until = time.monotonic() + wait
        return False


def require_edit(request: Request):
    if not request.app.state.auth.can_edit(request):
        raise HTTPException(401, "hace falta entrar con la contraseña para cambiar esto")

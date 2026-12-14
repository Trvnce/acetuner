"""Ficheros JSON de /data, con escritura atómica, y el DeviceID del sintonizador."""

import json
import os
import secrets
import tempfile
from pathlib import Path

HDHR_LOOKUP = [0xA, 0x5, 0xF, 0x6, 0x7, 0xC, 0x1, 0xB, 0x9, 0x2, 0x8, 0xD, 0x4, 0x3, 0xE, 0x0]


def write_atomic(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path: Path, data):
    write_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def hdhr_checksum_ok(device_id: int) -> bool:
    c = 0
    for shift in range(28, -1, -4):
        nibble = (device_id >> shift) & 0xF
        c ^= HDHR_LOOKUP[nibble] if (shift // 4) % 2 else nibble
    return c == 0


def new_device_id() -> str:
    """Un DeviceID de 8 cifras hex con el dígito de control que usan los HDHomeRun reales."""
    base = secrets.randbits(28) << 4
    c = 0
    for shift in range(28, 3, -4):
        nibble = (base >> shift) & 0xF
        c ^= HDHR_LOOKUP[nibble] if (shift // 4) % 2 else nibble
    device_id = base | c  # el último nibble entra sin tabla: igualarlo anula el XOR
    assert hdhr_checksum_ok(device_id)
    return f"{device_id:08X}"


class State:
    """/data/state.json: DeviceID (y, desde F2, el historial por content id)."""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "state.json"
        self.data = read_json(self.path, {})
        if not self.data.get("device_id"):
            self.data["device_id"] = new_device_id()
            self.save()

    @property
    def device_id(self) -> str:
        return self.data["device_id"]

    def save(self):
        write_json(self.path, self.data)

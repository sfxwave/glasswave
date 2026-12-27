"""Where things live. Everything is private to the current user (screenshots show a real phone)."""
from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

API_PORT = int(os.environ.get("GLASSWAVE_PORT", "9330"))
CDP_PORT = int(os.environ.get("GLASSWAVE_CDP_PORT", "9322"))
API = f"http://127.0.0.1:{API_PORT}"
TOKEN_HEADER = "X-Glasswave-Token"


def home() -> Path:
    if env := os.environ.get("GLASSWAVE_HOME"):
        base = Path(env)
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support/glasswave"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "glasswave"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "glasswave"
    base.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        base.chmod(0o700)
    return base


def sub(name: str) -> Path:
    p = home() / name
    p.mkdir(exist_ok=True)
    return p


def token() -> str:
    """The secret shared by the daemon and its clients, so other users and web pages cannot drive the phone."""
    p = home() / "token"
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return p.read_text().strip()
    with os.fdopen(fd, "w") as f:
        value = secrets.token_urlsafe(32)
        f.write(value)
    return value

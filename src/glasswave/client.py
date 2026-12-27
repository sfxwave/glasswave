"""Talk to the daemon, starting it when it is not running."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from .paths import API, TOKEN_HEADER, home, token


class PhoneError(RuntimeError):
    """An expected failure, with a message that says what to do."""


def _request(method: str, path: str, payload: Any, timeout: float) -> Any:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(API + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", TOKEN_HEADER: token()})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error")
        except Exception:
            msg = None
        raise PhoneError(msg or str(e)) from None


def running() -> bool:
    try:
        return _request("GET", "/health", None, 2).get("app") == "glasswave"
    except (OSError, ValueError, AttributeError, PhoneError):
        return False


def start() -> None:
    if running():
        return
    log = home() / "daemon.log"
    kw: dict[str, Any] = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
                          if os.name == "nt" else {"start_new_session": True})
    with open(log, "ab") as f:
        subprocess.Popen([sys.executable, "-m", "glasswave.daemon"], stdin=subprocess.DEVNULL, stdout=f, stderr=f, **kw)
    end = time.monotonic() + 30
    while time.monotonic() < end:
        if running():
            return
        time.sleep(0.25)
    raise PhoneError(f"the glasswave daemon did not start on {API}; see {log}")


def call(method: str, path: str, payload: Any = None, timeout: float = 180) -> Any:
    try:
        return _request(method, path, payload, timeout)
    except TimeoutError:
        raise PhoneError("the phone took too long to answer; is it unlocked?") from None
    except urllib.error.URLError as e:
        if not isinstance(e.reason, ConnectionRefusedError):
            raise PhoneError(f"cannot reach the daemon at {API}: {e.reason}") from None
    start()
    return _request(method, path, payload, timeout)

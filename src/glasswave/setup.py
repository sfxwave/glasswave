"""Guided setup: check each requirement in order and say what to do about the first one that fails, and who does it."""
from __future__ import annotations

import asyncio
import contextlib
import shutil
import sys
from pathlib import Path
from typing import Any

from . import client, screen

MIN_IOS = 27


class Stop(Exception):
    def __init__(self, step: str, who: str, do: str, detail: str = "") -> None:
        self.step, self.who, self.do, self.detail = step, who, do, detail


def _usb_help() -> str:
    if sys.platform.startswith("linux"):
        if shutil.which("usbmuxd") or Path("/usr/sbin/usbmuxd").exists():
            return "Plug the iPhone in with a data cable (usbmuxd starts by itself). Still nothing? Run: sudo systemctl start usbmuxd"
        return ("Install usbmuxd (Arch: sudo pacman -S usbmuxd, Debian/Ubuntu: sudo apt install usbmuxd, "
                "Fedora: sudo dnf install usbmuxd), then plug the iPhone in")
    if sys.platform == "win32":
        return "Install 'Apple Devices' from the Microsoft Store (winget install 9NP83LWLPZ9K), open it once, then plug the iPhone in"
    return "Plug the iPhone in with a data cable"


async def _phone(steps: list[dict]) -> None:
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.amfi import AmfiService
    from pymobiledevice3.usbmux import list_devices

    def ok(name: str, detail: str = "") -> None:
        steps.append({"step": name, "ok": True, "detail": detail})

    try:
        devices = await asyncio.wait_for(list_devices(), 10)
    except Exception as e:
        raise Stop("cable", "human", _usb_help(), f"{type(e).__name__}: {e}")
    if not devices:
        raise Stop("cable", "human", _usb_help() + ". Unlock it.")
    ok("cable")

    try:
        ld = await create_using_usbmux(serial=devices[0].serial, autopair=True, pair_timeout=60)
    except Exception as e:
        raise Stop("trust", "human", "Unlock the iPhone, tap Trust on 'Trust This Computer?' and enter the passcode, then run setup again",
                   f"{type(e).__name__}: {e}")
    try:
        if not ld.paired:
            raise Stop("trust", "human", "Unlock the iPhone, tap Trust and enter the passcode, then run setup again")
        ok("trust")

        version = str(ld.product_version)
        if int(version.split(".")[0]) < MIN_IOS:
            raise Stop("ios version", "human", f"Update the iPhone to iOS {MIN_IOS} or later: Apple's touch service is not in iOS {version}",
                       f"iOS {version}")
        ok("ios version", version)

        if not await ld.get_developer_mode_status():
            with contextlib.suppress(Exception):
                await AmfiService(ld).reveal_developer_mode_option_in_ui()
            raise Stop("developer mode", "human", "On the iPhone: Settings > Privacy & Security > Developer Mode (at the bottom), turn it on, "
                       "let it restart, unlock it, and tap Turn On. If it is not in the list, close Settings and open it again")
        ok("developer mode")
    finally:
        await ld.close()


def run() -> dict[str, Any]:
    """Safe to repeat. Stops at the first thing that is missing."""
    steps: list[dict] = []
    try:
        wireless = False
        if client.running():
            wireless = client.call("GET", "/status")["wifi_control"]["on"]
        if not wireless:
            asyncio.run(_phone(steps))
        try:
            ddi = client.call("POST", "/doctor")["ddi"] if not wireless else "skipped over Wi-Fi"
        except client.PhoneError as e:
            ddi = str(e)
        if ddi not in ("mounted", "skipped over Wi-Fi"):
            raise Stop("developer services", "agent", "Check this computer is online (Apple signs the image for each phone) and the iPhone "
                       "is unlocked, then run setup again", ddi)
        steps.append({"step": "developer services", "ok": True, "detail": ddi})
        try:
            client.call("POST", "/check")
        except client.PhoneError as e:
            raise Stop("screen and touch", "human", "Unlock the iPhone and keep it unlocked, then run setup again", str(e))
        steps.append({"step": "screen and touch", "ok": True, "detail": ""})
    except Stop as s:
        steps.append({"step": s.step, "ok": False, "detail": s.detail})
        return {"ready": False, "steps": steps, "next": {"who": s.who, "do": s.do}}

    optional = []
    if not screen.available():
        optional.append({"for": "finding and tapping words on screen (faster and cheaper than screenshots)",
                         "who": "agent, or human if it needs a password", "do": screen.INSTALL})
    if not client.call("GET", "/status")["bridge"]["alive"]:
        optional.append({"for": "the safari_* tools", "who": "human",
                         "do": "On the iPhone: Settings > Apps > Safari > Advanced > Web Inspector, on"})
    return {"ready": True, "steps": steps, "optional": optional}

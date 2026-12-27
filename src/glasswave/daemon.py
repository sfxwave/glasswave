"""The glasswave daemon: the single owner of the iPhone connection.

  * the CoreDevice tunnel: real touch, keyboard and buttons, app launch, device screenshots,
  * reading the words on screen (screen.py) and tapping them, in any app,
  * a CDP bridge and a dedicated Safari "lab tab" (never the user's own tabs) with console and network buffers,
  * mapping page CSS coordinates to the screen (magenta-marker calibration),
  * page / full / element / device screenshots, image diffs and baselines,
  * an on-demand, phone-only TCP proxy so the iPhone can reach a dev server on this computer.

HTTP JSON API on 127.0.0.1 only, and every request needs the token in the state folder.
"""
from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

import numpy as np
import uvicorn
import websockets
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from PIL import Image, ImageDraw
from pymobiledevice3.lockdown import TcpLockdownClient, create_using_mobdev2, create_using_usbmux
from pymobiledevice3.remote import userspace_tunnel
from pymobiledevice3.remote.core_device.app_service import AppServiceService
from pymobiledevice3.remote.core_device.hid_service import (
    ASCII_TO_HID,
    HID_BUTTON_STATE_DOWN,
    HID_BUTTON_STATE_UP,
    KEY_LEFT_ALT,
    KEY_LEFT_CTRL,
    KEY_LEFT_GUI,
    KEY_LEFT_SHIFT,
    TOUCHSCREEN_STATE_CONTACT,
    TOUCHSCREEN_STATE_RELEASE,
    IndigoHIDService,
    UniversalHIDServiceService,
)
from pymobiledevice3.remote.core_device.pasteboard_service import POLICY_PROMISE_SECONDARY, PasteboardContent, PasteboardService
from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot
from pymobiledevice3.services.power_assertion import PowerAssertionService
from pymobiledevice3.usbmux import list_devices as usbmux_list

from . import __version__, screen
from .motion import QUIET, Motion, touch_and_motion
from .paths import API_PORT, CDP_PORT, TOKEN_HEADER, home, sub, token

STATE = home()
SHOTS = sub("shots")
BASELINES = sub("baselines")
CONFIG_PATH = STATE / "config.json"
PMD3 = [sys.executable, "-m", "pymobiledevice3"]
CDP_HTTP = f"http://127.0.0.1:{CDP_PORT}"
IDLE_EXIT_SECONDS = float(os.environ.get("GLASSWAVE_IDLE_MINUTES", "60")) * 60
KEEP_SHOTS_DAYS = 7
HID_IDLE_SECONDS = 120
SAFARI = "com.apple.mobilesafari"

log = logging.getLogger("glasswave")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for noisy in ("pymobiledevice3", "websockets", "uvicorn.access", "urllib3"):
    logging.getLogger(noisy).setLevel(logging.WARNING)


class PhoneFault(Exception):
    """An expected failure with an actionable message (returned to clients as HTTP 409)."""


def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))


def lan_ip() -> str:
    """This computer's address on the local network; raises OSError when there is none."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))  # no packet is sent; picks the outbound interface address
        return s.getsockname()[0]
    finally:
        s.close()


async def http_json(url: str, timeout: float = 3.0) -> Any:
    """Tiny GET-JSON helper (the bridge's /json endpoints) without extra deps."""
    def _get():
        import urllib.request
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read())
    return await asyncio.to_thread(_get)


def stamp_path(prefix: str, ext: str = "png") -> Path:
    return SHOTS / f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}-{prefix}.{ext}"


# --------------------------------------------------------------------------------------------
# Wi-Fi: used only when no iPhone is on USB, and only until the time in state/wifi.json
# --------------------------------------------------------------------------------------------
WIFI_PATH = STATE / "wifi.json"


def wifi_cfg() -> dict:
    try:
        return json.loads(WIFI_PATH.read_text())
    except Exception:
        return {}


def wifi_left() -> int:
    """Seconds of Wi-Fi control left; 0 when it is off."""
    c = wifi_cfg()
    return max(0, int(c.get("until", 0) - time.time())) if c.get("udid") else 0


async def usb_devices() -> list:
    try:
        return await asyncio.wait_for(usbmux_list(), 5)
    except Exception:
        return []


async def find_on_wifi(udid: Optional[str], patience: float = 20) -> TcpLockdownClient:
    """The paired iPhone on this network. Its last address first: that is quicker, and the phone stops announcing itself for some
    seconds after a computer disconnects."""
    end = time.monotonic() + patience
    while True:
        last = wifi_cfg().get("host") if udid and udid == wifi_cfg().get("udid") else None
        if last:
            with contextlib.suppress(Exception):
                return await asyncio.wait_for(create_using_mobdev2(hostname=last, udid=udid), 4)
        try:
            ld = await asyncio.wait_for(create_using_mobdev2(udid=udid), 12)
        except Exception:
            if time.monotonic() > end:
                raise
            await asyncio.sleep(1)
            continue
        if last:
            WIFI_PATH.write_text(json.dumps({**wifi_cfg(), "host": ld.hostname}))
        return ld


class WifiAnchor:
    """Holds the one heartbeat the iPhone needs from this host over Wi-Fi.

    The phone drops every service of a host when any of that host's heartbeat connections closes, so the tunnel and the
    CDP bridge (wifi_bridge.py) open none and rely on this one."""

    def __init__(self) -> None:
        self.ld = None
        self._lock = asyncio.Lock()

    def alive(self) -> bool:
        hb = getattr(self.ld, "_heartbeat", None)
        return hb is not None and not hb.done()

    async def host(self) -> str:
        """The phone's address, with the heartbeat running."""
        async with self._lock:
            if not self.alive():
                await self._close()
                ld = await find_on_wifi(wifi_cfg()["udid"])
                ld.hands_anchor = True
                self.ld = ld
                await ld._ensure_heartbeat()
                if not self.alive():
                    await self._close()
                    raise PhoneFault("the iPhone did not accept a Wi-Fi session (unlock it and try again)")
            return self.ld.hostname

    async def _close(self) -> None:
        ld, self.ld = self.ld, None
        if ld is not None:
            with contextlib.suppress(Exception):
                await ld.close()

    async def close(self) -> None:
        async with self._lock:
            await self._close()


ANCHOR = WifiAnchor()
_own_heartbeat = TcpLockdownClient._ensure_heartbeat


async def _only_the_anchor(self) -> None:
    if getattr(self, "hands_anchor", False):
        await _own_heartbeat(self)


TcpLockdownClient._ensure_heartbeat = _only_the_anchor
_usb_lockdown = userspace_tunnel.create_using_usbmux


async def _usb_or_wifi_lockdown(serial=None, autopair=True, **kw):
    if await usb_devices() or not wifi_left():
        return await _usb_lockdown(serial=serial, autopair=autopair, **kw)
    return await create_using_mobdev2(hostname=await ANCHOR.host(), udid=wifi_cfg()["udid"])


userspace_tunnel.create_using_usbmux = _usb_or_wifi_lockdown


# --------------------------------------------------------------------------------------------
# CDP bridge supervisor
# --------------------------------------------------------------------------------------------
class Bridge:
    def __init__(self) -> None:
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.restarts = 0
        self.last_error = ""
        self._task: Optional[asyncio.Task] = None
        self.over_wifi = False

    def start(self) -> None:
        self._task = asyncio.create_task(self._supervise())

    async def _supervise(self) -> None:
        backoff = 2
        while True:
            usb = bool(await usb_devices())
            if not usb and not wifi_left():
                self.last_error = "no iPhone on USB, and Wi-Fi control is off"
                await asyncio.sleep(3)
                continue
            self.over_wifi = not usb
            cmd, extra = [*PMD3], []
            if not usb:
                try:
                    extra = ["--mobdev2-host", await ANCHOR.host(), "--udid", wifi_cfg()["udid"]]
                except Exception as e:
                    self.last_error = f"iPhone not reachable over Wi-Fi: {e or type(e).__name__}"
                    await asyncio.sleep(5)
                    continue
                cmd = [sys.executable, "-m", "glasswave.wifi_bridge"]
            logf = open(STATE / "cdp-bridge.log", "ab")
            self.proc = await asyncio.create_subprocess_exec(
                *cmd, "webinspector", "cdp", "--host", "127.0.0.1", "--port", str(CDP_PORT), *extra,
                stdout=logf, stderr=subprocess.STDOUT)
            self.last_error = ""
            started = time.monotonic()
            rc = await self.proc.wait()
            logf.close()
            self.last_error = f"bridge exited rc={rc}"
            self.restarts += 1
            backoff = 2 if time.monotonic() - started > 60 else min(backoff * 2, 30)
            log.warning("CDP bridge exited (rc=%s); restarting in %ss", rc, backoff)
            await asyncio.sleep(backoff)

    async def alive(self) -> bool:
        try:
            await http_json(f"{CDP_HTTP}/json/version", 2)
            return True
        except Exception:
            return False

    async def targets(self) -> list[dict]:
        return await http_json(f"{CDP_HTTP}/json", 4)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.proc.wait(), 5)


# --------------------------------------------------------------------------------------------
# Device: tunnel, HID, DVT screenshots
# --------------------------------------------------------------------------------------------
NAMED_KEYS = {"enter": 0x28, "return": 0x28, "escape": 0x29, "esc": 0x29, "backspace": 0x2A, "tab": 0x2B,
              "space": 0x2C, "right": 0x4F, "left": 0x50, "down": 0x51, "up": 0x52, "pageup": 0x4B,
              "pagedown": 0x4E, "home": 0x4A, "end": 0x4D}
MODS = {"cmd": KEY_LEFT_GUI, "shift": KEY_LEFT_SHIFT, "alt": KEY_LEFT_ALT, "option": KEY_LEFT_ALT, "ctrl": KEY_LEFT_CTRL}
SAFE_BUTTONS = {"home", "volume-up", "volume-down", "mute"}


class Device:
    def __init__(self) -> None:
        self._tunnel: Optional[PreferredRsdTunnel] = None
        self._rsd = None
        self._rsd_lock = asyncio.Lock()
        self.hid_lock = asyncio.Lock()
        self._hid_stack: Optional[contextlib.AsyncExitStack] = None
        self._hid = None
        self._kb: Optional[int] = None
        self._hid_used = 0.0
        self._idle_task: Optional[asyncio.Task] = None
        self.ddi_checked = False
        self.motion = Motion()
        self._kb_link: Optional[UniversalHIDServiceService] = None
        self._eye_lock = asyncio.Lock()
        self._eye_stack: Optional[contextlib.AsyncExitStack] = None
        self._eye: Optional[Screenshot] = None
        self._awake_until = 0.0

    async def rsd(self):
        async with self._rsd_lock:
            if self._rsd is None:
                self._tunnel = PreferredRsdTunnel()
                try:
                    self._rsd = await asyncio.wait_for(self._tunnel.aopen(), 30)
                except Exception as e:
                    with contextlib.suppress(Exception):
                        await self._tunnel.aclose()
                    self._tunnel = None
                    raise PhoneFault(f"cannot open CoreDevice tunnel (is the iPhone unlocked, and on USB or with `glasswave wifi on`?): {e}")
            return self._rsd

    async def eye_close(self) -> None:
        async with self._eye_lock:
            stack, self._eye_stack, self._eye = self._eye_stack, None, None
            if stack:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(stack.aclose(), 5)

    async def keep_awake(self) -> None:
        """Ask iOS not to lock by itself while it is being used from here. It lapses a few minutes after the last command."""
        if time.monotonic() < self._awake_until:
            return
        self._awake_until = time.monotonic() + 120
        with contextlib.suppress(Exception):
            async with PowerAssertionService(await self.rsd()).create_power_assertion("PreventUserIdleSystemSleep", "glasswave", 300, "in use"):
                pass

    async def paste(self, text: str, only_if_restorable: bool) -> bool:
        """Put text in with the clipboard, then give the user's own copied text back. False = nothing was done."""
        rsd = await self.rsd()
        async with PasteboardService(rsd) as board:
            snap = await asyncio.wait_for(board.get(data_policy=POLICY_PROMISE_SECONDARY), 4)  # the main form only: some apps take a minute for the rest
            old = PasteboardContent.from_snapshot(snap)
            has_items = bool((snap.get("pasteboard") or snap).get("items"))
            if only_if_restorable and has_items and (old.image or old.text is None):
                return False  # a picture or something else that could not be put back
            await asyncio.wait_for(board.set_text(text), 4)
            try:
                await self.keys([ASCII_TO_HID["v"][0]], [KEY_LEFT_GUI])
                await asyncio.sleep(0.5)  # the app reads the clipboard when it handles the key
            finally:
                if old.text is not None and not old.image:
                    await asyncio.wait_for(board.set_text(old.text), 4)
        return True

    async def reset(self) -> None:
        await self.eye_close()
        await self.hid_close()
        async with self._rsd_lock:
            if self._tunnel:
                with contextlib.suppress(Exception):
                    await self._tunnel.aclose()
            self._tunnel, self._rsd = None, None

    async def _retry(self, fn, *a):
        try:
            return await fn(*a)
        except PhoneFault:
            raise
        except Exception as e:
            log.warning("device op failed (%s); resetting tunnel and retrying once", e)
            await self.reset()
            return await fn(*a)

    # ---- DDI ---------------------------------------------------------------------------
    async def ensure_ddi(self) -> str:
        p = await asyncio.create_subprocess_exec(*PMD3, "mounter", "auto-mount", stdout=subprocess.PIPE,
                                                 stderr=subprocess.STDOUT)
        out = (await asyncio.wait_for(p.communicate(), 120))[0].decode(errors="replace")
        self.ddi_checked = True
        return "mounted" if ("mounted successfully" in out or "already mounted" in out.lower()) else out.strip()[-300:]

    # ---- screenshots -------------------------------------------------------------------
    async def screenshot(self) -> bytes:
        async def _shot():
            async with self._eye_lock:
                if self._eye is None:  # kept open: opening it takes longer than the screenshot
                    rsd = await self.rsd()
                    stack = contextlib.AsyncExitStack()
                    try:
                        dvt = await stack.enter_async_context(DvtProvider(rsd))
                        self._eye = await stack.enter_async_context(Screenshot(dvt))
                    except BaseException:
                        await stack.aclose()
                        raise
                    self._eye_stack = stack
                return await asyncio.wait_for(self._eye.get_screenshot(), 15)
        try:
            return await self._retry(_shot)
        except Exception as e:
            if not self.ddi_checked:
                log.info("screenshot failed (%s); trying DDI auto-mount", e)
                await self.ensure_ddi()
                return await self._retry(_shot)
            raise

    # ---- HID ---------------------------------------------------------------------------
    async def _hid_open(self):
        if self._hid is None:
            rsd = await self.rsd()
            stack = contextlib.AsyncExitStack()
            try:
                self._hid = await stack.enter_async_context(touch_and_motion(rsd, self.motion))
            except Exception:
                await stack.aclose()
                raise
            self._hid_stack, self._kb = stack, None
            if not self._idle_task or self._idle_task.done():
                self._idle_task = asyncio.create_task(self._idle_closer())
        self._hid_used = time.monotonic()
        return self._hid

    async def _idle_closer(self) -> None:
        while self._hid is not None:
            await asyncio.sleep(5)
            if time.monotonic() - self._hid_used > HID_IDLE_SECONDS and not self.hid_lock.locked():
                async with self.hid_lock:
                    await self.hid_close()

    async def detach_keyboard(self) -> None:
        """iOS treats our virtual HID keyboard as a hardware keyboard and hides the on-screen keyboard while it
        exists. It has a connection of its own, closed after typing, so that later taps on fields show the real software
        keyboard again (714 -> 384 CSS px high on an iPhone 17 Pro) and touch stays ready."""
        link, self._kb_link, self._kb = self._kb_link, None, None
        if link is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(link.__aexit__(None, None, None), 5)

    async def hid_close(self) -> None:
        await self.detach_keyboard()
        if self._hid_stack:
            with contextlib.suppress(BaseException):
                await self._hid_stack.aclose()
        self._hid_stack, self._hid, self._kb = None, None, None

    async def _with_hid(self, fn):
        async with self.hid_lock:
            for attempt in (1, 2):
                try:
                    svc = await self._hid_open()
                    r = await fn(svc)
                    self._hid_used = time.monotonic()
                    return r
                except PhoneFault:
                    raise
                except Exception as e:
                    log.warning("HID op failed (attempt %s): %s", attempt, e)
                    await self.hid_close()
                    if attempt == 2:
                        await self.reset()
                        raise PhoneFault(f"HID input failed twice: {e}")

    async def tap(self, nx: int, ny: int, hold: float = 0.06) -> None:
        async def f(svc):
            await svc.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, nx, ny)
            await asyncio.sleep(hold)
            await svc.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, nx, ny)
        await self._with_hid(f)

    async def drag(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.4, steps: int = 24,
                   hold_end: float = 0.0) -> None:
        async def f(svc):
            await svc.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, x1, y1)
            for i in range(1, steps + 1):
                t = i / steps
                await asyncio.sleep(duration / steps)
                await svc.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, round(x1 + (x2 - x1) * t), round(y1 + (y2 - y1) * t))
            if hold_end:
                await asyncio.sleep(hold_end)
            await svc.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, x2, y2)
        await self._with_hid(f)

    async def _keyboard(self) -> tuple[UniversalHIDServiceService, int]:
        if self._kb is None or self._kb_link is None:
            link = UniversalHIDServiceService(await self.rsd())
            await link.__aenter__()
            self._kb_link = link
            self._kb = await link.create_keyboard_service()
        return self._kb_link, self._kb

    def warm_up(self) -> None:
        """Get touch and the motion signal ready in the background, so that the first tap does not wait for them."""
        async def nothing(_svc) -> None:
            return None
        if self._hid is None and not self.hid_lock.locked():
            self._warm = asyncio.create_task(self._quietly(self._with_hid(nothing)))

    @staticmethod
    async def _quietly(job) -> None:
        with contextlib.suppress(Exception):
            await job

    async def keys(self, usages: list[int], mods: list[int], count: int = 1) -> None:
        async def f(svc):
            svc, kb = await self._keyboard()
            for _ in range(count):
                if mods:  # establish modifiers first; iOS can drop a modifier arriving with the key
                    await svc.send_keyboard(kb, tuple(mods))
                    await asyncio.sleep(0.05)
                await svc.send_keyboard(kb, tuple(mods) + tuple(usages))
                await asyncio.sleep(0.05)
                await svc.send_keyboard(kb, ())
                await asyncio.sleep(0.04)
        await self._with_hid(f)

    async def type_text(self, text: str) -> None:
        bad = [c for c in text if c not in ASCII_TO_HID]
        if bad:
            raise PhoneFault(f"HID typing supports printable ASCII only; unsupported: {sorted(set(bad))!r}")

        async def f(svc):
            svc, kb = await self._keyboard()
            for ch in text:
                usage, shift = ASCII_TO_HID[ch]
                if shift:
                    await svc.send_keyboard(kb, (KEY_LEFT_SHIFT,))
                    await asyncio.sleep(0.03)
                await svc.send_keyboard(kb, (KEY_LEFT_SHIFT, usage) if shift else (usage,))
                # iOS drops a space released too quickly after the previous key; hold it longer
                await asyncio.sleep(0.08 if ch == " " else 0.045)
                await svc.send_keyboard(kb, ())
                await asyncio.sleep(0.05 if ch == " " else 0.03)
        await self._with_hid(f)

    async def button(self, name: str) -> None:
        # Reuse the CLI's named-button table so names stay in sync with pymobiledevice3.
        from pymobiledevice3.cli.developer import core_device as cd
        table = getattr(cd, "_NAMED_BUTTONS", None) or getattr(cd, "NAMED_BUTTONS", None)
        if not table:
            raise PhoneFault("this pymobiledevice3 build exposes no named-button table")
        entry = None
        for k, v in table.items():
            if getattr(k, "value", k) == name:
                entry = v
        if entry is None:
            raise PhoneFault(f"unknown button {name!r}")
        page, code, hold = entry

        async def _press():
            rsd = await self.rsd()
            async with IndigoHIDService(rsd) as svc:
                await svc.send_button(page, code, HID_BUTTON_STATE_DOWN)
                await asyncio.sleep(max(0.05, hold))
                await svc.send_button(page, code, HID_BUTTON_STATE_UP)
        await self._retry(_press)

    async def launch(self, bundle_id: str) -> None:
        async def _launch():
            rsd = await self.rsd()
            async with AppServiceService(rsd) as apps:
                await apps.launch_application(bundle_id, kill_existing=False)
        await self._retry(_launch)

    async def launch_safari(self) -> None:
        await self.launch(SAFARI)

    async def list_apps(self) -> list[dict]:
        async def _list():
            rsd = await self.rsd()
            async with AppServiceService(rsd) as apps:
                return await apps.list_apps(include_app_clips=False, include_hidden_apps=False, include_internal_apps=False)
        return await self._retry(_list)


# --------------------------------------------------------------------------------------------
# Lab tab: raw CDP on one page websocket
# --------------------------------------------------------------------------------------------
# Both markers sit on the TOP edge: the bottom of the layout viewport can be hidden by the software
# keyboard or Safari's toolbar, and the screen scale is uniform, so top-left + top-right suffice.
MARK_JS = """(() => { for (const [id, css] of [['__glasswave_m0','left:0;top:0'],['__glasswave_m1','right:0;top:0']]) {
  let d = document.getElementById(id) || document.documentElement.appendChild(Object.assign(document.createElement('div'), {id}));
  d.style.cssText = 'all:initial;position:fixed;width:10px;height:10px;background:#ff00ff;z-index:2147483647;pointer-events:none;' + css; }
  const vv = window.visualViewport; return {iw: innerWidth, ih: innerHeight, scale: vv ? vv.scale : 1,
  orient: (screen.orientation && screen.orientation.type) || String(window.orientation)}; })()"""
UNMARK_JS = "['__glasswave_m0','__glasswave_m1'].forEach(i => document.getElementById(i)?.remove())"
MEASURE_JS = r"""(() => {
  const p = document.createElement('div');
  p.style.cssText = 'all:initial;position:fixed;visibility:hidden;padding:env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left)';
  document.documentElement.appendChild(p); const cs = getComputedStyle(p);
  const safe = {top: cs.paddingTop, right: cs.paddingRight, bottom: cs.paddingBottom, left: cs.paddingLeft}; p.remove();
  const vv = window.visualViewport, de = document.documentElement, meta = document.querySelector('meta[name=viewport]');
  return { url: location.href, title: document.title, readyState: document.readyState,
    inner: [innerWidth, innerHeight], outer: [outerWidth, outerHeight], client: [de.clientWidth, de.clientHeight],
    screen: [screen.width, screen.height], dpr: devicePixelRatio,
    visualViewport: vv && {width: vv.width, height: vv.height, offsetTop: vv.offsetTop, offsetLeft: vv.offsetLeft,
      pageTop: vv.pageTop, scale: vv.scale},
    safeArea: safe, scroll: [scrollX, scrollY], document: [de.scrollWidth, de.scrollHeight],
    orientation: (screen.orientation && screen.orientation.type) || null,
    colorScheme: matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light',
    reducedMotion: matchMedia('(prefers-reduced-motion: reduce)').matches,
    standalone: !!navigator.standalone, viewportMeta: meta && meta.content,
    secureContext: isSecureContext, userAgent: navigator.userAgent,
    activeElement: document.activeElement && (document.activeElement.tagName + (document.activeElement.id ? '#' + document.activeElement.id : '')) };
})()"""


def describe_remote(o: dict) -> str:
    if not isinstance(o, dict):
        return str(o)
    if "value" in o:
        v = o["value"]
        return v if isinstance(v, str) else json.dumps(v)
    return o.get("description") or o.get("unserializableValue") or o.get("type", "")


class LabTab:
    def __init__(self, bridge: Bridge, device: Device) -> None:
        self.bridge, self.device = bridge, device
        cfg = load_config()
        self.page_id: Optional[str] = cfg.get("lab_page_id")
        self.ws = None
        self._reader: Optional[asyncio.Task] = None
        self._id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._waiters: list[tuple[Any, asyncio.Future]] = []
        self.console: collections.deque = collections.deque(maxlen=1000)
        self.network: "collections.OrderedDict[str, dict]" = collections.OrderedDict()
        self.seq = 0
        self.lock = asyncio.Lock()
        self.calibration: dict = {}

    # ---- connection --------------------------------------------------------------------
    async def _connect(self, page_id: str) -> None:
        await self._disconnect()
        self.ws = await websockets.connect(f"ws://127.0.0.1:{CDP_PORT}/devtools/page/{page_id}",
                                           max_size=None, ping_interval=None, open_timeout=10)
        self._reader = asyncio.create_task(self._read())
        self.page_id = page_id
        for dom in ("Runtime", "Page", "Network", "Log", "DOM", "CSS"):
            await self.send(f"{dom}.enable", timeout=8)

    async def _disconnect(self) -> None:
        if self._reader:
            self._reader.cancel()
        if self.ws:
            with contextlib.suppress(Exception):
                await self.ws.close()
        self.ws, self._reader = None, None
        for f in self._pending.values():
            if not f.done():
                f.set_exception(PhoneFault("lab tab connection closed"))
        self._pending.clear()

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                m = json.loads(raw)
                if "id" in m and m["id"] in self._pending:
                    f = self._pending.pop(m["id"])
                    if not f.done():
                        f.set_result(m)
                elif "method" in m:
                    self._on_event(m["method"], m.get("params", {}))
        except (asyncio.CancelledError, websockets.ConnectionClosed):
            pass
        except Exception as e:
            log.warning("lab tab reader stopped: %s", e)
        finally:
            self.ws = None

    async def send(self, method: str, params: Optional[dict] = None, timeout: float = 15) -> dict:
        if self.ws is None:
            raise PhoneFault("lab tab not connected")
        self._id += 1
        i = self._id
        fut = asyncio.get_running_loop().create_future()
        self._pending[i] = fut
        await self.ws.send(json.dumps({"id": i, "method": method, "params": params or {}}))
        try:
            m = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self._pending.pop(i, None)
            raise PhoneFault(f"{method} timed out after {timeout}s (is the lab tab in the foreground and the phone unlocked?)")
        if "error" in m:
            raise PhoneFault(f"{method}: {m['error'].get('message')}")
        return m.get("result", {})

    def _wait_event(self, predicate) -> asyncio.Future:
        fut = asyncio.get_running_loop().create_future()
        self._waiters.append((predicate, fut))
        return fut

    # ---- event buffering ---------------------------------------------------------------
    def _push_console(self, level: str, text: str, **extra) -> None:
        self.seq += 1
        self.console.append({"seq": self.seq, "t": round(time.time(), 3), "level": level, "text": text[:4000], **extra})

    def _on_event(self, method: str, p: dict) -> None:
        for pred, fut in list(self._waiters):
            if not fut.done() and pred(method, p):
                fut.set_result(p)
        self._waiters = [(a, f) for a, f in self._waiters if not f.done()]
        if method == "Runtime.consoleAPICalled":
            st = (p.get("stackTrace") or {}).get("callFrames") or [{}]
            self._push_console(p.get("type", "log"), " ".join(describe_remote(a) for a in p.get("args", [])),
                               source="console", url=st[0].get("url"), line=st[0].get("lineNumber"))
        elif method == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails", {})
            desc = (d.get("exception") or {}).get("description") or d.get("text", "")
            frames = (d.get("stackTrace") or {}).get("callFrames") or []
            self._push_console("exception", desc, source="exception", url=d.get("url"), line=d.get("lineNumber"),
                               stack=[f"{f.get('functionName') or '<anon>'} {f.get('url')}:{f.get('lineNumber')}" for f in frames[:8]])
        elif method == "Log.entryAdded":
            e = p.get("entry", {})
            self._push_console(e.get("level", "info"), e.get("text", ""), source=e.get("source", "log"),
                               url=e.get("url"), line=e.get("lineNumber"))
        elif method == "Page.frameNavigated" and not (p.get("frame") or {}).get("parentId"):
            self._push_console("navigation", (p.get("frame") or {}).get("url", ""), source="page")
        elif method == "Network.requestWillBeSent":
            rid = p.get("requestId")
            self.seq += 1
            self.network[rid] = {"seq": self.seq, "id": rid, "method": p.get("request", {}).get("method"),
                                 "url": p.get("request", {}).get("url"), "type": p.get("type"),
                                 "start": p.get("timestamp"), "status": None}
            while len(self.network) > 600:
                self.network.popitem(last=False)
        elif method == "Network.responseReceived":
            r = self.network.get(p.get("requestId"))
            if r is not None:
                resp = p.get("response", {})
                r.update(status=resp.get("status"), mime=resp.get("mimeType"),
                         fromCache=resp.get("fromDiskCache") or resp.get("fromServiceWorker") or None,
                         remote=resp.get("remoteIPAddress"))
        elif method == "Network.loadingFinished":
            r = self.network.get(p.get("requestId"))
            if r is not None:
                r.update(bytes=p.get("encodedDataLength"),
                         ms=round((p["timestamp"] - r["start"]) * 1000) if p.get("timestamp") and r.get("start") else None)
        elif method == "Network.loadingFailed":
            r = self.network.get(p.get("requestId"))
            if r is not None:
                r.update(failed=p.get("errorText") or "failed", canceled=p.get("canceled"))

    # ---- lab tab lifecycle -------------------------------------------------------------
    async def _alive(self, timeout: float = 1.5) -> bool:
        if self.ws is None:
            return False
        try:
            await self.send("Runtime.evaluate", {"expression": "1", "returnByValue": True}, timeout=timeout)
            return True
        except Exception:
            return False

    async def _try_adopt(self, page_id: str) -> bool:
        try:
            await self._connect(page_id)
        except Exception as e:
            log.info("cannot connect to %s: %s", page_id, e)
            return False
        return await self._alive()

    async def ensure(self, create: bool = True) -> str:
        """Return a responsive lab-tab page id, reconnecting or opening a new tab as needed."""
        async with self.lock:
            if await self._alive():
                return self.page_id
            for _ in range(20):  # the bridge needs a few seconds after (re)start
                if await self.bridge.alive():
                    break
                await asyncio.sleep(1)
            else:
                raise PhoneFault("CDP bridge is not up (Web Inspector off, phone disconnected or locked?) - see `glasswave status`")
            ids = {t["id"] for t in await self.bridge.targets()}
            if self.page_id in ids:
                if self.ws is None and await self._try_adopt(self.page_id):
                    return self.page_id
                # Exists but not responding: probably backgrounded. Bring Safari forward and retry.
                with contextlib.suppress(Exception):
                    await self.device.launch_safari()
                await asyncio.sleep(0.4)
                if await self._alive(1.5) or await self._try_adopt(self.page_id):
                    return self.page_id
            if not create:
                raise PhoneFault("no responsive lab tab")
            return await self._new_tab(ids)

    async def _new_tab(self, before: set) -> str:
        await self._disconnect()
        await self.device.launch_safari()
        await asyncio.sleep(1.2)
        await self.device.keys([ASCII_TO_HID["t"][0]], [KEY_LEFT_GUI])
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            await asyncio.sleep(0.7)
            # Only an about:blank target is ours: a user tab reappearing in the listing must never be adopted.
            new = [t for t in await self.bridge.targets() if t["id"] not in before and t.get("url") in ("about:blank", "")]
            if new:
                pid = new[0]["id"]
                if await self._try_adopt(pid):
                    cfg = load_config()
                    cfg["lab_page_id"] = pid
                    save_config(cfg)
                    self.calibration = {}
                    log.info("opened lab tab %s", pid)
                    # the new-tab start page keeps the address bar focused on iOS; dismiss it
                    with contextlib.suppress(Exception):
                        await self.device.keys([NAMED_KEYS["escape"]], [])
                    await self.device.detach_keyboard()
                    return pid
        raise PhoneFault("Cmd+T did not produce a new Safari tab (is Safari frontmost and the phone unlocked?)")

    # ---- helpers -----------------------------------------------------------------------
    async def evaluate(self, expr: str, await_promise: bool = False, timeout: float = 20) -> Any:
        await self.ensure()
        r = await self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True,
                                                 "awaitPromise": await_promise}, timeout=timeout)
        if r.get("exceptionDetails"):
            d = r["exceptionDetails"]
            raise PhoneFault("JS exception: " + ((d.get("exception") or {}).get("description") or d.get("text", "")))
        res = r.get("result", {})
        return res.get("value", describe_remote(res) if res.get("type") != "undefined" else None)

    async def navigate(self, url: str, wait: bool = True, timeout: float = 30) -> dict:
        await self.ensure()
        seq0 = self.seq
        fut = self._wait_event(lambda m, p: m == "Page.loadEventFired")
        t0 = time.monotonic()
        before = await self.send("Runtime.evaluate", {"expression": "window.__glasswave_old = true, location.href", "returnByValue": True}, timeout=8)
        before_href = (before.get("result") or {}).get("value", "")
        if url.split("#")[0] == before_href.split("#")[0]:
            # Same path (hash change, or dropping the hash): the bridge's Page.navigate stalls ~10 s here;
            # assign location from the page instead (a full load still fires the load event).
            await self.send("Runtime.evaluate", {"expression": f"location.href = {json.dumps(url)}; 1", "returnByValue": True})
        else:
            await self.send("Page.navigate", {"url": url})
        loaded = False
        if wait:
            loaded = await self._wait_loaded(fut, timeout, url if "#" in url + before_href and url.split("#")[0] == before_href.split("#")[0] else "")
        self.calibration = {}
        return {"url": url, "loaded": loaded, "ms": round((time.monotonic() - t0) * 1000), **(await self._load_outcome(seq0) if wait else {})}

    async def _wait_loaded(self, fut: asyncio.Future, timeout: float, same_doc_url: str = "") -> bool:
        """The load event, or a finished page without the mark that was left on the old one: Safari does not always send the event.
        A hash change keeps its document, mark included, so there the address decides."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(fut), 0.4)
                return True
            with contextlib.suppress(Exception):
                r = await self.send("Runtime.evaluate", {"expression": "[location.href, document.readyState, !!window.__glasswave_old]",
                                                         "returnByValue": True}, timeout=4)
                href, state, old = (r.get("result") or {}).get("value", ["", "", True])
                if state == "complete" and href != "about:blank" and (not old or href == same_doc_url):
                    return True
        return False

    async def reload(self, hard: bool = True, wait: bool = True, timeout: float = 30) -> dict:
        await self.ensure()
        seq0 = self.seq
        fut = self._wait_event(lambda m, p: m == "Page.loadEventFired")
        t0 = time.monotonic()
        await self.send("Runtime.evaluate", {"expression": "window.__glasswave_old = true"}, timeout=8)
        await self.send("Page.reload", {"ignoreCache": hard})
        loaded = await self._wait_loaded(fut, timeout) if wait else False
        return {"loaded": loaded, "ms": round((time.monotonic() - t0) * 1000), **(await self._load_outcome(seq0) if wait else {})}

    async def _load_outcome(self, seq0: int) -> dict:
        """Safari replaces a failed load with its own data: error page (which still fires load)."""
        try:
            href, title = await self.evaluate("[location.href, document.title]", timeout=8)
        except Exception as e:
            return {"error": f"page did not answer after load: {e}"}
        out: dict = {"final_url": href, "title": title}
        failed_docs = [r for r in self.network.values() if r["seq"] > seq0 and r.get("type") == "Document"
                       and (r.get("failed") or (r.get("status") or 0) >= 400)]
        if href.startswith("data:") or failed_docs:
            d = failed_docs[-1] if failed_docs else {}
            out["loaded"] = False
            out["error"] = (f"navigation failed: {d.get('failed') or ('HTTP ' + str(d.get('status')) if d else 'Safari error page')}"
                            f" for {d.get('url', '?')} (dev server down, or LAN proxy not running? see `glasswave serve --status`)")
        return out

    async def page_png(self, clip: Optional[dict] = None) -> bytes:
        await self.ensure()
        params = {"format": "png"}
        if clip:
            params["clip"] = {**clip, "scale": 1}
        r = await self.send("Page.captureScreenshot", params, timeout=40)
        return base64.b64decode(r["data"])


# --------------------------------------------------------------------------------------------
# Image utilities
# --------------------------------------------------------------------------------------------
def find_markers(png: bytes) -> tuple[int, int, int, int, int, int]:
    im = np.asarray(Image.open(io.BytesIO(png)).convert("RGB")).astype(np.int16)
    H, W, _ = im.shape
    r, g, b = im[..., 0], im[..., 1], im[..., 2]
    mask = (r > 190) & (g < 120) & (b > 190) & (r - g > 100)
    band = max(16, W // 25)
    left = np.argwhere(mask[:, :band])
    right = np.argwhere(mask[:, W - band:])
    if len(left) < 9 or len(right) < 9:
        raise PhoneFault("calibration markers not found in the device screenshot (is Safari frontmost, the page "
                        "unzoomed and nothing covering the top-left/bottom-right corners?)")
    y0, x0 = int(left[:, 0].min()), int(left[:, 1].min())
    x1 = int(right[:, 1].max()) + (W - band)
    yr = int(right[:, 0].min())
    if abs(yr - y0) > 6:
        raise PhoneFault(f"calibration markers misaligned (left top y={y0}, right top y={yr}); something covers a corner")
    return x0, y0, x1, y0, W, H


def image_diff(a: bytes | Path, b: bytes | Path, out: Path, threshold: int = 24,
               mask_top_px: int = 0) -> dict:
    ia = Image.open(io.BytesIO(a) if isinstance(a, bytes) else a).convert("RGB")
    ib = Image.open(io.BytesIO(b) if isinstance(b, bytes) else b).convert("RGB")
    size_note = None
    if ia.size != ib.size:
        size_note = f"size differs: {ia.size} vs {ib.size}; compared the overlapping region"
        w, h = min(ia.width, ib.width), min(ia.height, ib.height)
        ia, ib = ia.crop((0, 0, w, h)), ib.crop((0, 0, w, h))
    A, B = np.asarray(ia).astype(np.int16), np.asarray(ib).astype(np.int16)
    changed = np.abs(A - B).max(axis=2) > threshold
    if mask_top_px:
        changed[:mask_top_px] = False
    n = int(changed.sum())
    res = {"changed_pixels": n, "changed_pct": round(100 * n / changed.size, 3), "size": list(ia.size)}
    if size_note:
        res["note"] = size_note
    if n:
        ys, xs = np.nonzero(changed)
        res["bbox_px"] = [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())]
        vis = (np.asarray(ib).astype(np.float32) * 0.35).astype(np.uint8)
        vis[changed] = [255, 0, 60]
        img = Image.fromarray(vis)
        ImageDraw.Draw(img).rectangle(res["bbox_px"], outline=(255, 220, 0), width=4)
        img.save(out)
        res["diff_path"] = str(out)
    return res


# --------------------------------------------------------------------------------------------
# Phone-only LAN proxy
# --------------------------------------------------------------------------------------------
class LanProxy:
    def __init__(self) -> None:
        self.servers: dict[int, dict] = {}
        self.rejected: collections.deque = collections.deque(maxlen=50)

    async def start(self, listen_port: int, target_port: int, allow: list[str], ttl_min: float) -> dict:
        await self.stop(listen_port)
        host = lan_ip()

        async def handle(reader, writer):
            peer = writer.get_extra_info("peername")[0]
            if peer not in allow:
                self.rejected.append({"t": time.time(), "peer": peer, "port": listen_port})
                writer.close()
                return
            try:
                ur, uw = await asyncio.open_connection("127.0.0.1", target_port)
            except OSError:
                writer.close()
                return

            async def pipe(r, w):
                try:
                    while data := await r.read(65536):
                        w.write(data)
                        await w.drain()
                except (ConnectionError, asyncio.CancelledError):
                    pass
                finally:
                    with contextlib.suppress(Exception):
                        w.close()
            await asyncio.gather(pipe(reader, uw), pipe(ur, writer))

        srv = await asyncio.start_server(handle, host, listen_port)
        expires = time.time() + ttl_min * 60
        self.servers[listen_port] = {"server": srv, "target": target_port, "allow": allow, "host": host,
                                     "expires": expires,
                                     "timer": asyncio.create_task(self._expire(listen_port, ttl_min * 60))}
        self._persist()
        return self.describe(listen_port)

    def _persist(self) -> None:
        cfg = load_config()
        cfg["proxies"] = [{"listen_port": p, "target_port": s["target"], "allow": s["allow"], "expires": s["expires"]}
                          for p, s in self.servers.items()]
        save_config(cfg)

    async def restore(self) -> None:
        for e in load_config().get("proxies", []):
            left = (e["expires"] - time.time()) / 60
            if left > 0.5:
                try:
                    await self.start(e["listen_port"], e["target_port"], e["allow"], left)
                    log.info("restored LAN proxy :%s -> 127.0.0.1:%s", e["listen_port"], e["target_port"])
                except OSError as ex:
                    log.warning("could not restore LAN proxy :%s: %s", e["listen_port"], ex)

    async def _expire(self, port: int, secs: float) -> None:
        await asyncio.sleep(secs)
        log.info("LAN proxy :%s expired", port)
        await self.stop(port, from_timer=True)

    def describe(self, port: int) -> dict:
        s = self.servers[port]
        return {"url": f"http://{s['host']}:{port}/", "listen": f"{s['host']}:{port}", "target": f"127.0.0.1:{s['target']}",
                "allow": s["allow"], "expires_in_min": round((s["expires"] - time.time()) / 60, 1)}

    async def stop(self, port: Optional[int] = None, from_timer: bool = False) -> list[int]:
        stopped = []
        for p in ([port] if port else list(self.servers)):
            s = self.servers.pop(p, None)
            if s:
                s["server"].close()
                if not from_timer:
                    s["timer"].cancel()
                stopped.append(p)
        self._persist()
        return stopped

    def status(self) -> dict:
        return {"proxies": [self.describe(p) for p in self.servers], "recent_rejects": list(self.rejected)[-10:]}


# --------------------------------------------------------------------------------------------
# Service facade
# --------------------------------------------------------------------------------------------
class Service:
    def __init__(self) -> None:
        self.bridge = Bridge()
        self.device = Device()
        self.tab = LabTab(self.bridge, self.device)
        self.proxy = LanProxy()
        self.last_used = time.monotonic()
        self.apps: list[dict] = []
        self.read_thumb: Optional[np.ndarray] = None
        self.read_lines: list[screen.Line] = []
        self.seen: Optional[tuple[bytes, np.ndarray]] = None
        self.seen_at = 0.0

    # ---- calibration / coordinates -----------------------------------------------------
    async def calibrate(self, force: bool = False) -> dict:
        vp = await self.tab.evaluate("(() => { const vv = window.visualViewport; return {iw: innerWidth, ih: innerHeight, "
                                     "scale: vv ? vv.scale : 1, orient: (screen.orientation && screen.orientation.type) || ''}; })()")
        key = f"{vp['iw']}x{vp['ih']}@{vp['orient']}"
        if abs(vp["scale"] - 1) > 0.01:
            raise PhoneFault(f"page is pinch-zoomed (visualViewport.scale={vp['scale']}); reset zoom before coordinate input")
        c = self.tab.calibration.get(key)
        if c and not force:
            return c
        await self.tab.evaluate(MARK_JS)
        await asyncio.sleep(0.25)
        try:
            png = await self.device.screenshot()
        finally:
            with contextlib.suppress(Exception):
                await self.tab.evaluate(UNMARK_JS)
        x0, y0, x1, y1, W, H = find_markers(png)
        sx = (x1 - x0 + 1) / vp["iw"]
        c = {"key": key, "x0": x0, "y0": y0, "x1": x1, "W": W, "H": H, "sx": sx, "sy": sx,
             "viewport_bottom_px": round(y0 + vp["ih"] * sx), "iw": vp["iw"], "ih": vp["ih"]}
        self.tab.calibration[key] = c
        return c

    async def css_to_norm(self, x: float, y: float) -> tuple[int, int, dict]:
        c = await self.calibrate()
        px, py = c["x0"] + x * c["sx"], c["y0"] + y * c["sy"]
        return round(px / c["W"] * 65535), round(py / c["H"] * 65535), {"screen_px": [round(px), round(py)]}

    async def element_point(self, selector: str, scroll: bool = True) -> dict:
        js = f"""(() => {{ const el = document.querySelector({json.dumps(selector)});
          if (!el) return null;
          let r = el.getBoundingClientRect();
          const off = r.bottom < 0 || r.top > innerHeight || r.right < 0 || r.left > innerWidth;
          if (off && {str(scroll).lower()}) {{ el.scrollIntoView({{block: 'center', inline: 'center', behavior: 'instant'}}); r = el.getBoundingClientRect(); }}
          const x = r.left + r.width / 2, y = r.top + r.height / 2;
          const hit = document.elementFromPoint(x, y);
          const d = n => n ? n.tagName.toLowerCase() + (n.id ? '#' + n.id : '') + (n.classList.length ? '.' + [...n.classList].slice(0, 3).join('.') : '') : null;
          return {{x, y, rect: [r.left, r.top, r.width, r.height], target: d(el), hit: d(hit),
                   occluded: !!hit && hit !== el && !el.contains(hit), scrolled: off}}; }})()"""
        info = await self.tab.evaluate(js)
        if info is None:
            raise PhoneFault(f"no element matches {selector!r}")
        if info.get("scrolled"):
            await asyncio.sleep(0.35)
        return info

    # ---- status ------------------------------------------------------------------------
    async def status(self) -> dict:
        out: dict[str, Any] = {"api": f"127.0.0.1:{API_PORT}", "version": __version__, "lan_ip": None}
        with contextlib.suppress(OSError):
            out["lan_ip"] = lan_ip()
        p = await asyncio.create_subprocess_exec(*PMD3, "usbmux", "list", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            devs = json.loads((await asyncio.wait_for(p.communicate(), 15))[0] or b"[]")
        except Exception:
            devs = []
        out["devices"] = [{k: d.get(k) for k in ("DeviceName", "ProductType", "ProductVersion", "Identifier", "ConnectionType")}
                          for d in devs]
        out["wifi_control"] = {"on": wifi_left() > 0, "minutes_left": round(wifi_left() / 60), "in_use": self.bridge.over_wifi and wifi_left() > 0}
        out["bridge"] = {"alive": await self.bridge.alive(), "restarts": self.bridge.restarts, "last_error": self.bridge.last_error}
        if out["bridge"]["alive"]:
            try:
                ts = await self.bridge.targets()
                out["safari_tabs"] = [{"id": t["id"], "url": t["url"][:120], "lab": t["id"] == self.tab.page_id} for t in ts]
            except Exception as e:
                out["safari_tabs_error"] = str(e)
        out["lab_tab"] = {"page_id": self.tab.page_id, "connected": self.tab.ws is not None,
                          "responsive": await self.tab._alive()}
        out["hid_session_open"] = self.device._hid is not None
        out["calibrations"] = list(self.tab.calibration)
        out["lan"] = self.proxy.status()
        hints = []
        if not out["devices"] and not wifi_left():
            hints.append("No iPhone over USB: plug it in, or run `glasswave wifi on` (same Wi-Fi, phone unlocked).")
        elif not out["bridge"]["alive"]:
            hints.append("CDP bridge down: enable Settings > Apps > Safari > Advanced > Web Inspector; see cdp-bridge.log in the state folder.")
        elif not out["lab_tab"]["responsive"]:
            hints.append("Lab tab not responsive yet: `glasswave open URL` creates/foregrounds it (phone must be unlocked).")
        out["hints"] = hints
        return out

    async def discover_phone_ip(self, port: int) -> str:
        """The phone's address: known over Wi-Fi, otherwise from the lab tab opening a one-time URL here. It uses the port that will
        be served anyway, so one firewall rule is enough."""
        if self.bridge.over_wifi and wifi_left():
            with contextlib.suppress(ValueError):
                return str(ipaddress.IPv4Address(await ANCHOR.host()))
        host = lan_ip()
        got: asyncio.Future = asyncio.get_running_loop().create_future()
        path = f"/{secrets.token_urlsafe(16)}"

        async def handle(reader, writer):
            peer = writer.get_extra_info("peername")[0]
            known = False
            with contextlib.suppress(Exception):
                known = (await asyncio.wait_for(reader.readline(), 2)).startswith(f"GET {path} ".encode())
            if not known:
                writer.close()
                return
            with contextlib.suppress(Exception):
                body = b"<!doctype html><title>glasswave</title><p>Phone address recorded.</p>"
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\nContent-Length: "
                             + str(len(body)).encode() + b"\r\n\r\n" + body)
                await writer.drain()
            writer.close()
            if not got.done():
                got.set_result(peer)

        srv = await asyncio.start_server(handle, host, port)
        try:
            await self.tab.navigate(f"http://{host}:{port}{path}", wait=False)
            ip = await asyncio.wait_for(got, 15)
        except asyncio.TimeoutError:
            raise PhoneFault(f"the phone could not reach this computer at {host}:{port}: put both on the same Wi-Fi, and allow "
                             f"incoming TCP port {port} in this computer's firewall")
        finally:
            srv.close()
            await srv.wait_closed()
        cfg = load_config()
        cfg["phone_ip"] = ip
        save_config(cfg)
        return ip


S = Service()


def prune_shots() -> None:
    """Screenshots show a real phone, so they are not kept for ever."""
    for p in SHOTS.glob("*.png"):
        with contextlib.suppress(OSError):
            if time.time() - p.stat().st_mtime > KEEP_SHOTS_DAYS * 86400:
                p.unlink()


async def idle_exit() -> None:
    while True:
        await asyncio.sleep(30)
        if IDLE_EXIT_SECONDS and time.monotonic() - S.last_used > IDLE_EXIT_SECONDS and not S.proxy.servers and not wifi_left():
            log.info("idle; stopping (the next command starts it again)")
            signal.raise_signal(signal.SIGTERM)


@contextlib.asynccontextmanager
async def lifespan(_app):
    prune_shots()
    S.bridge.start()
    S.idle_task = asyncio.create_task(idle_exit())
    S.wifi_task = asyncio.create_task(wifi_expiry())
    await S.proxy.restore()
    yield
    for p in list(S.proxy.servers):  # keep config entries so a restart restores them
        S.proxy.servers[p]["server"].close()
    await S.device.reset()
    await S.bridge.stop()


app = FastAPI(title="glasswave", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
TOKEN = token()
ALLOWED_API_HOSTS = {f"127.0.0.1:{API_PORT}", f"localhost:{API_PORT}"}


@app.middleware("http")
async def _guard(request: Request, call_next):
    # A web page in a desktop browser can reach loopback; refuse foreign Host headers (DNS rebinding) and
    # non-JSON POSTs (simple cross-origin form posts need no CORS preflight).
    if not secrets.compare_digest(request.headers.get(TOKEN_HEADER, "").encode(), TOKEN.encode()):
        return JSONResponse({"error": "missing or wrong token"}, status_code=401)
    S.last_used = time.monotonic()
    if request.headers.get("host", "") not in ALLOWED_API_HOSTS:
        return JSONResponse({"error": "forbidden host"}, status_code=403)
    if request.method == "POST" and not request.headers.get("content-type", "").startswith("application/json"):
        return JSONResponse({"error": "POST requires Content-Type: application/json"}, status_code=415)
    if request.headers.get("origin"):
        return JSONResponse({"error": "browser-origin requests are not allowed"}, status_code=403)
    if request.method == "POST" and request.url.path not in ("/stop", "/wifi", "/serve") and S.device._rsd is not None:
        S.awake_task = asyncio.create_task(S.device.keep_awake())
    return await call_next(request)


@app.exception_handler(PhoneFault)
async def _fault(_: Request, e: PhoneFault):
    return JSONResponse({"error": str(e)}, status_code=409)


@app.exception_handler(Exception)
async def _any_err(_: Request, e: Exception):
    log.exception("unhandled")
    return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)


async def body(req: Request) -> dict:
    try:
        return await req.json()
    except Exception:
        return {}


@app.get("/health")
async def r_health():
    return {"app": "glasswave", "version": __version__}


@app.post("/stop")
async def r_stop():
    asyncio.get_running_loop().call_later(0.2, signal.raise_signal, signal.SIGTERM)
    return {"stopping": True}


@app.get("/status")
async def r_status():
    return await S.status()


async def wifi_expiry() -> None:
    """Close every Wi-Fi link to the phone when the time is up."""
    while True:
        await asyncio.sleep(5)
        if wifi_cfg().get("until") and not wifi_left():
            await wifi_close()


async def wifi_close() -> None:
    WIFI_PATH.write_text(json.dumps({"udid": wifi_cfg().get("udid")}))
    if not await usb_devices():
        await S.device.reset()
        p = S.bridge.proc
        if S.bridge.over_wifi and p and p.returncode is None:
            p.terminate()
    await ANCHOR.close()
    S.bridge.over_wifi = False
    log.info("Wi-Fi control is off")


@app.post("/wifi")
async def wifi(req: Request):
    b = await body(req)
    if b.get("action") == "off":
        await wifi_close()
    elif b.get("action") == "on":
        minutes = min(max(float(b.get("minutes") or 60), 1), 720)
        udid = None
        if usb := await usb_devices():  # with the cable in: allow this computer in over Wi-Fi, and remember this phone
            ld = await create_using_usbmux(serial=usb[0].serial)
            try:
                udid = ld.udid
                if not await ld.get_enable_wifi_connections():
                    await ld.set_enable_wifi_connections(True)
            finally:
                await ld.close()
        udid = udid or wifi_cfg().get("udid")
        if ANCHOR.alive() and ANCHOR.ld.udid == udid:  # connected already: just more time
            WIFI_PATH.write_text(json.dumps({**wifi_cfg(), "until": time.time() + minutes * 60}))
            return {"on": True, "minutes_left": round(minutes)}
        try:
            ld = await find_on_wifi(udid)
        except Exception as e:
            raise PhoneFault("the iPhone was not found on Wi-Fi: unlock it, put it on the same network as this computer, and if "
                            f"this is the first time run `wifi on` once with the cable in ({e or type(e).__name__})")
        try:
            if not str(ld.product_type).startswith("iPhone"):
                raise PhoneFault(f"found {ld.product_type} on Wi-Fi, not an iPhone")
            udid, host = ld.udid, ld.hostname
        finally:
            await ld.close()
        WIFI_PATH.write_text(json.dumps({"udid": udid, "host": host, "until": time.time() + minutes * 60}))
    return {"on": wifi_left() > 0, "minutes_left": round(wifi_left() / 60)}


@app.post("/doctor")
async def r_doctor():
    res = {"ddi": await S.device.ensure_ddi()}
    res["status"] = await S.status()
    return res


@app.post("/open")
async def r_open(req: Request):
    b = await body(req)
    if not re.match(r"[a-z][a-z0-9+.-]*:", b["url"], re.I):
        if not re.match(r"(localhost|[\w-]+(\.[\w-]+)+)([:/?#]|$)", b["url"]):
            raise PhoneFault(f"{b['url']!r} is not a web address. To open an app: phone_open_app, or `glasswave app` on the command line")
        b["url"] = "https://" + b["url"]
    if b.get("new_tab"):
        async with S.tab.lock:
            await S.tab._new_tab({t["id"] for t in await S.bridge.targets()})
    return {"page_id": await S.tab.ensure(), **await S.tab.navigate(b["url"], wait=b.get("wait", True),
                                                                    timeout=b.get("timeout", 30))}


@app.post("/reload")
async def r_reload(req: Request):
    b = await body(req)
    return await S.tab.reload(hard=b.get("hard", True), timeout=b.get("timeout", 30))


@app.post("/back")
async def r_back():
    await S.tab.evaluate("history.back()")
    await asyncio.sleep(1)
    return {"url": await S.tab.evaluate("location.href")}


@app.post("/eval")
async def r_eval(req: Request):
    b = await body(req)
    return {"value": await S.tab.evaluate(b["expr"], await_promise=b.get("await", True), timeout=b.get("timeout", 20))}


@app.post("/query")
async def r_query(req: Request):
    b = await body(req)
    sel, limit = b["selector"], int(b.get("limit", 10))
    js = f"""(() => {{ const els = [...document.querySelectorAll({json.dumps(sel)})];
      return {{count: els.length, items: els.slice(0, {limit}).map(el => {{ const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
        return {{tag: el.tagName.toLowerCase(), id: el.id || undefined, class: el.className && String(el.className).slice(0, 120) || undefined,
          text: (el.innerText || el.value || '').trim().replace(/\\s+/g, ' ').slice(0, 160),
          rect: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
          visible: r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none' && +cs.opacity > 0,
          inViewport: r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth,
          display: cs.display, position: cs.position, html: el.outerHTML.slice(0, {int(b.get("html", 300))}) }}; }}) }}; }})()"""
    return await S.tab.evaluate(js)


@app.post("/style")
async def r_style(req: Request):
    b = await body(req)
    props = b.get("props") or ["display", "position", "top", "bottom", "left", "right", "width", "height", "margin",
                               "padding", "box-sizing", "overflow", "z-index", "transform", "opacity", "visibility",
                               "font-size", "line-height", "color", "background-color", "inset", "max-height", "min-height"]
    js = f"""(() => {{ const el = document.querySelector({json.dumps(b['selector'])}); if (!el) return null;
      const cs = getComputedStyle(el{', ' + json.dumps(b['pseudo']) if b.get('pseudo') else ''}); const o = {{}};
      for (const p of {json.dumps(props)}) o[p] = cs.getPropertyValue(p);
      const r = el.getBoundingClientRect(); o.__rect = [r.left, r.top, r.width, r.height]; return o; }})()"""
    v = await S.tab.evaluate(js)
    if v is None:
        raise PhoneFault(f"no element matches {b['selector']!r}")
    return v


@app.post("/rules")
async def r_rules(req: Request):
    """Matched CSS rules for the first element matching selector (why does it have that style?)."""
    b = await body(req)
    await S.tab.ensure()
    doc = await S.tab.send("DOM.getDocument", {"depth": 1})
    q = await S.tab.send("DOM.querySelector", {"nodeId": doc["root"]["nodeId"], "selector": b["selector"]})
    if not q.get("nodeId"):
        raise PhoneFault(f"no element matches {b['selector']!r}")
    m = await S.tab.send("CSS.getMatchedStylesForNode", {"nodeId": q["nodeId"]})
    want = set(b.get("props") or [])
    rules = []
    for entry in reversed(m.get("matchedCSSRules") or []):  # most specific/last first
        rule = entry.get("rule", {})
        props = [f"{p['name']}: {p['value']}" + (" !important" if p.get("important") else "")
                 for p in (rule.get("style") or {}).get("cssProperties", [])
                 if p.get("value") and (not want or p["name"] in want) and not p.get("disabled")]
        if props:
            rng = (rule.get("style") or {}).get("range") or {}
            rules.append({"selector": (rule.get("selectorList") or {}).get("text"), "origin": rule.get("origin"),
                          "source": rule.get("styleSheetId"), "line": rng.get("startLine"), "props": props[:40],
                          "media": [md.get("text") for md in rule.get("media", [])] or None})
    inline = [f"{p['name']}: {p['value']}" for p in ((m.get("inlineStyle") or {}).get("cssProperties") or []) if p.get("value")]
    return {"inline": inline, "rules": rules[: int(b.get("limit", 25))]}


@app.post("/measure")
async def r_measure():
    m = await S.tab.evaluate(MEASURE_JS)
    m["calibration"] = next(iter(S.tab.calibration.values()), None)
    return m


@app.get("/console")
async def r_console(since: int = 0, level: str = "", limit: int = 100):
    lv = set(level.split(",")) if level else None
    items = [e for e in S.tab.console if e["seq"] > since and (not lv or e["level"] in lv)]
    return {"items": items[-limit:], "last_seq": S.tab.seq}


@app.post("/console/clear")
async def r_console_clear():
    S.tab.console.clear()
    S.tab.network.clear()
    return {"cleared": True, "last_seq": S.tab.seq}


@app.get("/network")
async def r_network(since: int = 0, limit: int = 100, failed: bool = False, filter: str = ""):
    items = [r for r in S.tab.network.values() if r["seq"] > since
             and (not failed or r.get("failed") or (r.get("status") or 0) >= 400)
             and (not filter or filter in (r.get("url") or ""))]
    return {"items": items[-limit:], "last_seq": S.tab.seq}


@app.get("/network/body")
async def r_network_body(id: str):
    await S.tab.ensure()
    r = await S.tab.send("Network.getResponseBody", {"requestId": id})
    data = r.get("body", "")
    return {"base64": r.get("base64Encoded", False), "length": len(data), "body": data[:20000]}


@app.post("/wait")
async def r_wait(req: Request):
    b = await body(req)
    expr = b.get("expr") or f"!!document.querySelector({json.dumps(b['selector'])})"
    deadline = time.monotonic() + float(b.get("timeout", 10))
    while time.monotonic() < deadline:
        with contextlib.suppress(PhoneFault):
            if await S.tab.evaluate(expr, timeout=5):
                return {"ok": True}
        await asyncio.sleep(0.25)
    raise PhoneFault(f"wait timed out: {expr}")


@app.post("/calibrate")
async def r_calibrate(req: Request):
    b = await body(req)
    return await S.calibrate(force=b.get("force", True))


@app.post("/tap")
async def r_tap(req: Request):
    b = await body(req)
    info: dict = {}
    if b.get("selector"):
        info = await S.element_point(b["selector"], scroll=b.get("scroll", True))
        x, y = info["x"], info["y"]
    elif "x" in b:
        x, y = float(b["x"]), float(b["y"])
    else:
        raise PhoneFault("give selector, or x and y (CSS px)")
    nx, ny, extra = await S.css_to_norm(x, y)
    await S.device.tap(nx, ny, hold=float(b.get("hold", 0.06)))
    await asyncio.sleep(float(b.get("settle", 0.3)))
    return {**info, "css": [round(x, 1), round(y, 1)], **extra, "norm": [nx, ny]}


@app.post("/drag")
async def r_drag(req: Request):
    """Real finger drag. Either x1,y1,x2,y2 in CSS px, or direction (up|down|left|right = finger motion
    direction is the *content* direction: 'down' scrolls the page down) and distance in CSS px."""
    b = await body(req)
    dur = float(b.get("duration", 0.4))
    if "direction" in b:
        c = await S.calibrate()
        cx, cy, d = c["iw"] / 2, c["ih"] / 2, float(b.get("distance", c["ih"] * 0.5))
        vec = {"down": (0, -d), "up": (0, d), "right": (-d, 0), "left": (d, 0)}[b["direction"]]
        x1, y1 = cx - vec[0] / 2, cy - vec[1] / 2
        x2, y2 = cx + vec[0] / 2, cy + vec[1] / 2
    else:
        x1, y1, x2, y2 = (float(b[k]) for k in ("x1", "y1", "x2", "y2"))
    before = await S.tab.evaluate("[scrollX, scrollY, innerHeight]")
    n1, m1, _ = await S.css_to_norm(x1, y1)
    n2, m2, _ = await S.css_to_norm(x2, y2)
    await S.device.drag(n1, m1, n2, m2, duration=dur, steps=int(b.get("steps", 24)), hold_end=float(b.get("hold_end", 0)))
    await asyncio.sleep(float(b.get("settle", 0.8)))
    after = await S.tab.evaluate("[scrollX, scrollY, innerHeight]")
    return {"from_css": [x1, y1], "to_css": [x2, y2], "scroll_before": before[:2], "scroll_after": after[:2],
            "innerHeight_before": before[2], "innerHeight_after": after[2]}


@app.post("/type")
async def r_type(req: Request):
    b = await body(req)
    if b.get("selector"):
        await r_tap_inner(b["selector"])
    await S.device.type_text(b["text"])
    if b.get("enter"):
        await S.device.keys([NAMED_KEYS["enter"]], [])
    if not b.get("keep_keyboard"):
        await S.device.detach_keyboard()
    await asyncio.sleep(0.2)
    return {"typed": len(b["text"]), "active": await S.tab.evaluate(
        "document.activeElement && {tag: document.activeElement.tagName, value: document.activeElement.value}")}


async def r_tap_inner(selector: str) -> None:
    info = await S.element_point(selector)
    nx, ny, _ = await S.css_to_norm(info["x"], info["y"])
    await S.device.tap(nx, ny)
    await asyncio.sleep(0.5)


@app.post("/key")
async def r_key(req: Request):
    b = await body(req)
    name = b["name"].lower()
    if name in NAMED_KEYS:
        usage = NAMED_KEYS[name]
    elif len(name) == 1 and name in ASCII_TO_HID:
        usage = ASCII_TO_HID[name][0]
    else:
        raise PhoneFault(f"unknown key {name!r}; named keys: {sorted(NAMED_KEYS)} or a single character")
    mods = [MODS[m] for m in b.get("mods", [])]
    await S.device.keys([usage], mods, count=int(b.get("count", 1)))
    if not b.get("keep_keyboard"):
        await S.device.detach_keyboard()
    return {"key": name, "mods": b.get("mods", [])}


# ---- any app: points are 0..1 of the screen, and Safari is never brought forward ------------------------
def norm_point(x: Any, y: Any) -> tuple[int, int]:
    x, y = float(x), float(y)
    if not (0 <= x <= 1 and 0 <= y <= 1):
        raise PhoneFault("x and y are fractions of the screen, from 0 to 1 (0.5 0.5 is the middle)")
    return round(x * 65535), round(y * 65535)


def thumb(png: bytes) -> np.ndarray:
    im = Image.open(io.BytesIO(png)).convert("L")
    small = im.crop((0, im.height * 7 // 100, im.width, im.height)).resize((240, 480), Image.Resampling.BILINEAR)  # no status bar
    return np.asarray(small).astype(np.int16)


def moved(a: np.ndarray, b: np.ndarray, cells: int = 60) -> bool:
    """More than a blinking cursor changed."""
    return int((np.abs(a - b) > 12).sum()) > cells


async def look() -> tuple[bytes, np.ndarray]:
    if S.seen and S.device.motion.quiet_since(S.seen_at):
        return S.seen  # nothing has moved since the last look
    png = await S.device.screenshot()
    S.seen, S.seen_at = (png, await asyncio.to_thread(thumb, png)), time.monotonic() + 0.05  # the screenshot disturbs the stream
    return S.seen


async def still(before: Optional[np.ndarray], since: float, react: float = 0, timeout: float = 1.8, quiet: float = QUIET) -> tuple[bytes, np.ndarray, bool]:
    """A look at the screen as soon as it is at rest. With `before`, it first gets `react` seconds after `since` to change.
    The last value says whether it differs from `before`."""
    motion, start = S.device.motion, time.monotonic()
    while True:
        moving = await motion.rest(since, react, start + timeout - time.monotonic(), quiet)
        if moving is None:
            break
        looked = time.monotonic()
        png, now = await look()
        changed = before is not None and moved(before, now)
        # Moved, but nothing to show for it: a button lit up and its page is still to come. Look again when something else moves.
        # (Taking a screenshot disturbs the stream itself, so motion during it says nothing.)
        if changed or before is None or not moving or looked - start > timeout:
            return png, now, changed
        since = time.monotonic()
        react = max(0.0, react - (since - looked))
    # No motion signal: compare screenshots.
    png, last = await look()
    changed = before is not None and moved(before, last)
    while time.monotonic() - start < timeout:
        png, now = await look()
        changed = changed or (before is not None and moved(before, now))
        if not moved(last, now) and (changed or before is None or time.monotonic() - since > react):
            return png, now, changed
        last = now
    return png, last, changed


async def words(png: bytes, t: np.ndarray) -> list[screen.Line]:
    """The words on a screenshot; not read again while the picture is the same."""
    if S.read_thumb is None or moved(S.read_thumb, t, 0):
        try:
            S.read_lines = await asyncio.to_thread(screen.read, png)
        except RuntimeError as e:
            raise PhoneFault(str(e))
        S.read_thumb = t
    return S.read_lines


def as_json(lines: list[screen.Line]) -> list[dict]:
    return [{"text": e.text, "x": round(e.x, 3), "y": round(e.y, 3)} for e in lines]


async def report(b: dict, png: bytes, t: np.ndarray, force: bool = False) -> dict:
    """The screen, when the caller asked for it with look or image."""
    out: dict[str, Any] = {}
    if b.get("look") or b.get("image") or force:
        if screen.available():
            out["lines"] = as_json(await words(png, t))
        else:
            out["note"] = f"text cannot be read here: {screen.INSTALL}"
        if b.get("image") or "lines" not in out:
            out["png"] = base64.b64encode(png).decode()
    return out


async def find_text(text: str, timeout: float) -> tuple[bytes, np.ndarray, list[screen.Line]]:
    deadline = time.monotonic() + timeout
    while True:
        png, t = await look()
        lines = await words(png, t)
        if m := screen.match(text, lines):
            return png, t, m
        if time.monotonic() > deadline:
            seen = " | ".join(e.text for e in lines)[:600]
            raise PhoneFault(f"{text!r} is not on screen. On screen now: {seen or '(no readable text)'}")
        await asyncio.sleep(0.05)


@app.post("/check")
async def r_check():
    """Prove that the screen can be read and that touch opens, without touching anything."""
    await S.device.screenshot()

    async def nothing(_svc):
        return None
    await S.device._with_hid(nothing)
    return {"ok": True}


@app.post("/screen")
async def r_screen(req: Request):
    """What is on screen: a device screenshot (when image is set or text cannot be read) and its words."""
    out = await report(await body(req), *await look(), force=True)
    S.device.warm_up()
    return out


@app.post("/find")
async def r_find(req: Request):
    b = await body(req)
    png, t, m = await find_text(b["text"], float(b.get("timeout", 8)))
    return {"found": as_json(m), **await report(b, png, t)}


@app.post("/touch")
async def r_touch(req: Request):
    b = await body(req)
    out: dict[str, Any] = {}
    if b.get("text"):
        _, before, m = await find_text(b["text"], float(b.get("timeout", 8)))
        nth = int(b.get("nth") or 0)
        if len(m) > 1 and not nth:
            raise PhoneFault(f"{len(m)} places say {b['text']!r}; nothing was tapped. Give nth: "
                            + ", ".join(f"{i}: {e.text!r} at {e.x:.2f} {e.y:.2f}" for i, e in enumerate(m, 1)))
        if nth > len(m) or nth < 0:
            raise PhoneFault(f"only {len(m)} match for {b['text']!r}")
        e = m[max(nth, 1) - 1]
        out["text"], x, y = e.text, e.x, e.y
    elif b.get("x") is not None and b.get("y") is not None:
        x, y = b["x"], b["y"]
        norm_point(x, y)
        _, before = await look()
    else:
        raise PhoneFault("give text, or x and y")
    since = time.monotonic()
    await S.device.tap(*norm_point(x, y), hold=min(max(float(b.get("hold", 0.06)), 0.03), 5))
    png, now, changed = await still(before, since, react=0.8)
    res: dict[str, Any] = {"tapped": {**out, "x": round(float(x), 3), "y": round(float(y), 3)}}
    if not changed:
        # Never repeated here: the tap may have worked without showing it, and twice could mean sent twice.
        res["warning"] = "the screen looks the same as before the tap: check before you go on or tap again"
    return {**res, **await report(b, png, now)}


@app.post("/swipe")
async def r_swipe(req: Request):
    b = await body(req)
    if b.get("direction"):
        # Named after where the content goes to: down shows what is further down. Clear of the edge gestures.
        x1, y1, x2, y2 = {"down": (.5, .75, .5, .3), "up": (.5, .35, .5, .8), "right": (.85, .5, .15, .5),
                          "left": (.15, .5, .85, .5)}[b["direction"]]
    else:
        x1, y1, x2, y2 = (b[k] for k in ("x1", "y1", "x2", "y2"))
    await S.device.drag(*norm_point(x1, y1), *norm_point(x2, y2), duration=min(float(b.get("duration", 0.25)), 5),
                        hold_end=0.12)  # rest before lifting: a list still gliding would make every position read next wrong
    png, t, _ = await still(None, time.monotonic(), react=0.1)
    return {"swiped": [x1, y1, x2, y2], **await report(b, png, t)}


@app.post("/write")
async def r_write(req: Request):
    """Type into whatever has the keyboard in the front app."""
    b = await body(req)
    text, typable = b["text"], all(c in ASCII_TO_HID for c in b["text"])
    if b.get("replace"):
        await S.device.keys([ASCII_TO_HID["a"][0]], [KEY_LEFT_GUI])
    pasted = (not typable or len(text) > 12) and await S.device.paste(text, only_if_restorable=typable)
    if not pasted:
        await S.device.type_text(text)
    if b.get("enter"):
        await S.device.keys([NAMED_KEYS["enter"]], [])
    await S.device.detach_keyboard()
    png, t, _ = await still(None, time.monotonic())
    return {"pasted" if pasted else "typed": len(text), **await report(b, png, t)}


async def installed_apps(refresh: bool = False) -> list[dict]:
    if refresh or not S.apps:
        S.apps = sorted(({"name": a.get("name") or "", "id": a["bundleIdentifier"]} for a in await S.device.list_apps()
                         if a.get("bundleIdentifier")), key=lambda a: a["name"].casefold())
    return S.apps


@app.post("/apps")
async def r_apps(req: Request):
    b = await body(req)
    q = (b.get("filter") or "").casefold()
    return {"apps": [a for a in await installed_apps(True) if q in a["name"].casefold() or q in a["id"].casefold()]}


@app.post("/launch")
async def r_launch(req: Request):
    b = await body(req)
    want = b["app"].casefold()
    for refresh in (False, True):
        apps = await installed_apps(refresh)
        m = ([a for a in apps if want in (a["id"].casefold(), a["name"].casefold())]
             or [a for a in apps if want in a["name"].casefold()])
        if m:
            break
    if len(m) != 1:
        raise PhoneFault(f"{len(m)} apps match {want!r}" + (": " + ", ".join(f"{a['name']} ({a['id']})" for a in m[:10]) if m else ""))
    _, before = await look()
    since = time.monotonic()
    await S.device.launch(m[0]["id"])
    if S.device.motion.live():
        await asyncio.sleep(0.6)  # it zooms in first, and an app that was not running pauses on the way
    png, t, _ = await still(before, since, react=0.6, timeout=2.5, quiet=0.2)
    return {"opened": m[0], **await report(b, png, t)}


@app.post("/button")
async def r_button(req: Request):
    b = await body(req)
    name = b["name"]
    if name not in SAFE_BUTTONS :
        raise PhoneFault(f"button {name!r} is blocked (lock needs the user to unlock again); allowed: {sorted(SAFE_BUTTONS)}")
    await S.device.button(name)
    return {"pressed": name}


@app.post("/shot")
async def r_shot(req: Request):
    b = await body(req)
    kind = b.get("kind", "page")
    path = Path(b["path"]) if b.get("path") else stamp_path(kind)
    if kind == "device":
        png = await S.device.screenshot()
    elif kind == "page":
        png = await S.tab.page_png()
    elif kind == "full":
        dims = await S.tab.evaluate("[document.documentElement.scrollWidth, document.documentElement.scrollHeight]")
        h = min(dims[1], int(b.get("max_height", 12000)))
        png = await S.tab.page_png({"x": 0, "y": 0, "width": dims[0], "height": h})
    elif kind == "element":
        r = await S.tab.evaluate(f"""(() => {{ const el = document.querySelector({json.dumps(b['selector'])}); if (!el) return null;
            const r = el.getBoundingClientRect(); return [r.left + scrollX, r.top + scrollY, r.width, r.height]; }})()""")
        if not r:
            raise PhoneFault(f"no element matches {b['selector']!r}")
        pad = float(b.get("pad", 0))
        png = await S.tab.page_png({"x": max(0, r[0] - pad), "y": max(0, r[1] - pad), "width": r[2] + 2 * pad, "height": r[3] + 2 * pad})
    else:
        raise PhoneFault("kind must be page|full|element|device")
    path.write_bytes(png)
    im = Image.open(io.BytesIO(png))
    return {"path": str(path), "kind": kind, "size": list(im.size)}


@app.post("/diff")
async def r_diff(req: Request):
    b = await body(req)
    out = Path(b.get("out") or stamp_path("diff"))
    return image_diff(Path(b["a"]), Path(b["b"]), out, int(b.get("threshold", 24)), int(b.get("mask_top_px", 0)))


@app.post("/baseline")
async def r_baseline(req: Request):
    """save: capture and store baselines/NAME.png; check: capture now and diff against it."""
    b = await body(req)
    name = "".join(c for c in b["name"] if c.isalnum() or c in "-_.") or "baseline"
    ref = BASELINES / f"{name}.png"
    shot = await r_shot_inner({k: v for k, v in b.items() if k in ("kind", "selector", "max_height", "pad")})
    if b.get("action", "check") == "save" or not ref.exists():
        ref.write_bytes(Path(shot["path"]).read_bytes())
        return {"saved": str(ref), "size": shot["size"]}
    mask = 0
    if shot["kind"] == "device":
        c = next(iter(S.tab.calibration.values()), None)
        mask = c["y0"] if c else 190  # status bar clock/battery change between captures
    res = image_diff(ref, Path(shot["path"]), stamp_path(f"diff-{name}"), int(b.get("threshold", 24)), mask)
    res.update(baseline=str(ref), current=shot["path"],
               verdict="match" if res["changed_pct"] <= float(b.get("tolerance_pct", 0.1)) else "changed")
    return res


async def r_shot_inner(params: dict) -> dict:
    class _R:
        async def json(self):
            return params
    return await r_shot(_R())  # type: ignore[arg-type]


@app.post("/serve")
async def r_serve(req: Request):
    b = await body(req)
    action = b.get("action", "start")
    if action == "stop":
        return {"stopped": await S.proxy.stop(b.get("listen_port"))}
    if action == "status":
        return S.proxy.status()
    allow = b.get("allow") or []
    if not allow:
        ip = load_config().get("phone_ip")
        if not ip or b.get("rediscover"):
            ip = await S.discover_phone_ip(int(b.get("listen_port") or b["target_port"]))
        allow = [ip]
    return await S.proxy.start(int(b.get("listen_port") or b["target_port"]), int(b["target_port"]), allow,
                                 float(b.get("ttl_min", 240)))


def main() -> None:
    uvicorn.run(app, host="127.0.0.1", port=API_PORT, log_level="warning")


if __name__ == "__main__":
    main()

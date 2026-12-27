"""Command line for glasswave. Output is JSON. The web commands use CSS px; see, tap, at and swipe use the whole screen, 0 to 1."""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
import urllib.parse

from . import __version__, client


def call(method: str, path: str, payload=None, timeout: float = 180):
    try:
        return client.call(method, path, payload, timeout)
    except client.PhoneError as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)


def out(obj):
    print(json.dumps(obj, indent=1, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(prog="glasswave", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    ap.add_argument("--version", action="version", version=__version__)
    sp.add_parser("setup", help="start here: checks everything and says what to do next")
    sp.add_parser("mcp", help="run the MCP server on stdio (your agent starts this)")
    sp.add_parser("stop", help="stop the background daemon (it also stops when idle)")
    p = sp.add_parser("see", help="the words on screen, with positions")
    p.add_argument("--image", metavar="FILE", help="also save a screenshot")
    p = sp.add_parser("tap", help="tap words on screen, in any app")
    p.add_argument("text"); p.add_argument("--nth", type=int, default=0); p.add_argument("--hold", type=float, default=0.06)
    p = sp.add_parser("at", help="tap a point, 0 to 1 across and down")
    p.add_argument("x", type=float); p.add_argument("y", type=float); p.add_argument("--hold", type=float, default=0.06)
    p = sp.add_parser("find", help="wait for words to appear on screen")
    p.add_argument("text"); p.add_argument("--timeout", type=float, default=8)
    p = sp.add_parser("swipe", help="swipe the front app: down shows what is further down")
    p.add_argument("direction", choices=["down", "up", "left", "right"])
    p = sp.add_parser("write", help="type into the front app")
    p.add_argument("text"); p.add_argument("--replace", action="store_true"); p.add_argument("--enter", action="store_true")
    p = sp.add_parser("app", help="open an app by name or bundle id")
    p.add_argument("name")
    p = sp.add_parser("apps", help="list installed apps")
    p.add_argument("filter", nargs="?", default="")
    sp.add_parser("status", help="device, bridge, tabs, lab tab, LAN proxy + hints")
    sp.add_parser("doctor", help="mount the developer disk image if needed, then status")
    w = sp.add_parser("wifi", help="control the iPhone without the cable: on [minutes, default 60] | off | status")
    w.add_argument("action", choices=["on", "off", "status"])
    w.add_argument("minutes", nargs="?", type=float, default=60)

    p = sp.add_parser("open", help="navigate the lab tab (created on demand with Cmd+T)")
    p.add_argument("url"); p.add_argument("--new-tab", action="store_true"); p.add_argument("--no-wait", action="store_true")
    p = sp.add_parser("reload", help="reload the lab tab (cache bypass by default)")
    p.add_argument("--soft", action="store_true")
    sp.add_parser("back", help="history.back()")

    p = sp.add_parser("eval", help="evaluate JS in the page (promises awaited); use - to read stdin")
    p.add_argument("expr")
    p = sp.add_parser("query", help="list elements matching a selector (rect, visibility, text, html)")
    p.add_argument("selector"); p.add_argument("--limit", type=int, default=10); p.add_argument("--html", type=int, default=300)
    p = sp.add_parser("style", help="computed style of the first match")
    p.add_argument("selector"); p.add_argument("props", nargs="*"); p.add_argument("--pseudo")
    p = sp.add_parser("rules", help="matched CSS rules for the first match (optionally only some props)")
    p.add_argument("selector"); p.add_argument("props", nargs="*")
    sp.add_parser("measure", help="viewport, visual viewport, safe-area insets, scroll, toolbar-related sizes")
    p = sp.add_parser("wait", help="wait for a selector (or --expr truthy)")
    p.add_argument("selector", nargs="?"); p.add_argument("--expr"); p.add_argument("--timeout", type=float, default=10)

    p = sp.add_parser("console", help="buffered console / exceptions / log entries")
    p.add_argument("--since", type=int, default=0); p.add_argument("--level", default=""); p.add_argument("--limit", type=int, default=100)
    p.add_argument("--clear", action="store_true", help="clear console+network buffers")
    p = sp.add_parser("network", help="buffered network requests")
    p.add_argument("--since", type=int, default=0); p.add_argument("--failed", action="store_true")
    p.add_argument("--filter", default=""); p.add_argument("--limit", type=int, default=100); p.add_argument("--body", metavar="REQUEST_ID")

    p = sp.add_parser("web-tap", help="real touch in the Safari tab: a selector, or CSS x y")
    p.add_argument("target", nargs="+"); p.add_argument("--hold", type=float, default=0.06)
    p.add_argument("--no-scroll", action="store_true")
    p = sp.add_parser("web-scroll", help="REAL finger drag: scroll down|up|left|right [distance css px]")
    p.add_argument("direction", choices=["down", "up", "left", "right"]); p.add_argument("distance", nargs="?", type=float)
    p.add_argument("--duration", type=float, default=0.4)
    p = sp.add_parser("web-drag", help="REAL finger drag between CSS points x1 y1 x2 y2")
    p.add_argument("coords", nargs=4, type=float); p.add_argument("--duration", type=float, default=0.6); p.add_argument("--hold-end", type=float, default=0)
    p = sp.add_parser("web-type", help="REAL keyboard typing (ASCII); --into SELECTOR taps it first")
    p.add_argument("text"); p.add_argument("--into"); p.add_argument("--enter", action="store_true")
    p = sp.add_parser("key", help="press a key: enter, escape, tab, backspace, arrows, or a char; --mods cmd,shift")
    p.add_argument("name"); p.add_argument("--mods", default=""); p.add_argument("--count", type=int, default=1)
    p = sp.add_parser("button", help="hardware button: home, volume-up, volume-down, mute (lock is blocked)")
    p.add_argument("name")
    p = sp.add_parser("calibrate", help="re-measure the viewport->screen mapping")

    p = sp.add_parser("shot", help="screenshot: page (viewport) | full (whole document) | element SELECTOR | device")
    p.add_argument("kind", nargs="?", default="page", choices=["page", "full", "element", "device"])
    p.add_argument("selector", nargs="?"); p.add_argument("-o", "--out"); p.add_argument("--pad", type=float, default=0)
    p = sp.add_parser("diff", help="pixel diff of two PNGs")
    p.add_argument("a"); p.add_argument("b"); p.add_argument("-o", "--out"); p.add_argument("--threshold", type=int, default=24)
    p = sp.add_parser("baseline", help="save|check a named visual baseline")
    p.add_argument("action", choices=["save", "check"]); p.add_argument("name")
    p.add_argument("--kind", default="page", choices=["page", "full", "element", "device"]); p.add_argument("--selector")
    p.add_argument("--tolerance", type=float, default=0.1)

    p = sp.add_parser("serve", help="expose a loopback dev port to the phone only (LAN proxy)")
    p.add_argument("target_port", nargs="?", type=int)
    p.add_argument("--port", type=int, help="LAN listen port (default: same as target, so Host-checking dev servers accept it)")
    p.add_argument("--allow", action="append"); p.add_argument("--ttl", type=float, default=240)
    p.add_argument("--rediscover", action="store_true"); p.add_argument("--stop", action="store_true"); p.add_argument("--status", action="store_true")

    a = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to a code page that cannot print every screen
        if isinstance(stream, io.TextIOWrapper) and a.cmd != "mcp":
            stream.reconfigure(encoding="utf-8", errors="replace")
    c = a.cmd
    if c == "setup":
        from . import setup
        r = setup.run()
        out(r)
        sys.exit(0 if r["ready"] else 1)
    elif c == "mcp":
        from . import mcp
        mcp.main()
    elif c == "stop":
        out(call("POST", "/stop") if client.running() else {"stopping": False, "note": "it was not running"})
    elif c == "see":
        r = call("POST", "/screen", {"image": bool(a.image)})
        if a.image:
            with open(a.image, "wb") as f:
                f.write(base64.b64decode(r["png"]))
        for e in r.get("lines", []):
            print(f"{e['x']:.2f} {e['y']:.2f}  {e['text']}")
        if r.get("note"):
            print(r["note"], file=sys.stderr)
    elif c == "tap":
        out(call("POST", "/touch", {"text": a.text, "nth": a.nth, "hold": a.hold}))
    elif c == "at":
        out(call("POST", "/touch", {"x": a.x, "y": a.y, "hold": a.hold}))
    elif c == "find":
        out(call("POST", "/find", {"text": a.text, "timeout": a.timeout}))
    elif c == "swipe":
        out(call("POST", "/swipe", {"direction": a.direction}))
    elif c == "write":
        out(call("POST", "/write", {"text": a.text, "replace": a.replace, "enter": a.enter}))
    elif c == "app":
        out(call("POST", "/launch", {"app": a.name}))
    elif c == "apps":
        for e in call("POST", "/apps", {"filter": a.filter})["apps"]:
            print(f"{e['name']}\t{e['id']}")
    elif c == "status":
        out(call("GET", "/status"))
    elif c == "wifi":
        out(call("POST", "/wifi", {"action": a.action, "minutes": a.minutes}))
    elif c == "doctor":
        out(call("POST", "/doctor"))
    elif c == "open":
        out(call("POST", "/open", {"url": a.url, "new_tab": a.new_tab, "wait": not a.no_wait}))
    elif c == "reload":
        out(call("POST", "/reload", {"hard": not a.soft}))
    elif c == "back":
        out(call("POST", "/back", {}))
    elif c == "eval":
        expr = sys.stdin.read() if a.expr == "-" else a.expr
        out(call("POST", "/eval", {"expr": expr}).get("value"))
    elif c == "query":
        out(call("POST", "/query", {"selector": a.selector, "limit": a.limit, "html": a.html}))
    elif c == "style":
        out(call("POST", "/style", {"selector": a.selector, "props": a.props, "pseudo": a.pseudo}))
    elif c == "rules":
        out(call("POST", "/rules", {"selector": a.selector, "props": a.props}))
    elif c == "measure":
        out(call("POST", "/measure", {}))
    elif c == "wait":
        out(call("POST", "/wait", {"selector": a.selector, "expr": a.expr, "timeout": a.timeout}))
    elif c == "console":
        if a.clear:
            out(call("POST", "/console/clear", {}))
        else:
            out(call("GET", "/console?" + urllib.parse.urlencode({"since": a.since, "level": a.level, "limit": a.limit})))
    elif c == "network":
        if a.body:
            out(call("GET", "/network/body?" + urllib.parse.urlencode({"id": a.body})))
        else:
            q = {"since": a.since, "limit": a.limit, "filter": a.filter}
            if a.failed:
                q["failed"] = "true"
            out(call("GET", "/network?" + urllib.parse.urlencode(q)))
    elif c == "web-tap":
        t = a.target
        if len(t) == 2 and all(s.replace(".", "", 1).isdigit() for s in t):
            payload = {"x": float(t[0]), "y": float(t[1])}
        else:
            payload = {"selector": " ".join(t), "scroll": not a.no_scroll}
        payload["hold"] = a.hold
        out(call("POST", "/tap", payload))
    elif c == "web-scroll":
        p = {"direction": a.direction, "duration": a.duration}
        if a.distance:
            p["distance"] = a.distance
        out(call("POST", "/drag", p))
    elif c == "web-drag":
        x1, y1, x2, y2 = a.coords
        out(call("POST", "/drag", {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration": a.duration, "hold_end": a.hold_end}))
    elif c == "web-type":
        out(call("POST", "/type", {"text": a.text, "selector": a.into, "enter": a.enter}))
    elif c == "key":
        out(call("POST", "/key", {"name": a.name, "mods": [m for m in a.mods.split(",") if m], "count": a.count}))
    elif c == "button":
        out(call("POST", "/button", {"name": a.name}))
    elif c == "calibrate":
        out(call("POST", "/calibrate", {"force": True}))
    elif c == "shot":
        p = {"kind": a.kind, "pad": a.pad}
        if a.kind == "element":
            if not a.selector:
                ap.error("shot element needs a SELECTOR")
            p["selector"] = a.selector
        if a.out:
            p["path"] = os.path.abspath(a.out)
        out(call("POST", "/shot", p))
    elif c == "diff":
        p = {"a": os.path.abspath(a.a), "b": os.path.abspath(a.b), "threshold": a.threshold}
        if a.out:
            p["out"] = os.path.abspath(a.out)
        out(call("POST", "/diff", p))
    elif c == "baseline":
        out(call("POST", "/baseline", {"action": a.action, "name": a.name, "kind": a.kind, "selector": a.selector,
                                       "tolerance_pct": a.tolerance}))
    elif c == "serve":
        if a.stop:
            out(call("POST", "/serve", {"action": "stop", "listen_port": a.port or a.target_port}))
        elif a.status or not a.target_port:
            out(call("POST", "/serve", {"action": "status"}))
        else:
            out(call("POST", "/serve", {"action": "start", "target_port": a.target_port, "listen_port": a.port,
                                        "allow": a.allow, "ttl_min": a.ttl, "rediscover": a.rediscover}))


if __name__ == "__main__":
    main()

"""The real processes, as an agent starts them, with no phone attached."""
import asyncio
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from glasswave import __version__, client, mcp, paths, setup

ROOT = Path(__file__).parents[1]


def cli(*a):
    return subprocess.run([sys.executable, "-m", "glasswave.cli", *a], capture_output=True, encoding="utf-8", timeout=90)


@pytest.fixture(scope="module", autouse=True)
def stop_daemon():
    yield
    cli("stop")


def test_mcp_starts_the_daemon():
    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", "glasswave.cli", "mcp"], env=dict(os.environ))
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            tools = {t.name for t in (await s.list_tools()).tools}
            assert {"phone_setup", "phone_see", "phone_tap", "phone_do", "safari_open", "safari_console"} <= tools
            res = await s.call_tool("phone_status", {})
            assert json.loads(res.content[0].text)["version"] == __version__
            assert client.running()  # in here: on Windows an agent may take the daemon with it when it closes
    asyncio.run(go())


def test_cli_status_then_stop():
    assert json.loads(cli("status").stdout)["api"].startswith("127.0.0.1:")
    assert json.loads(cli("stop").stdout) == {"stopping": True}


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_state_is_private():
    paths.token()
    assert paths.home().stat().st_mode & 0o777 == 0o700
    assert (paths.home() / "token").stat().st_mode & 0o777 == 0o600


def test_setup_says_who_does_what(monkeypatch):
    async def no_cable(steps):
        raise setup.Stop("cable", "human", "Plug it in")
    monkeypatch.setattr(setup, "_phone", no_cable)
    monkeypatch.setattr(client, "running", lambda: False)
    r = setup.run()
    assert r["ready"] is False and r["next"] == {"who": "human", "do": "Plug it in"}


def test_bad_plan_touches_nothing(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("the phone was touched")
    monkeypatch.setattr(mcp, "call", boom)
    with pytest.raises(ValueError, match="step 2: nothing was done"):
        asyncio.run(mcp.phone_do([{"open": "Notes"}, {"tpa": "New"}]))


def test_plan_stops_at_the_first_failure(monkeypatch):
    seen = []

    async def fake(method, path, payload=None, timeout=0):
        seen.append(path)
        if path == "/find":
            raise client.PhoneError("not on screen")
        return {"lines": []}
    monkeypatch.setattr(mcp, "call", fake)
    out = asyncio.run(mcp.phone_do([{"open": "Notes"}, {"wait": "New"}, {"at": [.5, .5]}]))
    assert json.loads(out[0])["stopped_at"] == 2 and seen == ["/launch", "/find", "/screen"]


def test_versions_agree():
    assert tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"] == __version__
    assert json.loads((ROOT / ".claude-plugin/plugin.json").read_text("utf-8"))["version"] == __version__

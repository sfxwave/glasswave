# GlassWave

**Asked to set this up or install it?** Follow [SETUP.md](SETUP.md). **Asked to use the phone?** Follow [skills/glasswave/SKILL.md](skills/glasswave/SKILL.md).

## Working on the code

- `daemon.py` owns the phone and serves an HTTP API on 127.0.0.1. `mcp.py` and `cli.py` are thin clients. `client.py` starts the daemon when needed.
- `screen.py` reads text with Tesseract. `setup.py` is the guided setup. `wifi_bridge.py` is the Safari bridge for Wi-Fi.
- Tests need no phone: `uv sync && uv run ruff check && uv run pytest -q`. Say so if you have not tried a change on a real iPhone.
- It must work on Linux, Windows and macOS. No shell commands in the package, and no POSIX-only calls without a check.
- The iPhone drops all of a computer's services when any one of its Wi-Fi heartbeat connections closes. Only `WifiAnchor` may open one.
- `pymobiledevice3` is pinned because the Wi-Fi support replaces two of its private functions.
- Keep the version the same in `pyproject.toml`, `__init__.py` and `.claude-plugin/plugin.json`. Plugin users get no update without a new one.

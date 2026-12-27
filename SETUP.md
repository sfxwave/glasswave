# Setting up glasswave

Written for the AI agent doing the setup. It works for people too. If a person asked you to set up this repository, do it with them:
run the commands yourself, and give them the phone steps one at a time.

**Needs:** an iPhone on iOS 27 or later, a USB data cable (for the first time), and a computer with Linux, Windows or macOS.
Tell the person before you start that it turns on Developer Mode, which restarts the phone once.

## 1. Install the command

It needs [uv](https://docs.astral.sh/uv/getting-started/installation/), which also brings the right Python.

```sh
uv tool install git+https://github.com/sfxwave/glasswave
glasswave --version
```

"Command not found"? Run `uv tool update-shell` and open a new terminal.

On Windows run this in Windows itself, not in WSL, which cannot see the USB port.

## 2. Connect the phone

```sh
glasswave setup
```

It checks one thing at a time and prints JSON. While `ready` is false, `next.do` is the next step and `next.who` says whose it is:

- `agent`: do it.
- `human`: explain it in plain words, wait until they say it is done.

Then run it again. A new phone usually takes these human steps: plug in, tap **Trust**, turn on **Developer Mode**, unlock.

When `ready` is true, offer what is in `optional`:

- **Tesseract** lets you tap by words instead of studying screenshots. Strongly recommended.
- **Web Inspector** turns on the `safari_*` tools.

## 3. Add it to the agent

**Claude Code**, with the skill that teaches Claude to use the phone well:

```sh
claude plugin marketplace add sfxwave/glasswave
claude plugin install glasswave@glasswave
```

Then start a new session, or run `/reload-plugins`.

**Any other MCP client:** a stdio server with the command `glasswave` and the argument `mcp`.

```json
{ "mcpServers": { "iphone": { "command": "glasswave", "args": ["mcp"] } } }
```

An app that does not find the command needs its full path: `which glasswave`, or `where glasswave` on Windows.

## 4. Prove it works

Ask first, because this moves the phone's screen. Then:

```sh
glasswave app Settings
glasswave see
```

Finish by telling the person three things: keep the phone unlocked while you work, `glasswave wifi on` lets them unplug the cable, and
how to undo it (below).

## Undo

```sh
glasswave stop
claude plugin uninstall glasswave@glasswave
uv tool uninstall glasswave
```

On the phone, turn off Settings > Privacy & Security > Developer Mode. To remove the pairing: Settings > General > Transfer or Reset
iPhone > Reset > Reset Location & Privacy.

Screenshots and state are in `~/.local/state/glasswave` (Linux), `~/Library/Application Support/glasswave` (macOS) or
`%LOCALAPPDATA%\glasswave` (Windows).

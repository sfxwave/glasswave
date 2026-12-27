<p align="center"><img src="https://raw.githubusercontent.com/sfxwave/glasswave/main/.claude-plugin/icon.png" width="112" alt=""></p>
<h1 align="center">GlassWave</h1>
<p align="center"><b>For when Siri isn't enough.</b><br>
Claude uses your real iPhone: any app, plus full dev tools for iOS Safari.<br>
No Mac. No Xcode. No Apple developer account. Nothing installed on the phone.</p>

<p align="center"><img src="https://raw.githubusercontent.com/sfxwave/glasswave/main/assets/fix-a-site.gif" width="840" alt="Claude taps a broken menu on a real iPhone, reads the error in Safari's console, fixes the script, reloads, and the menu opens"></p>
<p align="center"><img src="https://raw.githubusercontent.com/sfxwave/glasswave/main/assets/any-app.gif" width="840" alt="Claude opens Clock, starts the stopwatch, takes two laps and stops it"></p>
<p align="center"><sub>Real recordings on an iPhone 17 Pro over Wi-Fi, at normal speed. They show the tools; Claude's own thinking time comes on top.</sub></p>

## Set it up by asking

Paste this into Claude Code:

```text
Set up https://github.com/sfxwave/glasswave for me. Read SETUP.md and walk me through it.
```

Claude installs it, checks each requirement, and tells you what to tap on the phone. Then just ask:

> Open Settings and tell me which apps use the most battery.

> Find the coffee place I saved in Maps and add its opening hours to a note.

> The menu on my site is broken on iPhone. Find out why, fix it, and check it on my phone.

**You need** an iPhone on **iOS 27 or later**, a USB cable for the first time, and a computer with Linux, Windows or macOS.

<details>
<summary>Install by hand</summary>

With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed:

```sh
uv tool install git+https://github.com/sfxwave/glasswave
glasswave setup        # repeat until it says "ready": true
claude plugin marketplace add sfxwave/glasswave
claude plugin install glasswave@glasswave
```

Any other MCP client: command `glasswave`, argument `mcp`. More in [SETUP.md](https://github.com/sfxwave/glasswave/blob/main/SETUP.md).
</details>

## Why this one

Many iPhone agents need a Mac, Xcode, and a helper app that you sign and install on the phone. This one talks to the developer services
that iOS already has, so an ordinary Linux or Windows computer is enough.

- **Reads words, not just pictures.** The screen comes back as text with positions, read on your computer. Claude taps "Bluetooth", not
  a guess at a pixel, and asks for a screenshot only when it needs one.
- **Quick.** It notices when the screen stops moving instead of waiting a fixed time. A tap, the animation and reading the new screen
  take about 2 seconds together, and a Safari reload under half a second (iPhone 17 Pro, over Wi-Fi).
- **Whole tasks in one call.** Open, tap, wait, type and swipe go together in one `phone_do`, instead of a round trip per tap.
- **Real touch.** Taps, swipes and typing arrive as hardware input, so momentum, autocorrect and Safari's toolbar behave as they do for you.
- **Safari dev tools.** Console, network, DOM, CSS rules, safe areas, screenshots and visual diffs, from the real browser.
- **No cable after the first time.** `glasswave wifi on` works over your own Wi-Fi and turns itself off.
- **Stops when unsure.** If three places say "Delete", nothing is tapped until Claude picks one.

## Tools

| Any app | |
|---|---|
| `phone_setup` `phone_status` `phone_wifi` | connect, and find out what is wrong |
| `phone_see` | the words on screen, and a screenshot if asked |
| `phone_open_app` `phone_apps` | open and list apps |
| `phone_tap` `phone_swipe` `phone_type` `phone_key` `phone_button` | use it; most return the new screen |
| `phone_do` | several steps in one call |

| Web pages in iOS Safari | |
|---|---|
| `safari_serve` | let only your phone reach a dev server on your computer |
| `safari_open` `safari_reload` `safari_wait` | go to a page, in the agent's own tab |
| `safari_tap` `safari_scroll` `safari_drag` `safari_type` | real touch, by CSS selector |
| `safari_eval` `safari_query` `safari_style` `safari_rules` `safari_measure` | inspect |
| `safari_console` `safari_network` | what went wrong |
| `safari_shot` `safari_diff` `safari_baseline` | see it, and catch regressions |

You can also browse the tools and their checks on [Glama](https://glama.ai/mcp/servers/sfxwave/glasswave):

[![GlassWave on Glama](https://glama.ai/mcp/servers/sfxwave/glasswave/badges/score.svg)](https://glama.ai/mcp/servers/sfxwave/glasswave)

The same things work from a shell: `glasswave app Settings`, `glasswave tap General`, `glasswave see`.

## Safety and privacy

An agent with your phone can do what you can do. Watch it, and start small.

- The skill tells Claude to ask before it sends, buys, deletes or changes accounts, and never to type passwords. That is guidance to a
  model, not a lock. Keep Claude Code's permission prompts on for the `phone_*` tools.
- A message or web page can contain text written to trick an agent. Claude is told to treat it as data, but do not leave it alone with
  apps that hold money or anything you cannot undo.
- There is no account, server or tracking in this project. What the agent reads on the screen does go to the AI model you use.
- The service listens on your own computer only and needs a private token. The Safari bridge (port 9322) also listens only there but has
  no token, so other programs on your computer could use it while the phone is connected.
- Screenshots from the `safari_*` tools and `glasswave shot` are kept for up to 7 days in a private folder. Baselines stay until you delete them.
- Developer Mode lowers some of iOS's protections. Turn it off when you stop using this.

## What it cannot do

- Unlock the phone, use Face ID or enter your passcode. The phone has to stay unlocked.
- Touch the screen during a call: iOS refuses.
- Read text without [Tesseract](https://github.com/tesseract-ocr/tesseract). It is English by default; set `GLASSWAVE_LANG=eng+deu` for
  more. Some fancy text and all icons need a screenshot.
- Work on iOS 26 or earlier.

## Where it has been tested

| Computer | Status |
|---|---|
| Linux (Arch), iPhone 17 Pro, iOS 27.3 beta | works |
| Windows, macOS | built for them, not yet tried with a phone |

Tried it on something else? Please [open an issue](https://github.com/sfxwave/glasswave/issues) and say how it went.

## When something is wrong

Run `glasswave setup` again: it finds the first thing that is broken. Otherwise:

- **Timeouts:** the phone is locked. Setting Auto-Lock to Never while you use it helps.
- **After a restart of the phone:** run setup once with the cable in.
- **`safari_serve` does not load:** a firewall on your computer is blocking the port. Windows asks once; allow it on private networks.
- **Logs:** `daemon.log` and `cdp-bridge.log` in the state folder listed at the end of [SETUP.md](https://github.com/sfxwave/glasswave/blob/main/SETUP.md).

## Credits and licence

Built on [pymobiledevice3](https://github.com/doronz88/pymobiledevice3), which does the hard work of speaking to iOS.
[GPL-3.0-or-later](https://github.com/sfxwave/glasswave/blob/main/LICENSE). Not affiliated with Apple or Anthropic.

<!-- mcp-name: io.github.sfxwave/glasswave -->

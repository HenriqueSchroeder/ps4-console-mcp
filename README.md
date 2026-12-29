# ps4-console-mcp

Lets an AI agent see and drive a real PS4: it looks at the screen, presses buttons, reads the
kernel log and uploads pkgs. Made for testing homebrew, and good for anything you would
otherwise do with a controller in one hand and a terminal in the other.

![An agent opening the PS4 function bar and reading it](docs/demo.png)

It is an [MCP](https://modelcontextprotocol.io) server, so it works with Claude Code, Claude
Desktop, Cursor and any other MCP client.

## What you need

| | |
|---|---|
| Computer | Linux on the same network as the PS4, with [uv](https://docs.astral.sh/uv/getting-started/installation/) |
| PS4, for screen and buttons | Remote Play enabled |
| PS4, for logs, files and pkgs | [GoldHEN](https://github.com/GoldHEN/GoldHEN) loaded, with FTP and klog on |

## Install

**1. Install it.**

```sh
uv tool install git+https://github.com/HenriqueSchroeder/ps4-console-mcp
```

**2. Pair with the PS4** (once). On the console, open *Settings → Remote Play Connection
Settings*, enable Remote Play, choose *Add Device* and leave the PIN on the screen. Then:

```sh
ps4-console-mcp setup
```

It asks for the console's address and the PIN, and saves a screenshot to prove it works.

**3. Add it to your agent.** In Claude Code:

```sh
claude mcp add ps4 -- ps4-console-mcp mcp
```

<details>
<summary>Other clients (JSON)</summary>

```json
{
  "mcpServers": {
    "ps4": {
      "command": "ps4-console-mcp",
      "args": ["mcp"]
    }
  }
}
```

If the client does not find the command, give its full path: `which ps4-console-mcp`.
</details>

**4. Ask for something.**

> Open the settings on my PS4 and tell me the firmware version.

> Install build/myapp.pkg on the PS4, open it, and tell me why it crashes.

### Accounts

The default fits GoldHEN's offline accounts. For a user signed in to PSN, pass its account id in
base64: `setup --account-id ...`. That path has not been tested: reports are
welcome.

## Tools

| Tool | What it does |
|---|---|
| `status` | On, resting or unreachable; jailbreak active or not; which tools work now, and what to do about the rest |
| `wait_console` | Waits until it is on, resting, or the jailbreak is loaded |
| `screenshot` | The screen, or a region of it enlarged to read small text |
| `press` | Buttons, combos, holds and sticks; returns the new screen and how much changed |
| `wait_screen` | Waits for the screen to change or to settle |
| `release` | Ends the session and gives the console back to your controller |
| `rest_mode`, `wake` | Puts the console in rest mode, and wakes it |
| `klog`, `klog_mark`, `klog_wait` | Kernel log: read it, mark a point, wait for a line |
| `list_files`, `read_file` | Files under `/data`, like an app's log |
| `crash_report` | The last crashes: app, reason, registers and backtrace |
| `list_apps` | Title ids of what is installed |
| `push_pkg` | Uploads a pkg to `/data/pkg` |

Three prompts chain them: `diagnose`, `install_pkg` and `test_app`.

`press` takes a list of steps:

```text
"CROSS"   "DOWN*3"   "L1+R1"   "wait2"   "hold:PS:1.5"   "stick:left:0:-1:0.5"
```

### With and without the jailbreak

| | GoldHEN not loaded | GoldHEN loaded |
|---|---|---|
| Screen, buttons, `rest_mode`, `wake` | yes | yes |
| Opening homebrew | no | yes |
| `klog*`, `crash_report` | no | yes, with klog on |
| `list_files`, `read_file`, `list_apps`, `push_pkg` | no | yes, with FTP on |

The agent reads this from `status`, and can wait for you to load it with `wait_console`.

## Commands

```sh
ps4-console-mcp doctor         # what is reachable and what is not
ps4-console-mcp shot tv.jpg    # save a screenshot
ps4-console-mcp address        # find the console when its address changed
ps4-console-mcp wake           # wake it from rest mode
ps4-console-mcp stop           # stop the background daemon
uv tool upgrade ps4-console-mcp
```

## Good to know

- **Your controller disconnects from its profile while the agent plays.** That is how Remote Play
  works. The session ends when the agent calls `release`, or after 2 minutes idle.
- **On and off means rest mode.** `rest_mode` puts the console to sleep and `wake` brings it back,
  if *Stay Connected to the Internet* and *Enable Turning On PS4 from Network* are on in *Settings →
  Power Save Settings → Set Features Available in Rest Mode*. Waking takes 25 to 50 s. A console
  that is fully off can only be turned on by hand. Staying connected also lets the console download
  updates: to keep a firmware, first turn off *System Software Update Files* in *Settings → System →
  Automatic Downloads*.
- **To keep the jailbreak while resting**, turn on *Keep Application Suspended* in that same menu:
  GoldHEN, FTP and klog were back after waking. With it off, the console shuts down to rest and
  GoldHEN has to be loaded again. Tested on one console; yours may differ.
- **The agent can press anything you can**, including *Delete* and *Buy*. The server tells it to
  ask first, but that is an instruction, not a lock: keep your client's approval on for `press`,
  `rest_mode` and `push_pkg` until you trust it.
- **What is on the screen goes to your AI provider**: user names, messages, whatever is there.

More in [troubleshooting](docs/troubleshooting.md) and [how it works](docs/how-it-works.md).

## Credits

The Remote Play client in `src/ps4_console_mcp/remoteplay` is a rewrite, for PS4 only, based on
[pyremoteplay](https://github.com/ktnrg45/pyremoteplay) by ktnrg45, which in turn builds on the
protocol work of [Chiaki](https://git.sr.ht/~thestr4ng3r/chiaki).

Not affiliated with or endorsed by Sony Interactive Entertainment. PlayStation and PS4 are
trademarks of their owner.

[GPL-3.0-or-later](LICENSE)

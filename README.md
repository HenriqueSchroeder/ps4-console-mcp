# ps4-console-mcp

[![ci](https://github.com/HenriqueSchroeder/ps4-console-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/HenriqueSchroeder/ps4-console-mcp/actions/workflows/ci.yml)

Lets an AI agent see and drive a real PS4: it looks at the screen, presses buttons, reads the
kernel log, uploads pkgs and debugs your homebrew line by line. Made for testing homebrew, and good for anything you would
otherwise do with a controller in one hand and a terminal in the other.

![Asked whether the PS4 keeps the jailbreak in rest mode, the agent checks the status, walks through the settings and reads the answer on the screen](docs/demo.gif)

*Real calls to a real PS4, set to Portuguese: the agent reads the screen, so the language does not
matter. Waits were shortened; the clock and the profile picture were covered.*

It is an [MCP](https://modelcontextprotocol.io) server, so it works with Claude Code, Claude
Desktop, Cursor and any other MCP client.

## What you need

| For | You need |
|---|---|
| Computer | Linux, on the same network as the PS4, with [uv](https://docs.astral.sh/uv/getting-started/installation/) and git. macOS is untested; Windows is not supported |
| Screen and buttons | Remote Play enabled on the PS4 |
| Logs, files and pkgs | [GoldHEN](https://github.com/GoldHEN/GoldHEN) loaded on the PS4, with FTP and klog on |
| Debugging your homebrew | GoldHEN's BinLoader on, `gdb` on the computer, and the `.elf` of the installed build, made with `-g` |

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

It asks for the console's address (*Settings → Network → View Connection Status*) and the PIN, and
saves a screenshot to prove it works.

**3. Add it to your agent.** In Claude Code:

```sh
claude mcp add --scope user ps4 -- ps4-console-mcp mcp
```

Then open a new session; `/mcp` shows it connected. Without `--scope user` it is added only to the
current folder.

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

On any console:

> What is on my PS4 screen right now?

> Is my PS4 set to download system updates by itself?

> Put the PS4 to rest. / Wake it up.

With GoldHEN loaded:

> Open my app on the PS4, go through its menus and show me what it logs.

> Did anything crash on the PS4? Explain the report.

> Send build/myapp.pkg to the PS4 and install it.

> My app shows the wrong total on the PS4. Debug it with build/myapp.elf and find who writes to it.

### Accounts

The default fits GoldHEN's offline accounts. For a user signed in to PSN, pass its account id in
base64: `setup --account-id ...`. That path has not been tested.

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

To debug homebrew of your own ([how](#debugging)):

| Tool | What it does |
|---|---|
| `debug_load` | Loads the debugger on the console, once per boot |
| `debug_attach`, `debug_detach` | Starts on the open app, and lets it go |
| `debug_break`, `debug_watch` | Stops at a function or line, or when a variable changes |
| `debug_continue`, `debug_wait`, `debug_pause` | Runs, waits for the next stop, or asks for one |
| `debug_step` | One line: into, over or out |
| `debug_state`, `debug_print` | Call stack, threads, variables and expressions |

Three prompts chain them: `diagnose`, `install_pkg` and `test_app`.

`press` takes a list of steps:

```text
"CROSS"   "DOWN*3"   "L1+R1"   "wait2"   "hold:PS:1.5"   "stick:left:0:-1:0.5"
```

### With and without the jailbreak

| Works | GoldHEN not loaded | GoldHEN loaded |
|---|---|---|
| Screen, buttons, `rest_mode`, `wake` | yes | yes |
| Opening homebrew | no | yes |
| `klog*`, `crash_report` | no | yes, with klog on |
| `list_files`, `read_file`, `list_apps`, `push_pkg` | no | yes, with FTP on |
| `debug_*` | no | yes, with BinLoader on |

The agent reads this from `status`, and can wait for you to load it with `wait_console`.

## Debugging

The agent stops your app at a line, reads variables and the call stack, and catches a crash as it
happens. It uses [ps4debug-NG](https://github.com/Pharaoh2k/ps4debug-NG) on the console and `gdb`
on the computer.

- **Build with `-g`** and keep the `.elf` of each pkg: it has to be the one of the installed build.
- **Loading it opens port 744, without a password.** Until the console restarts, anyone on your
  network can control it. The agent is told to ask you first; do it only on a network you trust.
- **The console connects back** to TCP port 7550 of the computer. If a firewall blocks it, the
  error shows the rule to add; nothing changes your firewall for you.
- **The app freezes while stopped.** It is let go on `debug_detach`, after 2 minutes without a debug
  call, and when anything on the computer fails.
- It only reads: memory and registers are never changed.
- It can only pause where the app passes: `debug_attach` asks for a function that runs all the time.

## Commands

```sh
ps4-console-mcp doctor         # what is reachable and what is not
ps4-console-mcp shot tv.jpg    # save a screenshot
ps4-console-mcp address        # find the console when its address changed
ps4-console-mcp wake           # wake it from rest mode
ps4-console-mcp stop           # stop the background daemon
```

To update: `uv tool upgrade ps4-console-mcp`. To remove: `ps4-console-mcp stop`,
`claude mcp remove --scope user ps4`, `uv tool uninstall ps4-console-mcp`, and delete
`~/.cache/ps4-console-mcp` and `~/.config/ps4-console-mcp`, which holds the pairing keys.

## Turning it off and on

`rest_mode` puts the console to sleep and `wake` brings it back, in 25 to 50 s. A console that is
fully off can only be turned on by hand. In *Settings → Power Save Settings → Set Features Available
in Rest Mode*:

| Turn on | So that |
|---|---|
| *Stay Connected to the Internet* and *Enable Turning On PS4 from Network* | `wake` works |
| *Keep Application Suspended* | GoldHEN is still loaded after waking. Without it, resting shuts the console down and the jailbreak is lost |

Staying connected also lets the console download updates. To keep your firmware, first turn off
*System Software Update Files* in *Settings → System → Automatic Downloads*.

## Good to know

- **Your controller disconnects from its profile while the agent plays.** That is how Remote Play
  works. The session ends when the agent calls `release`, or after 2 minutes idle.
- **The agent can press anything you can**, including *Delete* and *Buy*. The server tells it to
  ask first, but that is an instruction, not a lock: keep your client's approval on for `press`,
  `rest_mode`, `push_pkg` and `debug_load` until you trust it.
- **What is on the screen goes to your AI provider**: user names, messages, whatever is there.

## What has been tested

| Where | What |
|---|---|
| On one real PS4, with and without GoldHEN loaded | Screen, buttons, stick, rest and wake, kernel log, files, uploading a pkg, opening an app |
| Only against a simulated console | Pairing with the PIN (the real one reused an older pairing), `crash_report` on a crash as it happens, the `debug_*` tools (the debugger itself was tried by hand on the real one) |
| Not yet | Installing a pkg to the end, PSN accounts, consoles that never had GoldHEN |

If you try one of these, or another firmware,
[tell us how it went](https://github.com/HenriqueSchroeder/ps4-console-mcp/issues).

More in [troubleshooting](docs/troubleshooting.md) and [how it works](docs/how-it-works.md).

## Credits

The Remote Play client in `src/ps4_console_mcp/remoteplay` is a rewrite, for PS4 only, based on
[pyremoteplay](https://github.com/ktnrg45/pyremoteplay) by ktnrg45, which in turn builds on the
protocol work of [Chiaki](https://git.sr.ht/~thestr4ng3r/chiaki).

Not affiliated with or endorsed by Sony Interactive Entertainment. PlayStation and PS4 are
trademarks of their owner.

[GPL-3.0-or-later](LICENSE)

# How it works

```text
agent ──stdio── ps4-console-mcp mcp ──unix socket── daemon ──┬─ Remote Play (TCP 9295, UDP 9296-9297)
                        │                                    ├─ klog (TCP 3232)
                        │                                    └─ gdb ── bridge ── ps4debug-NG (TCP 744, 7550)
                        └── FTP (TCP 2121): files and pkgs
```

- **One daemon per user.** The console accepts a single Remote Play session, so every agent goes
  through the same process, one command at a time. It starts when first needed, in its own
  systemd user unit where there is one, and leaves after 6 hours without calls.
- **Sessions on demand.** Opening takes 5 to 15 s; it closes after 2 minutes idle. If an agent
  gives up on a call, its queued input is dropped instead of being pressed later.
- **Nothing listens on the network**, except while `debug_attach` waits for the console to connect
  back, and then only the console is accepted. The socket is only accessible to your user.
- **Limits on purpose.** `push_pkg` sends only real pkg files, only to `/data/pkg`; reading is
  restricted to `/data`, because the rest of the disk holds accounts and licenses. `list_apps` looks
  outside it, in fixed folders, and returns only title ids.

## The Remote Play client

`src/ps4_console_mcp/remoteplay` is a small asyncio client for the PS4 protocol, with no
dependencies other than `cryptography` and `av` (FFmpeg).

| Module | Role |
|---|---|
| `register` | Pairing with the PIN |
| `session` | Control channel over TCP; ties everything together |
| `stream`, `takion`, `messages` | UDP stream: handshake, packets, protobuf messages |
| `crypto`, `keys` | Ciphers and key tables |
| `power` | Wake-up, and telling rest from on (UDP 987) |
| `video` | Joins the pieces of each frame and decodes them |

Compared with pyremoteplay 0.7.6, it retries lost handshake packets, handles control messages
split or joined by TCP, waits for the confirmation of rest mode, does not depend on network
discovery, and installs without a compiler. It leaves out audio, PS5 and forward error
correction: after a lost frame it asks the console for a clean one.

## The debugger

| Module | Role |
|---|---|
| `payload` | Downloads one known version of ps4debug-NG, checks its SHA-256 and sends it to BinLoader |
| `ps4debug` | Client of that payload |
| `gdbstub` | Bridge: speaks gdb's remote protocol on one side and the payload's on the other |
| `gdb` | Runs gdb and talks to it |
| `debugger` | The session: starting, asking, and never leaving the app frozen |

- **It compares before touching.** The code of the `.elf` has to be what is in the console's memory,
  or lines and variables would be wrong.
- **There is no real pause.** The payload cannot stop a running app, so a stop is a breakpoint on
  the function given to `debug_attach`.
- **It does not guess what a caller had in its registers.** Some compilers say that a variable is in a
  register that the called function may have reused, and gdb would show what is there now. In those
  frames the variable is `<unavailable>`.
- **gdb is kept on a leash.** It gets a private copy of the program, runs no scripts found in it, and
  has a memory limit and no usable shell. Text from the agent goes in as names and expressions, never as commands.
- **An app left stopped is let go later.** The open session is written to
  `~/.config/ps4-console-mcp/debug-session.json`; if the network or the computer goes down, the
  next daemon closes it as soon as the console answers.

## Tests

```sh
uv run pytest -n auto
```

No console needed. `tests/fake_console.py` implements the other side of the protocol, video
included, and was itself validated with pyremoteplay 0.7.6 as the client. `tests/fake_ps4debug.py`
does the same for the debugger, over a real Linux process, and a real `gdb` is the judge.
`tests/pyremoteplay_vectors.json` holds packets made by that library from synthetic keys, to
compare byte for byte.

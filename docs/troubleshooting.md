# Troubleshooting

Start with `ps4-console-mcp doctor`.

| Message | What to do |
|---|---|
| `ps4-console-mcp: command not found` | Run `uv tool update-shell` and open a new terminal. |
| `the console is not in pairing mode` | Keep *Add Device* open, with the PIN visible, while `setup` runs. The PIN expires after a few minutes. |
| `registration refused: wrong or expired PIN` | Leave the screen, open it again and use the new PIN. |
| `the account id does not match a user on the console` | The user is signed in to PSN: pass its own id with `--account-id`. |
| `another Remote Play client is connected` | The console takes one at a time. Close the other one; after a session ends it takes about 10 s to accept a new one. |
| `this PS4 user has a login passcode` | Remove the passcode, or pair with another user. |
| `no Remote Play on <address>` | The console is off or resting, its address changed, or Remote Play is disabled. `ps4-console-mcp address` finds it at a new address; `wake` wakes it. |
| `the console did not sign the user in` | The console is on but nobody chose a user, or chose another one. On the console, enter the user it was paired with. |
| `no FTP on <address>:2121` | Load GoldHEN and enable its FTP server. |
| `the console went silent` | It crashed, turned off or left the network. The next call opens a new session once it is back. |
| `the debugger is not loaded on the console` | It goes away when the console restarts: ask the agent for `debug_load`. |
| `GoldHEN's BinLoader did not take the debugger` | Enable BinLoader in GoldHEN's menu; if it is on, turn it off and on again. |
| `the console could not connect back to ...:7550` | A firewall on the computer: add the rule in the message. The console's address may change, and the rule with it. |
| `the open app was not built from this elf` | Install the pkg of the same build, or point to the `.elf` that was kept with the installed one. |
| `the app did not get to ...` | Pick a function that runs all the time, like the one that draws a frame. |
| klog is empty | Enable klog in GoldHEN. For `printf` output of apps, also enable its TTY redirect. |

The daemon's own log is in `journalctl --user -u ps4-console-mcp`, or in
`$XDG_RUNTIME_DIR/ps4-console-mcp/daemon.log` on systems without a systemd user session.

## Files

| Path | Contents |
|---|---|
| `~/.config/ps4-console-mcp/config.json` | Address of the console |
| `~/.config/ps4-console-mcp/debug-session.json` | Only while debugging: which app to let go if the session is cut |
| `~/.cache/ps4-console-mcp/` | The debugger downloaded from its release and, while debugging, a copy of the program |
| `~/.config/ps4-console-mcp/registration.json` | Pairing keys, mode 0600. Anyone with this file can control the console from your network. |

To undo a pairing, delete that folder and remove the device on the console, in *Settings → Remote
Play Connection Settings*.

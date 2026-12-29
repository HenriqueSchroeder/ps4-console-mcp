# Contributing

```sh
git clone https://github.com/HenriqueSchroeder/ps4-console-mcp && cd ps4-console-mcp
uv run pytest -n auto
uv run ruff check . && uv run ruff format --check .
```

To try your copy with an agent: `claude mcp add ps4 -- uv run --project "$PWD" ps4-console-mcp mcp`,
and `uv run ps4-console-mcp stop` after changing the daemon.

Most valuable right now: reports from other firmwares, PSN accounts and consoles without GoldHEN.
Before attaching logs or screenshots, check them for user names, addresses and keys, and never
attach `registration.json`.

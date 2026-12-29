# pyylmao-core

Core runtime package (`pyylmao`) for the modular Pybot IRC bot: IRC adapter,
command loader/installer, SQLite KV store, chat history archive, ACL engine,
scheduler, output routing, and optional KV web explorer.

## Installation

Until `fancyjson` and `ansi2irc` are published to a remote repository, install
them alongside `pyylmao-core` (for example from sibling checkouts or built
wheels):

```sh
python -m pip install ../fancyjson ../ansi2irc .
```

Or from built wheels:

```sh
uv pip install --find-links ../fancyjson/dist --find-links ../ansi2irc/dist dist/pyylmao_core-0.1.0-py3-none-any.whl
```

## Building a wheel

```sh
./scripts/build_wheel.sh
```

The built `.whl` file is written to `dist/` (or pass a custom output directory
as the first argument).

## Web Explorer Configuration

When `PYYLMAO_WEB=1` is enabled, the KV explorer listens on `PYYLMAO_WEB_PORT`
(default `8080`) and allows loopback and RFC1918/ULA private ranges by default.
To allow additional client IPs or CIDRs, set `PYYLMAO_WEB_ALLOWLIST` to a
comma-separated list of addresses or networks.

## License

`pyylmao-core` is distributed under the terms of the
[MIT](https://spdx.org/licenses/MIT.html) license.

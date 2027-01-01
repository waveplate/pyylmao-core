# pyylmao-core

To set up and run the IRC bot, start with the
[pyylmao bot repository](https://github.com/waveplate/pyylmao) and its deployment guide.

This repository provides the bot's core runtime package (`pyylmao`), including
the IRC adapter, command loader and installer, SQLite KV store, chat history
archive, ACL engine, scheduler, output routing, and optional KV web explorer.

## Installation

```sh
uv pip install https://github.com/waveplate/pyylmao-core/releases/download/v0.1.5/pyylmao_core-0.1.5-py3-none-any.whl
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

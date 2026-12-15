# hyperspace-harness-codex

A harness plugin for Hyperspace: it backs up the sessions (threads) of the
OpenAI Codex CLI, keeps their status, installs the Hyperspace plugin into
Codex, launches, wakes and attaches Codex sessions in the Codex daemon, and
restores, teleports and forks them. See "The Codex plugin" in
`docs/specs/2026-12-14-harness-plugins.md`.

It is released with the client tags. Install the client with the extra
`codex`, then install the plugin into Codex:

```sh
uv tool install 'hyperspace-client[codex] @ git+https://github.com/wlritchi/hyperspace@client-vX.Y.Z#subdirectory=client'
hyperspace harness install codex
```

From a checkout: `uv tool install './client[codex]'`.

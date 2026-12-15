# hyperspace-harness-codex

A harness plugin for Hyperspace: it backs up the sessions (threads) of the
OpenAI Codex CLI, keeps their status, installs the Hyperspace plugin into
Codex, and launches, wakes and attaches Codex sessions in the Codex daemon.
See "The Codex plugin" in `docs/specs/2026-12-14-harness-plugins.md`.

Install it next to the client, then install the plugin into Codex:

```
uv tool install hyperspace-client --with ./harnesses/codex
hyperspace harness install codex
```

The plugin does not restore, teleport or fork Codex sessions yet.

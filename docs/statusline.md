# Show the session status at the prompt

Install and configure the [client and hooks](deploy.md#3-set-up-a-workstation)
on the host that runs the harness. Include the `codex` extra for Codex. Check
that `hyperspace statusline --help` works there. Use the absolute path from
`command -v hyperspace` in the settings below if the harness has a shorter
`PATH` than your shell.

The footer is optional. The plugin installer does not edit your settings. Keep
a copy of your current settings. If you already use a provider, check how to
keep its fields before you select another one.

| Display           | Meaning                               | Color  |
| ----------------- | ------------------------------------- | ------ |
| `working`         | The agent works on a turn             | Blue   |
| `waiting:local`   | It waits for an event in this session | Blue   |
| `waiting:message` | It waits for an external message      | Blue   |
| `ready:asked`     | It needs input                        | Yellow |
| `ready:idle`      | It can take another prompt            | Green  |
| `done`            | The work is complete                  | Gray   |

A note takes up to 40 terminal columns. Add `--note-width 20` to a command for
a shorter note, or `--note-width 0` to hide it. The state comes first. The
footer shows the execution event, even if the session list also reports a
liveness problem.

When the server supplies a request summary, `working:asked 3 !1 B2` means that
the agent is working and there are three open requests. One needs urgent
attention and two block work. An urgent count makes the counts red. Requests
also change the display of `ready:idle` to `ready:asked`. They keep the wake
kind of a waiting session and the status of a done session. The footer cannot
answer a request.

## Codex CLI

In `$CODEX_HOME/config.toml` (usually `~/.codex/config.toml`), add a
user-level MCP server. A project registration cannot supply a trusted footer.

```toml
[mcp_servers.hyperspace_line]
command = "hyperspace"
args = ["statusline", "--harness", "codex"]
```

Restart Codex. Run `/statusline`, choose **Choose a status line provider**,
then select **Hyperspace**. Or merge these keys into your existing `[tui]`
table. Keep `status_line` if you already have a list of fields.

```toml
[tui]
status_line_provider = { server = "hyperspace_line", tool = "statusline" }
status_line = ["model-with-reasoning", "current-dir", "context-used", "thread-name"]
```

Example with a note from a waiting session:

```text
waiting:message · Model · project · 32% used · Waiting for CI
```

Codex 0.179.0 has `tui_extensions_statusline` on by default. It selects one
provider for the whole footer. It sends the displayed thread ID and snapshot
to a read-only MCP resource, including on a thread change. Codex reads it
about once a second while idle. Codex fits the result to one line. It does not
send the available width. A narrow window can hide the note.

The provider uses these fields in the order of `status_line`, when present:

- `model`, `model-with-reasoning`, `reasoning`, `provider`
- `current-dir` (last component), `thread-name`, `thread-id`
- `context-used`, `context-remaining`, `used-tokens`, `context-window-size`,
  `total-input-tokens`, `total-output-tokens`
- `estimated-thread-cost`, `thread-credits`, `five-hour-limit`, `weekly-limit`
- `permissions`, `approval-mode`, `profile`, `fast-mode`, `codex-version`

It skips other fields. For example, the snapshot does not give the Git branch
or changes, and the workspace can be remote. The provider does not run Git.
Use `status_line = []` for just the session status and note. To switch back,
select the built-in provider or restore your previous `status_line_provider`
and remove the added MCP server.

## Claude Code

If you use ccstatusline, keep it as the provider. Add a custom command widget
to a line or edit the command of an existing Hyperspace widget. Keep its ID,
position, separators and the other widgets. The command reads the original
Claude Code JSON on stdin. These are the widget settings:

```json
{
  "type": "custom-command",
  "commandPath": "hyperspace statusline --harness claude-code",
  "preserveColors": true,
  "timeout": 3000
}
```

For a standalone
[Claude Code status line](https://code.claude.com/docs/en/statusline), merge
this setting into `~/.claude/settings.json`:

```json
{
  "statusLine": {
    "type": "command",
    "command": "hyperspace statusline --harness claude-code",
    "refreshInterval": 5
  }
}
```

Claude Code 2.1.337 supplies `session_id` and runs the command on events. Set
`refreshInterval` on the provider to refresh during idle periods too. The
command uses `COLUMNS` when set. A widget can have less space than the whole
line. Use a shorter note if adjacent widgets need more space.

## Antigravity CLI (agy)

Merge this
[status line setting](https://antigravity.google/docs/cli/statusline/) into
`~/.gemini/antigravity-cli/settings.json`:

```json
{
  "statusLine": {
    "type": "command",
    "command": "hyperspace statusline --harness agy",
    "stack_with_default": true
  }
}
```

agy 1.6.1 can show the command below its own line. It sends `terminal_width`
and the active `conversation_id`. Before a conversation starts, the ID can be
empty. Updates depend on agy events. A change on another host can stay
invisible until the next event. This works inside a managed tmux pane without
a tmux status bar. To remove the command, restore the old setting.

## If the status is missing

The reader uses the displayed ID and harness for one session state read. It
never falls back to a parent session from the environment. It has no model
turn or approval step. It uses the hook credential policy without an unlock
prompt. It omits the segment for a missing or unknown status, an unavailable
credential, or a read that fails or takes more than 800 ms. A slow read cannot
supply a result to a different session.

Check `hyperspace status --session SESSION_ID --json` in a terminal. This
interactive command can unlock the keyring and fill the token cache. If you
use an environment variable for the server or token, make sure the provider
gets it. Codex filters the environment of MCP servers. Prefer the client
configuration file and credential store. Keep tokens out of provider settings.

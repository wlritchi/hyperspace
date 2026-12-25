# Hyperspace: harness plugins, and Codex as the proof

Status: draft. Date: 2026-12-14. This spec uses the terms of the
[main spec](2026-10-12-hyperspace.md), the
[status spec](2026-10-15-session-status.md), the
[wake spec](2026-10-28-wake.md), the [launch spec](2026-11-10-launch.md), the
[attach spec](2026-11-29-attach.md) and the
[agy sessions spec](2026-12-11-agy-sessions.md).

## Problem

The client knows two harnesses, `claude-code` and `agy`. The knowledge of each
harness is in many core modules, not only in its adapter:

- `cli.py` makes the adapter, the restorer and the driver of each harness by
  name (`_context`, `_restorer`, `_run_drivers`, `new_harnesses`, `_TAILS`,
  `current_harness`).
- `hooks.py` and `agy_hooks.py` are two copies of the hook handling, and
  `status.py` has two state machines, one for each harness.
- `launcher.py` is the Claude Code driver and also the module of the shared
  launcher code. `agy_driver.py` copies parts of it (the heartbeat, the tick).
- `attach.py` compares `row.harness` with `AGY` to select the attach command,
  the labels and the refusals.
- `config.py` has a fixed list `HARNESSES` and settings for each harness.
- `children.py`, `backfill.py`, `notices.py` and the session brief know only
  Claude Code.

Thus a new harness needs changes in the core. A person who runs Hyperspace
with a harness that this repository does not support cannot add it.

The server and the protocol do not have this problem. A harness name is an
opaque string that `validate_harness` checks for its form only.

## Goals

- A harness plugin is a Python distribution that registers a harness. When it
  is installed next to the client, the client backs up, shows, launches,
  wakes, attaches, restores, teleports and forks the sessions of that harness,
  to the level of the parts that the plugin gives.
- The core has no code for a specific harness. `claude-code` and `agy` become
  built-in plugins that register in the same way.
- Codex (the OpenAI Codex CLI) gets full support from a plugin, with no Codex
  code in the core. This proves the interface. The plugin can later ship in
  the client as a third built-in plugin, with no change to the core.
- No change to the behavior of `claude-code` and `agy` sessions, and no change
  to the server or the protocol.

## Non-goals

- Plugins in other languages. A plugin that forwards to a program in another
  language is possible, but this spec does not define a wire protocol for it.
- A stable interface for plugins outside this repository before the Codex
  plugin works. The interface has a version (see "The interface version"), and
  it can change between versions until then.
- Harnesses that write the files of a different harness (two flavors for one
  harness). The agy sessions spec keeps this for a later spec.
- Codex sessions of `codex exec`, of the IDE extensions and of the desktop
  app. Hyperspace backs them up if they are in the sessions directory, but it
  does not start them.

## Facts about Codex

The facts are for `codex-cli` 0.177.4. Probes on 2026-12-14 and 2026-12-15
checked each fact that has "(probe)". A fact with "(source)" comes from the
source code of that version; the manual checks of phase 4 (see the plan) check
them.

- **X-1.** Each thread has one rollout file,
  `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<local time>-<thread id>.jsonl`.
  `CODEX_HOME` is `~/.codex` by default. Thread ids are UUIDs. Each line is a
  JSON record `{timestamp, type, payload}`. The first record is
  `session_meta`, with `id`, `cwd`, `cli_version`, `source`, and for a
  subagent `parent_thread_id`. Codex only appends to a live file (probe).
- **X-2.** A background worker compresses a rollout that had no change for 7
  days to `.jsonl.zst`, and removes the `.jsonl`. An append to it makes the
  plain file again. No setting changes this.
- **X-3.** A revert of a thread starts a new file,
  `rollout-<time>-<thread id>_<rollout id>.jsonl`. The old file stays.
- **X-4.** New threads have `history_mode: paginated`. A fork is a new file
  with `forked_from_id` and
  `history_base {thread_id, end_byte_offset, end_ordinal_exclusive}`. It has
  no copy of the parent's records: it points into the parent's file (probe).
- **X-5.** `state_5.sqlite` (WAL mode) is an index. Its `threads` table has
  `rollout_path`, `title` (the first prompt) and `name`. A rename writes
  `name` and appends a line to `session_index.jsonl`. It does not write the
  rollout (probe).
- **X-6.** A rollout file copied into the sessions directory of a different
  `CODEX_HOME`, with no index row, resumes. Codex appends to the same file and
  keeps its bytes (probe).
- **X-7.** By default the TUI connects to a daemon, which runs the threads.
  There is one daemon for each `CODEX_HOME`. Its socket is
  `$CODEX_HOME/app-server-control/app-server-control.sock`, and the protocol
  is JSON-RPC over a WebSocket on that socket. `codex app-server daemon start`
  and `stop` control it. The daemon stays when no client is connected. The TUI
  does not use the daemon if it gets `--profile`, `-c` (other than feature
  flags), `--strict-config` or `--dangerously-bypass-hook-trust` (probe), or
  `--no-daemon`, `--remote`, `--cloud`, or `--oss` with a provider that is not
  built in (source).
- **X-8.** The daemon keeps the environment of the process that started it,
  and gives it to the agent's commands (probe).
- **X-9.** RPC `thread/start {cwd, ...}` gives a new thread id, and
  `turn/start {threadId, input}` starts a turn. The turn continues when the
  client disconnects (probe).
- **X-10.** `codex queue --thread <id> --message <text>` runs a turn at once
  in a thread that the daemon has loaded. With `--resume`, the daemon first
  loads a thread that it has not loaded. Without `--resume`, the message waits
  for the next load (probe).
- **X-11.** While the daemon has a thread loaded, it holds a `flock` on
  `$CODEX_HOME/thread-writer-locks/<id>.lock`. RPC `thread/read` gives the
  status `notLoaded`, `idle`, `active` or `systemError` (probe).
- **X-12.** The daemon unloads a thread when no client is connected to it and
  `thread_unload_delay_secs` (default 60) go by with no activity. Then it runs
  the `SessionEnd` hook. A graceful daemon stop lets a turn end first (probe).
- **X-13.** `codex resume -C <dir> <id>` connects the TUI to the thread, also
  during a turn. Without `-C`, from a directory that is not the thread's
  directory, it asks which directory to use. RPC `thread/resume {cwd}` changes
  the directory of the thread (probe).
- **X-14.** Ctrl+Z stops the TUI process with `kill(0, SIGTSTP)`. When the TUI
  is in a process group of its own, as `attach.run_attach` starts it, the
  group stops. A `SIGKILL` of that group does not stop the turn in the daemon
  (probe).
- **X-15.** The commands of the agent get `CODEX_THREAD_ID`,
  `CODEX_SESSION_ID` (the same id for a root thread), `CODEX_TOOL_CALL_ID` and
  `CODEX_HOME`. Their parent pid is 1 (probe).
- **X-16.** Hooks: `SessionStart` (`source`: `startup`, `resume`, `clear`,
  `compact` or `fork`), `UserPromptSubmit` (`prompt`, `turn_id`), `PreToolUse`
  and `PostToolUse` (`tool_name`), `PermissionRequest`, `Stop`, `SessionEnd`,
  `SubagentStart`, `SubagentStop`, `PreCompact` and `PostCompact`. Each
  payload has `session_id`, `transcript_path` and `cwd`. The daemon runs the
  hooks, also for a turn with no TUI (probe). A hook adds context with
  `hookSpecificOutput.additionalContext`. The question tool of the agent is
  `request_user_input`.
- **X-17.** Codex runs a hook only after the user trusts it. The trust is the
  hash of the hook, in `[hooks.state."<key>"] trusted_hash` of `config.toml`.
  RPC `hooks/list` with `cwds` gives the key and the current hash of each
  hook. The daemon reads the trust for a new thread without a restart. The
  current hash has two parts, `<declaration hash>/<content hash>`, and
  `config.toml` keeps them as `trusted_hash` and `trusted_content_hash`. The
  content hash includes the plugin manifest and the skills (source). A loaded
  thread can keep the old content hash. Its `hooks/list` with `threadId` can
  show a trusted hook because it checks only the declaration. When the hook
  runs, Codex also checks the plugin files and can report
  `plugin contents changed; hook approval required`. RPC `config/batchWrite`
  with `{"edits": [], "reloadUserConfig": true}` reloads the user config for
  all loaded threads without a file change (probe on 0.177.4 and 0.179.0).
- **X-18.** A Codex plugin is a directory with `.codex-plugin/plugin.json`,
  and it can have `hooks/hooks.json` and `skills/`.
- **X-19.** Codex installs a plugin only from a marketplace. A local
  marketplace is a directory with `.agents/plugins/marketplace.json`, whose
  entries have a `source` `{"source": "local", "path": "./<plugin>"}`.
  `codex plugin marketplace add <dir>` adds it, and does nothing if it has the
  same path. `codex plugin add <plugin>@<marketplace>` copies the plugin to
  `$CODEX_HOME/plugins/cache/<marketplace>/<plugin>/<version>/`, also if that
  version is installed. `codex plugin list --json --marketplace <name>` gives
  the installed version and whether it is enabled. The `name` in `plugin.json`
  must be the name of the marketplace entry. A hook command gets
  `${PLUGIN_ROOT}`, the installed plugin directory (source).
- **X-20.** Each hook payload has `hook_event_name`. `session_id` is the root
  thread of the session, and `transcript_path` is the rollout of the thread
  that runs the hook. A hook of a subagent thread also has `agent_id`, the
  subagent thread. In `SubagentStop`, `transcript_path` is the rollout of the
  parent, and `agent_transcript_path` is the rollout of the subagent. `Stop`
  does not run when the user interrupts a turn: `Interrupt` runs in its place.
  Codex limits the timeout of `Interrupt` and `SessionEnd` hooks to 3 seconds.
  Only `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse` and
  `SubagentStart` take `additionalContext`. A `UserPromptSubmit` hook blocks
  the prompt with `{"decision": "block", "reason": ...}` (source).
- **X-21.** A paginated rollout keeps the messages in `event_msg` records of
  type `item_completed`, with a `UserMessage` or an `AgentMessage` item. Older
  rollouts have `user_message` and `agent_message` records. A subagent has its
  parent also in `source.subagent.thread_spawn.parent_thread_id` (source).
- **X-22.** `codex app-server` with no daemon speaks the same JSON-RPC on
  stdin and stdout, one JSON object on each line. Each connection must send
  `initialize` and then the notification `initialized` before other requests
  (source).
- **X-23.** RPC `thread/start` loads the new thread, but Codex writes its
  rollout only at the first turn. The TUI `codex -C <dir>` also makes its
  thread at its start, and writes no rollout if it gets no message. Thread ids
  are UUIDs of version 7, which hold the time of the start.
  `codex resume <id>` fails for a thread with no rollout ("no rollout found").
  The `SessionStart` hook runs at the first turn: with `startup` for a new
  thread, and with `resume` after RPC `thread/resume` (probe).
- **X-24.** The control socket is a symlink to a socket in
  `/tmp/codex-daemon-<uid>/`. `codex app-server daemon start` prints a JSON
  line whose `status` is `started` (with the `pid`) or `alreadyRunning`, and
  exits 0. The daemon writes its pid to
  `$CODEX_HOME/app-server-daemon/daemon.pid` (JSON, key `pid`). The daemon
  process holds the writer locks of its threads (probe).
- **X-25.** The daemon takes the originator of all its threads (a header to
  the model provider, and a field of `session_meta`) from the first client
  whose `clientInfo.name` is not `codex_app_server_daemon` or `codex-backend`,
  for its whole life (probe, source). All threads of the daemon have
  `source: "vscode"`, also the threads of the TUI (probe). The session picker
  of `codex resume` shows the sources `cli` and `vscode` of the working
  directory, so it shows the threads of a launch (source).
- **X-26.** No RPC unloads a thread at once. `thread/unsubscribe` removes only
  the caller, and the delay of X-12 starts when the last client leaves and no
  turn runs. The `config` of `thread/start` can set `thread_unload_delay_secs`
  for one thread (source).
- **X-27.** `codex queue --thread <id> --message <text> --resume` returns at
  once and exits 0, also when the resume fails (it prints a warning). With no
  daemon it uses a server in its own process (probe, source).
- **X-28.** The `thread_id` of a `history_base` is a rollout id, not always a
  thread id. The rollout id of a rollout is the id after the `_` in its file
  name, else its thread id. Codex finds the base by that id in the file names
  in `sessions/` and `archived_sessions/` (the first match), or by the index.
  If the base is missing, the thread does not load ("missing source rollout").
  Codex reads the base only up to `end_byte_offset`, also a compressed one,
  and follows a chain of bases. A fork loads also after more bytes come after
  its base offset, for example a `thread_settings_applied` event (X-31) that a
  restore appends to the base (probe). Only `thread/fork` and `thread/revert`
  write a `history_base`: a subagent and a compaction do not (probe, source).
- **X-29.** A revert writes a new rollout with the same thread id, a new
  rollout id, and only a `session_meta` whose `history_base` points into the
  rollouts of the thread (or of its parent). The index then names the new
  rollout. RPC `thread/revert {threadId, beforeTurnId}` needs a loaded thread.
  A fork of a reverted thread points into the rollout of the revert. A file
  name that does not end with `.jsonl` or `.jsonl.zst` is not a rollout for
  Codex: Codex ignores it in each scan (probe, source).
- **X-30.** With no index row, Codex finds a thread by the thread id in the
  file names, and takes the newest: the latest time in the name, then the
  larger rollout id. It adds the index row from the file when it finds it. An
  index row whose file is missing makes the lookup fail for a paginated thread
  (source).
- **X-31.** RPC `thread/resume` with a different `cwd` writes the new settings
  to the rollout and to the index at once, also with no turn: an `event_msg`
  of the type `thread_settings_applied` with `thread_id` and
  `thread_settings.cwd`. Codex ignores such an event of a different thread.
  The TUI `codex resume <id>` takes the directory of the thread from the
  index, else from the `session_meta`, and asks no question if it is the
  current directory (probe, source).
- **X-32.** A rollout copied with a new thread id in its file name and its
  `session_meta` resumes as a thread of its own, also with a thread id of UUID
  version 4 and a rollout id of UUID version 5. A rollout copied to a
  different Codex home with its base resumes with the history of the base
  (probe).
- **X-33.** For a paginated thread, the index row is authoritative: Codex
  loads the rollout that the row names (`rollout_path`), also if a newer
  rollout of the thread is next to it, and it does not load the thread if that
  file is missing. It uses the file names (X-30) only if the thread has no
  row. A revert and an unarchive change the row with
  `UPDATE threads SET rollout_path = ? WHERE id = ? AND rollout_path = ?`, and
  the unarchive also sets `archived = 0` and `archived_at = NULL` (probe,
  source).
- **X-34.** RPC `thread/archive {threadId}` moves each rollout of the thread
  to `archived_sessions/<file name>`, with no directory of the date, and sets
  `archived = 1` and `archived_at` in the index. `thread/list` with
  `archived: false` does not show such a thread (probe).
- **X-35.** The subspace plugin for Codex gives each delivery (agent messages,
  PR events and callbacks) to a thread as a `turn/start` or a steer through
  the daemon. Codex runs `UserPromptSubmit` for it, with the delivery text in
  `prompt`, as for a prompt of the user. The first line of each such text
  starts with `subspace delivery: `, for example
  `subspace delivery: 1 item from the subspace server (agent messages, PR events, callbacks), not from the user.`
  When the plugin cannot give a turn (no daemon, or a failed send), the same
  text comes as `additionalContext` of the subspace plugin's own hooks, which
  is not a prompt (Codex 0.177.4, from the manual tests of the subspace
  plugin).

## Terms

- **Harness plugin.** A Python object that gives one harness to the client.
  Its entry point is in the group `hyperspace.harnesses`.
- **Part.** A group of operations of a harness plugin (see "Parts"). Only the
  first part is necessary.
- **Harness API.** The module `hyperspace_client.harness_api`: the protocols,
  the data types and the kits that a plugin can use. A plugin imports nothing
  else from `hyperspace_client`.
- **Kit.** Shared code in the harness API for a mechanism that more than one
  harness uses, for example the liveness from `/proc/locks`.

## The registry

At start, the client loads the entry points of the group
`hyperspace.harnesses`. Each entry point gives a `Harness` object. The name of
the entry point is the harness name, and it must be equal to `Harness.name`.

The client distribution registers its built-in plugins in the same group:

```toml
[project.entry-points."hyperspace.harnesses"]
claude-code = "hyperspace_client.builtin.claude_code:HARNESS"
agy = "hyperspace_client.builtin.agy:HARNESS"
```

Rules:

- The client loads an entry point only when it needs that harness. It loads
  all of them for commands that list harnesses (`launcher`, `attach`, `sync`),
  for commands that find the current session (see "The current session"), and
  for the child environment of a harness process (`session_vars`). A hook
  loads one.
- If two distributions register the same name, the client uses neither. It
  logs the two distributions. A built-in name does not win: the user must
  remove one.
- If an entry point fails to load, the client logs the error once for each
  command and continues without that harness.
- The client loads only installed distributions. It never loads code from the
  workspace, from the current directory or from the server.

The setting `harnesses` limits the drivers of a launcher, as today. Its value
can name any registered harness.

### The interface version

`harness_api.API_VERSION` is an integer. Each `Harness` gives `api_version`.
The client uses a plugin only if the two are equal. Until the Codex plugin has
full support, a change to the interface increments the version, and the
plugins in this repository change with it. After that, a change that is not
compatible increments it.

### Interface version 16

Version 6 is the interface of phase 6 (see "Phases"). In version 2, the
interface of phase 2, the `hooks` part translates hook payloads into the
events of "Hook events", and the core does the work of each event. In version
3, the interface of phase 3, the core also does the tick of the launcher, and
a driver gives the primitives of "Drivers". Version 4 adds `read` to the
adapter, for the compressed rollouts of Codex. Version 5 adds two kits for the
Codex driver, and a rule for the project of `attach --new`. Version 6 changes
the restorer and the adapter for the Codex restore and fork (see "Changes to
the adapter" and "Changes to the restorer"). Version 7 adds `other_copies` to
the restorer, for an older copy of a Codex thread at its own place. Version 8
adds the kits `locks_unavailable` and `ancestors`, and `holders` gets `pids`,
so that the agy and Codex drivers run on macOS. Version 9 adds the optional
`search` part (see the
[transcript search spec](2026-12-21-transcript-search.md)). Version 10 gives a
driver with no hooks a kit in `maintain`, and adds the optional `close` of the
driver part and `no_restore` (see the
[observed sessions spec](2026-12-16-observed-sessions.md)). Version 11 adds
`find_session` to `NewStart`, so that a new Codex thread gets its project
while the user is attached. Version 12 adds the function `follows` (see
"Drivers"). Version 13 adds `LivenessUnknown` (see "Changes to the restorer").
Version 14 adds the optional `trust` part (see the
[workspace trust spec](2026-12-24-workspace-trust.md)). Version 15 adds the
optional `statusline` part (see the [status line guide](../statusline.md)). It
gets a `StatusLine` for its harness. The plugin reads the displayed session ID
from the native input and writes the result in the format of the harness. The
kit does the bounded state read and formats the execution status. The other
parts wrap the code of the built-in harnesses, so that the phases change no
behavior.

Version 16 adds two optional fields for the
[prompt editor](2026-12-24-attach-prompt.md). The `models` mapping gives model
IDs by short name. The `prompt_aliases` tuple gives extra names for the
harness. Give the names without `@`. The editor stores the canonical harness
name and clears any model choice when the user selects a harness by name or
alias. Version 16 is different from the sections below in these points:

- `current_session(env)` gives `Current(session_id, variable, direct)`. The
  core checks the session id, and an error names `variable`. The optional
  `resolve_current(session_id, state)` changes the id to the session whose log
  the process writes: a background job of Claude Code can have its own id. The
  core opens the client state for it only if the selected harness has this
  function. Both built-in plugins give `direct = False`, so the order of "The
  current session" gives the result of today.
- `noun` is the name of the harness program in messages, for example
  `agy processes`. The default is `display_name`.
- `vocabulary`, the words of the brief (see "Integration"), is an attribute of
  the `Harness` object, not of the `integration` part. The hooks need it, and
  Claude Code has no `integration` part: the user installs its plugin.
- `attach_words`, an attribute of the `Harness` object, gives the words of
  `attach` for the harness (see "Drivers").
- The adapter (`files`) has three more methods. `read(file)` gives the bytes
  of a session file, or None if they are the bytes of the file on disk (see
  "Changes to the adapter"). `sync_workspace(session_id, recorded)` gives the
  workspace of a session if the harness keeps it (agy), else None, and then
  the rule of the main spec applies. `excerpt(log)` gives the end of the last
  reply of the agent, for the status write at the end of a turn.
- The restorer has `stub_reason`, the text of a stub refusal, and
  `source_tool_results(config_dir, workspace, session_id)`, the directory of
  the tool results that the arrival notice names.
- `depends_on` gives session ids of the same harness, not `SessionRef`s.
  `main_log(paths)` selects the main log from the session file paths of the
  session on the server; it does not use the metadata.
  `restore_target(session_id, workspace, main)` gets that path, because the
  file name of a Codex rollout is not known before the restore.
- A fork gives the plugin a `Fork` (the old and the new id, the main log, and
  the paths of the source). `fork_path(rel_path, fork)` gives the session file
  path in the fork, because a Codex rollout has the thread id in its name.
  `fork_log(rel_path, data, fork)` gives the content.
- `hooks` has `translate`, `render`, `extra` and `start_notice`, and two
  attributes, `resume_event` and `sync_cwd` (see "Hook events").
- `driver` gives `config_dir`, `unavailable()`, `direct_unavailable()` (why a
  direct launch cannot start on this host), `make(ctx, options)`, which makes
  a driver with the primitives of "Drivers", and
  `heartbeat(ctx, session_id, event)`, the heartbeat after the sync of a
  SessionStart or SessionEnd hook. The optional `close_job` is
  `launcher --close-job` of Claude Code. `DriverOptions` holds the options of
  each command.
- `integration` has `install(client, force)`, which gives a message for the
  user, and `check(client)` (see "Integration").
- `tail` has `log(paths)`, which selects the log to read from the paths of the
  session's logs on the server (in version 3 a fixed path; a Codex log has the
  thread id in its path), `prompts(data)` and `format_tail(data, turns)`.
- The harness API has the kits `plugin_version` and `cli_path` of "A kit
  installs a plugin directory", and `render_skills()`, the skills with the
  words of each registered harness, for a plugin that installs the skills into
  its harness.
- The harness API has the kit `start_refusal(driver, workspace, prompt)`: the
  refusal of the core tick for a start (launches on, the workspace, the
  process cap), for `start_new` of a driver. A plugin cannot import the core
  tick. It also has `session_vars()`: the variables that a harness process
  must not get (the session variables of all plugins, and the launch marker).
- The lock and process kits work on Linux and macOS.
  `holders(directory, suffix, locks, pids)` gives the files whose lock each
  pid holds; with `pids`, only these processes count. It raises `OSError` if
  it cannot read the locks: no `/proc/locks` file (on macOS, a failure of
  `lsof`), a lock directory that exists and cannot be read, or on macOS a lock
  check (`F_GETLK`) that fails. A lock directory or a lock file that does not
  exist has no lock. `locks_unavailable(locks)` gives why `holders` cannot
  work on this host, or None. `ancestors(pid)` gives the parent pids of a
  process, nearest first. `process_start` and `started_at` read `ps` on macOS.
  See "macOS" in the agy sessions spec.
- `start_new` can give a `NewStart` with a `live` that has no pid and no
  session, if the attach command itself starts the process (Codex). Then
  `NewStart.find_session(state)` gives the new session when the process has
  one, else None. While the user is attached, `attach` calls it every 2
  seconds in a thread of its own, with a state of that thread. When it gives a
  session, `attach` gives that session the project that the user selected, and
  sends it at once, because the sync of the first message can be done already.
  If no session is found before the attach ends, `attach` gives the project to
  the session of `settle`. While the search runs, the log records do not go to
  stderr, because the harness has the screen.
- `sync` has `before_sweep(ctx)`, which links the child sessions of Claude
  Code (see "Changes to the adapter"), and `after_sync(ctx, session)`, which
  ends a session that continued in a background job of Claude Code.
- `backfill` gives `select` and `run` of `hyperspace backfill-status`. Only
  Claude Code has it.
- `maintain(live, kit)` gets a `TickKit`: `status(event)` queues the status
  write of an event of the hook vocabulary, `end(session, note)` queues an
  automatic `done`, and `sync(session)` asks for a sync. After `maintain`, the
  core starts one checkpoint for each session of these calls (see "The tick
  kit" in the observed sessions spec).
- The driver part has `close`, None or a function that closes a session in the
  harness after a `done` write of `hyperspace done` or
  `hyperspace status done` (see "Close after done" in the observed sessions
  spec).
- `Harness` has `no_restore`: the refusal of restore, teleport and fork for a
  harness with no `restorer` part.

## Parts

A `Harness` object has these attributes and parts. The client checks which
parts a plugin gives, and refuses an operation that needs a missing part with
a message that names the harness and the part.

| Attribute or part | Necessary | What it gives                                                                          |
| ----------------- | --------- | -------------------------------------------------------------------------------------- |
| `name`            | yes       | The harness name of the protocol                                                       |
| `display_name`    | yes       | The name for persons, for example `Codex CLI`                                          |
| `settings`        | no        | The settings of the harness (see "Settings")                                           |
| `current_session` | no        | The session that runs this command, from the environment (see "The current session")   |
| `files`           | yes       | The `Adapter` of today, with the changes below                                         |
| `restorer`        | no        | The `Restorer` of today, with the changes below                                        |
| `hooks`           | no        | The translation of the harness's hook payloads into events, and of replies into output |
| `driver`          | no        | The primitives of the launcher and of attach (see "Drivers")                           |
| `integration`     | no        | The install of the harness-side plugin, and the words of the brief and the skills      |
| `tail`            | no        | The prompts and the format of `hyperspace tail`                                        |
| `trust`           | no        | The trust of a workspace (see the workspace trust spec)                                |

Each part is a factory that takes a `HarnessContext`: the client settings of
the harness, the state directory, and a logger. The core makes each part once
for each command.

### Changes to the adapter

- `read(file: LocalFile) -> bytes | None`. The bytes of a session file, if the
  file on disk is not the bytes of the log, for example a compressed file
  (X-2). None: the sync reads the file on disk in parts, as before. The sync
  asks once for each sync of a file, and only if the file changed.
- The parent of a child session is the metadata `links.parent`, as before. An
  adapter that finds the parent in the session's own files sets it in
  `update_metadata` (Codex). Claude Code finds the parent of a review from the
  edits of other sessions, so it keeps this work in `sync.before_sweep`. The
  user selected this on 2026-12-14, in place of a method `parent`.
- `depends_on(metadata) -> list[str]`. Other sessions of the harness whose
  files a restore of this session also needs, for example the parent of a
  Codex fork (X-4). Default: none. The user selected these rules on
  2026-12-15:
  - The restore restores them first, each with its own lease, if the host has
    no copy. If one fails, for example because a different host holds its
    lease, the restore of the session stops, and the message names the
    dependency. `--steal` and `--force` apply only to the session.
  - A teleport (send) refuses a session if a different session with a local
    copy depends on it, because a move aside of its files would break that
    session. The message names it: teleport it first.
  - After a lost lease, the sync does not move the copy aside while a
    different local session depends on it. It adds a notice that names that
    session.
- `session_brief` moves to the `integration` part.

### Changes to the restorer

- `transcript_rel` becomes `main_log(paths) -> str | None`, because the main
  log of a Codex thread changes at a revert (X-3), and its name has the thread
  id. `restore_target` gets the main log.
- `after_restore(session_id, workspace) -> None`. An action in the harness
  after the files are in place and the lease is held, for example a change of
  the directory of a Codex thread (X-13). Default: nothing. If it fails, the
  restore stays done, and the client logs a warning.
- The local metadata of a restored session is the metadata that a sync makes:
  `update_metadata` of the main log, and `session_metadata`. Thus `depends_on`
  of the local copy is correct before its first sync. Claude Code gives no
  `session_metadata`. For agy, its title, links and version are in the local
  record at the restore, not at the first sync. The user selected this on
  2026-12-15.
- A restore with `--force` moves each different local copy aside with
  `move_aside` of the adapter, not only its main log. For Claude Code this is
  the same rename, and agy has no such copy.
- `other_copies(session_id, target, paths) -> list[Path]`. The main logs of
  the local copies that a restore to `target` refuses with no `--force`, and
  moves aside with it. `paths` are the session file paths on the server. A
  local file at its restore path is not such a copy, because the restore
  compares it with the backup. It appends the missing bytes if the file is a
  prefix of the backup. It refuses a different file ("differs from the
  backup"). Claude Code, agy and the fake harness give each local copy at a
  different place than `target`. The user selected this on 2026-12-15.
- `fork_path(rel_path, fork) -> str`. The session file path of a file in the
  fork, because the name of a Codex rollout has the thread id (X-1).
  `fork_log` gets the same `Fork`.
- The text of a stub refusal (today "Claude Code background job") comes from
  the plugin.
- `is_running(session_id)` raises `LivenessUnknown`, a subclass of `OSError`,
  if the adapter cannot tell if a process on this host has the session loaded.
  For example, the lock kit cannot read the locks (see the kit `holders`). The
  core then does as for a running session: a teleport (send) and a restore
  refuse with the message, `restore --held` counts the session as failed, and
  after a lost lease the copy stays, with a notice that tells why. The
  `move_aside` of Codex and of agy refuses a loaded session with `OSError`,
  and refuses with `LivenessUnknown` if it cannot tell. After a lost lease, a
  refusal of `move_aside` also keeps the copy, with a notice. The Claude Code
  adapter does not use the lock kit. Where it cannot compare the start time of
  a process, it counts the process as live. The drivers of agy and Codex log
  the error and see no live session. The user selected this on 2026-12-22.

## Hook events

All hooks of all harnesses call one command:
`hyperspace hook --harness <name>`, with the payload on stdin. The payload
names its event, so the command has no event argument. The `--harness` default
stays `claude-code`, for the Claude Code plugin of today. `--notices` (the
synchronous hook of the Claude Code plugin) asks only for the pending notices.

The `hooks` part has these functions:

- `translate(payload, env, notices) -> list[HookEvent]`. It turns one payload
  into zero or more events of the vocabulary below. It can read the client
  state, but it does not write it.
- `render(event, reply) -> str`. It turns the reply of the core (`Reply`: text
  for the agent, or the reason to block the prompt) into the output that the
  harness reads.
- `extra(events, reply, payload, kit) -> Reply | None`. Work that the
  vocabulary does not have, for example the records of the turns of agy, for
  its idle stop, or the timer records of Claude Code. The core calls it after
  the work of the events, also after a block. `kit` gives the open client
  state and the start of a detached command.
- `start_notice(event, state, host) -> str | None`. The notice at a
  SessionStart about the place of the session, for example an arrival from a
  teleport (Claude Code).

And these attributes:

- `resume_event`: `SessionStart` if the harness runs a SessionStart with
  source `resume` at a resume. The core then checks the lease at each
  TurnStart, and the first after a resume blocks if the session lives
  elsewhere. `TurnStart` if the harness runs no SessionStart at a resume
  (agy). `translate` then sets `resumed` on the first turn of each process,
  and the core checks the lease there before other work, and does the start
  work of a SessionStart (the sweep, the launcher and the brief).
- `sync_cwd`: true if the sync takes the working directory of the hook for the
  workspace. False if the adapter finds it itself (`sync_workspace`).

The vocabulary:

| Event          | Fields                                     | Claude Code                                     | agy                             | Codex                                                     |
| -------------- | ------------------------------------------ | ----------------------------------------------- | ------------------------------- | --------------------------------------------------------- |
| `SessionStart` | `source` (`startup`, `resume`, `clear`, …) | `SessionStart`                                  | `SessionStart`                  | `SessionStart`                                            |
| `TurnStart`    | `by_user`, `prompt`, `resumed`             | `UserPromptSubmit`                              | first `PreInvocation` of a turn | `UserPromptSubmit`                                        |
| `Activity`     | `tool`                                     | `PreToolUse`                                    | `PreToolUse`                    | `PreToolUse`                                              |
| `AskStart`     | `kind` (`question`, `permission`)          | `PreToolUse` of AskUserQuestion, `Notification` | `PreToolUse` of `ask_question`  | `PreToolUse` of `request_user_input`, `PermissionRequest` |
| `AskEnd`       |                                            | `PostToolUse`, `PostToolUseFailure`             | `PostToolUse` after an ask      | `PostToolUse` after an ask                                |
| `TurnEnd`      | `pending` (background work remains)        | `Stop`                                          | `Stop`                          | `Stop`, `Interrupt`                                       |
| `Compact`      | `phase` (`pre`, `post`)                    | `PreCompact`, `PostCompact`                     |                                 | `PreCompact`, `PostCompact`                               |
| `ChildStart`   | `child_id`                                 |                                                 |                                 | `SubagentStart`                                           |
| `ChildEnd`     | `child_id`                                 | `SubagentStop`                                  |                                 | `SubagentStop`                                            |
| `SessionEnd`   | `reason`                                   | `SessionEnd`                                    |                                 | `SessionEnd`                                              |
| `Notices`      |                                            | `--notices`                                     | later `PreInvocation` of a turn | `PreToolUse`, after its other event                       |
| `Other`        |                                            | `Notification` that is not a permission prompt  |                                 |                                                           |

Each event also has `name` (the harness's own event, for the sync and the
log), the session, the working directory, `subagent` (true for an event of a
subagent in the session of its parent; such an event does not change the
status), `known` (false if the plugin does not know which session the process
writes: then the core writes no status and shows no status notice), and
`process` (the pid and start time of the harness process, if the plugin knows
it). A SessionStart can also have `launch`, the links of a launch that started
the session.

A permission prompt of Claude Code has no end event: the tool runs after the
answer. Thus each `PostToolUse` of Claude Code is an `AskEnd`, and the state
machine acts on it only after an ask.

The core does the work for each event in `hook_core.py`: the status write, the
sync and the checkpoint, the launch links, the project of the process, the
brief and the notices at `SessionStart`, the block of a prompt at `TurnStart`,
and the start of the sweep and of the launcher. The heartbeat stays in the
sync of the hook (`driver.heartbeat`). `Notices` only gives the pending
notices, and `Other` only starts a checkpoint. One state machine in
`status.py` (`transition`) does the status writes for all harnesses. The
translations of each plugin have their own tests.

`by_user` is false for a prompt that is a message, a task notification or a
wake. The plugin decides it from the payload. The core also sets it to false
for a prompt that starts with the wake prefix (`[hyperspace] `, the start of
each message that the launcher gives a session that it resumes), so that each
plugin gets this case with no work.

## The current session

`hyperspace status`, `done`, `launch` and other commands act on the current
session: the session whose agent runs the command. Today `cli.py` reads
`CLAUDE_CODE_SESSION_ID` and `ANTIGRAVITY_CONVERSATION_ID`.

Each plugin gives `current_session(env) -> Current | None`. `Current` has the
session id and `direct`: true if a variable shows that the harness started
this command itself, not only an ancestor of it. Codex sets
`CODEX_TOOL_CALL_ID` for each command (X-15), so its result is direct.

Because a daemon can give its environment to the agent's commands (X-8), more
than one plugin can find a session. The core selects:

1. the only direct result, if there is exactly one;
2. else, if there is one result, that result;
3. else, the result of the first harness in the order of today (`claude-code`,
   then `agy`), then other harnesses by name.

`--session` and `--harness` on the command always win.

The child environment of the launcher removes the session variables of all
plugins. Each plugin gives them in `session_vars`. This replaces
`config.SESSION_VARS`.

## Drivers

The core owns the tick of the launcher, and a driver gives primitives.

The core tick (`drivers.Ticker`) does, for each driver, in this sequence:

1. the heartbeat (one builder, `launch_common.send_heartbeat`), with the live
   sessions and the sessions that the driver did not close;
2. `maintain`, the work of the driver;
3. every 600 seconds, `check` of the `integration` part, if the plugin has
   one;
4. the idle stop: for each live session that is idle (`idle_since`), the stop
   time from its status on the server, then `stop`;
5. with `--resume-held`, the restore of held sessions, with a doubling wait
   after a failure;
6. the resume of sessions that need a process (wake spec), with the process
   cap and the rate limits of resumes;
7. with `--stay`, the pending launches, or the refusal of launches for a
   different host.

An API or OS error stops the tick of that driver, and the next tick tries
again. The log lines of the core tick start with `launcher: <harness>:`.

A launcher runs the tickers of its drivers in one loop (`drivers.Group`). It
holds the host lock of the `config_dir` of each driver. A launcher whose only
harness is the default harness takes its lock with no check. Other launchers
check each driver with `unavailable()` at the start and every 600 seconds, and
start a driver when it becomes available.

The primitives of a driver:

| Primitive                                         | What it does                                                                                                    |
| ------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| `live() -> dict[str, Live]`                       | The live sessions: the pid, `managed` (the driver started it), the `handle` (a job or a tmux session)           |
| `processes() -> int`                              | The number of processes of the harness on this host, for the cap                                                |
| `unclosed()`                                      | The sessions that the driver did not close, with the reason, for the heartbeat                                  |
| `maintain(live, kit)`                             | Other work of each tick that only this harness has, for example the job records of Claude Code                  |
| `idle_since(sid, live) -> float \| None`          | The time at which the process became idle, or None. The core applies the stop rule                              |
| `stop(sid, live)`                                 | Stop the process of a session and keep the session                                                              |
| `resume(sid, prompt, home) -> bool`               | Give the session a process, with an optional first prompt                                                       |
| `launch(item, workspace, launch_id) -> Started`   | Start a new session with the launch's prompt. Return the new session id                                         |
| `started(sid)`                                    | The work after the core saved the links of a new session                                                        |
| `local(state)`, `local_copies()`                  | For attach, in a thread (see below): the local processes, with stopped jobs, and the sessions with a local copy |
| `resume_attach(sid, home) -> Live \| str \| None` | For attach: resume with no prompt, and give the process or the reason                                           |
| `attach_argv(sid, live) -> AttachCommand`         | The command that connects this terminal to a live session, its label, and its directory                         |
| `start_new(workspace) -> NewStart`                | Start a new session with no prompt, for `attach --new`                                                          |
| `settle(live, sid, new) -> Settled`               | The cleanup after an attach, for example of a new session that got no message                                   |

`attach` reads the list in a thread, and calls `local` there. A SQLite
connection works only in the thread that opened it, so `local` uses its
`state` argument, not `ctx.state`. This is also true for the code that `local`
shares with `live`: if `live` reads the client state, put that code in a
function that takes the state as an argument, and give it `ctx.state` in
`live` and `state` in `local`. If `local` uses `ctx.state`, attach stops with
an error that names the harness. `follows(state, harness, sid, host)` gives
the lease check of a driver whose sessions run elsewhere (see the
[observed sessions spec](2026-12-16-observed-sessions.md)).

A driver also has the options of the command as attributes: `idle_stop` (0: no
idle stop), `stay`, `resume_held`, `launches`, `max_sessions`, `workspace`,
and the clocks. The core sets `plugin_active` from `check`.

Two kinds of driver use these primitives:

- **The harness keeps the sessions in the background.** Claude Code
  (`claude --bg` jobs) and Codex (the daemon, X-7). `attach_argv` is the
  harness's command (`claude attach <short>`, `codex resume -C <dir> <id>`).
- **Hyperspace keeps the sessions in tmux.** agy. The tmux code is a kit.

A third kind, a driver whose sessions run elsewhere and that has no hooks, is
in the [observed sessions spec](2026-12-16-observed-sessions.md).

`attach.py` uses only the primitives, `display_name`, `noun` and
`attach_words`. `attach_words` gives the local state of a session in the list
(`running`, `stopped`, `no_process`), the message for a process in a terminal
outside Hyperspace, the text for a new session that got no message,
`a_session`, `needs` (what this host needs to run the harness), and `moves`:
false if attach does not restore or move the sessions of the harness, as for
agy today. A harness with no `restorer` part gets the general refusal. The
messages of `attach` for Claude Code and agy do not change.

## Settings

Each plugin gives a list of settings: name, type, default and an optional
check. The settings of a harness are in the table `[harness.<name>]` of the
client config file, and in the variables `HYPERSPACE_<NAME>_<SETTING>`, with
`-` in the name as `_`.

The settings of today stay as aliases, so that no config file changes:
`claude_bin` and `launcher_claude_args` for `[harness.claude-code]`, and
`agy_bin`, `launcher_agy_args`, `agy_idle_stop_minutes` and `agy_plugin` for
`[harness.agy]`. If a file has both, the client uses the table and logs the
conflict.

## Integration

The `integration` part gives:

- `install(client, force) -> str` and `check(client) -> bool`.
  `hyperspace harness install <name>` runs `install`, and the core tick runs
  `check` every 600 seconds. `check` installs or updates the plugin for the
  client version `client`, if it is not None and the settings permit it, and
  tells if the plugin is active. `hyperspace agy-plugin install` stays as an
  alias.
- `vocabulary`: the words of the brief and of the skills for this harness. The
  core has one text of the brief and of each skill, with fields: `ask_tool`
  (`AskUserQuestion`, `ask_question`, `request_user_input`), `skill_verb`
  (`load`, `read`, …), `local_events` (where a local event comes from, for the
  wait hint: "this process (a cron, a Monitor, a background task)"), and
  optional extra lines (`brief_lines`, for example the `BypassSandbox` line of
  agy), and `skill_notes`, the notes of the harness in the skills, by key. In
  version 3 it is an attribute of the `Harness` object (see "Interface version
  3").

The core text of the brief is `hook_core.session_brief`. The skills of
Hyperspace (`followups`, `projects`, `session-overview`, `session-status`) are
templates in the core, `skills/<name>/SKILL.md.in`, and
`hyperspace_client.guidance` renders them. One copy of a skill serves all
harnesses of a host, so a skill names the words of all harnesses: its fields
are `ask_tools` ("AskUserQuestion in Claude Code, ask_question in agy"),
`harness_names`, `harness_choices` (the values of `--harness`), and
`note:<key>`, the note `<key>` of each harness (for example "In agy, run
`hyperspace` commands with `BypassSandbox: true` …"). The renderer wraps each
paragraph with a field at 78 columns, as prettier does.

The Claude Code plugin is files in this repository, so
`plugin/hyperspace/skills/` holds the skills rendered with the vocabulary of
the built-in plugins, and a test checks that the files are up to date. The agy
plugin links to them. The plugin of a different harness renders the skills at
its install, with the vocabulary of all registered plugins. The `done` command
of Claude Code and the `done` skill of agy are not templates: their forms are
different in the two harnesses.

A kit installs a plugin directory: it copies the files to the state directory,
writes `hooks/cli-path`, and gives a version from the client version and a
hash of the content. The agy install of today becomes this kit.

## The Codex plugin

The distribution `hyperspace-harness-codex` is in `harnesses/codex/` of this
repository, with its own `pyproject.toml`. It depends on `hyperspace-client`,
`websockets` (the RPC client), `zstandard` (the compressed rollouts) and
`tomlkit` (the trust write). It registers the harness `codex`. The name
`codex` is the harness name and the flavor name. It imports only
`hyperspace_client.harness_api` from the client, and a test checks this.

The automatic tests do not install it: they put its `src/` on the path and
register it with `registry.use`. They run a fake `codex` program, never the
real one.

### Release

The plugin is released with the client. It has no tag stream of its own:

- The client has the extra `codex`. Its source is the path
  `../harnesses/codex`, and the plugin's source for `hyperspace-client` is the
  path `../../client`. uv resolves the two from the same checkout:

  ```sh
  uv tool install 'hyperspace-client[codex] @ git+https://github.com/wlritchi/hyperspace@client-vX.Y.Z#subdirectory=client'
  ```

- A change in `harnesses/codex/` gives the next `client-v` tag, as a change in
  `client/` does. The plugin takes its version from the `client-v` tags, so
  the client and the plugin of one install have the same version.
- A client and a plugin of different commits do not install together. uv
  refuses the two URLs of `hyperspace-client` (measured with uv 0.13.10 on
  2026-12-15). So the interface versions of the two are always equal.
- A client with no extra does not install the plugin, `websockets` or
  `tomlkit`.
- Install with uv. Other installers, for example pip, ignore
  `[tool.uv.sources]`. They look for `hyperspace-harness-codex` and
  `hyperspace-protocol` on the package index, and this project did not
  register these names there.
- For the manual checks, install from the working tree:
  `uv tool install './client[codex]'`.

### Files

- The plugin finds sessions in `$CODEX_HOME/sessions/` and in
  `$CODEX_HOME/archived_sessions/`. A session is a thread. The session id is
  the thread id.
- Each rollout file of a thread is a log. Its session file path is
  `rollouts/<file name without .zst>`. `read` decompresses a `.jsonl.zst`
  file. The bytes are equal to the plain file, so the log stays append-only
  (X-2).
- After a revert the thread has two logs (X-3). The main log on this host is
  the log that the index gives in `rollout_path`, else the newest log in the
  order of Codex (X-30). `main_log(paths)` of the restorer gives the newest
  path from the server, because Codex resumes that one on a host with no index
  row.
- The commit boundary is the end of the last line that ends with `\n`. The
  activity count is the number of `response_item` and `event_msg` records.
- Metadata: the working directory from `session_meta`, the Codex version, the
  model from `turn_context`, and the title from the index: `name` if it is
  set, else `title` (X-5). The plugin reads the index, and it skips the title
  if the schema is not known. The plugin writes only the row of a restored
  thread (see "Restorer"). With no index row, the title is the first prompt of
  the rollout.
- `links.parent` in the metadata of a subagent thread is its parent thread
  (X-1, X-21). `links.forked_from` of a fork is `forked_from_id`.
- The metadata `bases` lists the other threads whose rollouts the rollouts of
  the thread point into (X-4, X-28), so that a host with no copy knows the
  dependencies before it downloads the files. The plugin finds the thread of
  each base from the file names on this host, because a base can be a rollout
  of a revert (X-29). `depends_on` gives `bases`.
- `is_stub`: a log with only `session_meta` and no `response_item`.

### Restorer

The adapter of the plugin is also its restorer, because the sync moves a copy
aside after a lost lease.

- The restore writes each log to `$CODEX_HOME/sessions/<date>/<file name>`,
  with the date from the file name. Codex finds the file by its name if the
  thread has no index row (X-6, X-30). If a compressed copy of a log is there
  and the plain file is not (X-2), the restore removes the compressed copy
  after the lease request succeeds if the backup starts with its bytes. Else
  it refuses, and with `--force` it moves the compressed copy aside.
- `find_transcripts` gives the main log by its plain name, also if only the
  compressed copy exists, because the restore writes the plain file there.
- `is_running`: a process holds the writer lock of the thread (X-11). If the
  locks cannot be read, it raises `LivenessUnknown`.
- A local copy of the thread in a different place, for example in
  `archived_sessions/` (X-34), makes the restore refuse, as for Claude Code.
  With `--force`, the core moves the copy aside with `move_aside`, so that all
  its rollouts go aside, and the restore writes the thread to `sessions/`. The
  user selected this on 2026-12-15.
- `other_copies` gives no copy if each local rollout of the thread is at the
  restore path of a rollout on the server. Such a copy can be older than the
  server: for example a copy that a lost lease kept for a dependent, after a
  revert on the other host. Its index row names the older rollout, not the
  restore target. The restore then needs no `--force`. It appends to each
  local rollout that is a prefix of the backup, and refuses a different one;
  with `--force` it moves only that rollout aside. A local rollout that the
  server does not have, or a rollout in a different place, makes the whole
  copy different. The user selected this on 2026-12-15.
- `after_restore` first makes the index row of the thread, if it has one, name
  the restored main log, and marks the thread not archived, with the
  conditional UPDATE of X-33. The restored main log is the newest local
  rollout, because the restore moved each other local copy aside. Without
  this, a host that had the thread before a teleport resumes the old rollout:
  for example after a revert on the other host, Codex resumes the history
  before the revert. The user selected this on 2026-12-15, in place of a
  refusal or a delete of the row. If the schema of the index is not known or
  the write fails, the restore stays done, with a warning.
- `after_restore` then: if the workspace differs from the `cwd` of the thread
  in its main log, the plugin starts the daemon and calls RPC
  `thread/resume {threadId, cwd}` (X-13). Codex writes the new directory at
  once (X-31), so the session picker and `codex resume <id>` in the workspace
  find the thread. The daemon then has the thread loaded until it unloads it
  (X-12). If the RPC fails, the restore stays done.
- `resume_argv`: `codex resume <args> <id>`, with `env CODEX_HOME=<home>` as
  for attach. The client runs it in the workspace.
- A Hyperspace fork renames each log with the new thread id (`fork_path`). A
  log of a revert also gets a new rollout id, made from the new thread id and
  the old rollout id, because Codex finds a base by its rollout id (X-28).
  `fork_log` changes the same ids in the `session_meta` of each log, the
  `history_base` included, and keeps all other bytes: the ids have the same
  length, so each `end_byte_offset` stays correct. Only the main log gets
  `forked_from_id`, because no other log points into it. The user selected
  this on 2026-12-15. A `history_base` into a different thread stays, and
  `fork_metadata` keeps `bases`, so that the restore of the fork brings that
  thread.
- `move_aside` renames each log of the thread and its compressed copy with the
  surrendered suffix, so that Codex does not find them (X-29). A thread that a
  process has loaded is running: the plugin refuses the move until the thread
  unloads. It also refuses the move if `is_running` cannot tell.
- `restores_children` is false. A subagent thread is a session of its own.

### Hooks

The plugin directory has `.codex-plugin/plugin.json`, a skills directory, and
`hooks/hooks.json` with a command for each event of X-16 and `Interrupt`
(X-20). Each command is `sh "${PLUGIN_ROOT}/hooks/codex-hook.sh"`, with no
argument: the payload names its event. The script runs
`hyperspace hook --harness codex` as `agy-hook.sh` does. It finds the CLI from
`HYPERSPACE_CLI`, the `PATH`, or the absolute path that the install wrote to
`cli-path` next to the script. It does not read files from the working
directory, which can be a repository that is not trusted. It always exits 0,
so that a failure of Hyperspace does not stop the agent.

`translate` uses the table in "Hook events". The session is the thread of
`transcript_path`, or of `agent_transcript_path` for `SubagentStop`. An event
with `agent_id` is an event of a subagent (X-20). It syncs the rollout of the
subagent thread, which is a session of its own, but it sets `subagent`, so it
changes no status. `PreToolUse` also gives `Notices`, so that the agent gets
the pending notices at its next tool call. `Interrupt` gives `TurnEnd`, as
`Stop` does.

`by_user` of a `TurnStart` is true, except for the prompts of a wake (the wake
prefix, which the core handles) and of a delivery of the subspace plugin: a
prompt that starts with `subspace delivery: ` (X-35). Thus a delivery does not
reopen a `done` session, and it is not a prompt of the user in the status. The
check uses the full marker, not only `subspace `, which a person can type.
`render` gives
`{"hookSpecificOutput": {"hookEventName": ..., "additionalContext": ...}}` for
context, only for the events that take it (X-20), and
`{"decision": "block", "reason": ...}` to block a prompt. For other events it
gives no output.

### Install and trust

`install` writes a local marketplace `hyperspace` to
`<state dir>/codex-plugin/`, with the plugin directory, the skills with the
words of each registered harness, and the path of the CLI. Then it runs
`codex plugin marketplace add` and `codex plugin add hyperspace@hyperspace`
(X-19). The plugin version is the client version and a hash of the plugin
files and the skills, so that a change of either installs again. If the
installed plugin has the same version, the install only checks the trust. If
the user disabled the plugin, the install changes nothing, except with
`hyperspace harness install codex`.

To trust the hooks, the install starts `codex app-server` on stdio (X-22), so
that it needs no daemon, and calls RPC `hooks/list`. For each hook of the
Hyperspace plugin that is not trusted, it writes
`[hooks.state."<key>"] trusted_hash` and `trusted_content_hash` to
`config.toml` (X-17). The user decided on 2026-12-14 that the install of the
plugin is the consent to its hooks, also after an update. The install changes
only the keys of the Hyperspace plugin's hooks. It writes the file with an
atomic rename, and it keeps all other content, comments and the file mode.

After it installs the plugin or changes the trust, the client asks the running
daemon of that Codex home to reload the user config (X-17). It uses the
control socket and does not start a daemon. If the reload fails, the client
logs a warning. The install stays in effect. To retry the reload, run
`hyperspace harness install codex`. This command installs the plugin again and
requests a reload even if the hashes are the same.

### Driver

The Codex driver is of the first kind: Codex keeps the sessions in the daemon.

- `unavailable`: `codex` is not on the `PATH`, or the kit
  `locks_unavailable()` gives a reason: no `/proc/locks` (on macOS, no
  `lsof`).
- `config_dir` is `$CODEX_HOME`.
- **The daemon.** Before an RPC, and before an attach, the driver runs
  `codex app-server daemon start` with the child environment of the launcher,
  so that the daemon does not get the variables of a session (X-8). If a
  daemon already runs (X-24), the driver reads the environment of the daemon:
  `/proc/<pid>/environ`, or on macOS the `KERN_PROCARGS2` sysctl. If it has
  the variables of `session_vars()`, the driver logs a warning once: the
  agent's commands in that daemon get them. `current_session` still selects
  Codex (its result is direct).
- **The RPC client.** On the daemon socket, the client name is
  `codex_app_server_daemon`, so that Hyperspace does not set the originator of
  the user's threads (X-25). The user selected this on 2026-12-15.
- `live`: the threads whose writer lock a process holds (X-11), with the kit
  `holders` of agy (on macOS, see "macOS" in the agy sessions spec). A thread
  of the daemon is managed, and the label for attach is `loaded`. A thread of
  a different process, for example a TUI with `--no-daemon`, runs in a
  terminal of the user, and attach does not connect to it.
- `processes`: the number of loaded threads, because one daemon runs all of
  them. The user selected this on 2026-12-15.
- `resume(sid, prompt, workspace)`: RPC
  `thread/resume {threadId, cwd, excludeTurns}` in the lease workspace if it
  is here, else in the recorded workspace or the directory of the rollout,
  then `turn/start` with the prompt (X-13, X-9). The driver then waits for the
  writer lock, with a 120-second limit. The rate limit of resumes is as for
  the built-in drivers. The user selected RPC in place of `codex queue` on
  2026-12-15: `codex queue` reports no failure of the resume, and it does not
  set the directory (X-27).
- `launch`: RPC `thread/start {cwd}`, then `thread/name/set` with the name of
  the launch, then `turn/start` with the prompt (X-9). The model goes to
  `thread/start`, and the effort to its `config` as `model_reasoning_effort`.
  The daemon runs the hooks of the first turn at once (X-23), and the core
  saves the launch links after `launch` returns. Thus the first sync can have
  no links. The next sync sends them, because each metadata upload has them.
- `start_new`: `start_refusal`, then the daemon start. `attach` runs
  `codex -C <workspace>`: the TUI makes the thread (X-23). The driver cannot
  make the thread first, because `codex resume` fails for a thread with no
  rollout.
- `settle` after `attach --new`: the new thread is the first thread with a
  rollout that did not exist at the start, with a thread id from after the
  start (X-23), the workspace as its `cwd`, no parent, and no launch link. If
  there is none, the TUI got no message: Codex wrote no rollout, and the
  daemon unloads the thread (X-12). `find_session` of the `NewStart` uses the
  same rule, so that the new thread gets its project soon after its first
  message (see "Interface version 16"). The settle alone is too late: a TUI
  can stay attached for days.
- `attach_argv`: `codex resume <args> -C <workspace> <sid>` for a thread, and
  `codex <args> -C <workspace>` for `attach --new`. If the Codex home of the
  settings is not the home of the environment, the command starts with
  `env CODEX_HOME=<home>`. Ctrl+Z goes back to the list, and the turn
  continues (X-14).
- `stop` does nothing and `idle_since` gives None: no RPC unloads a thread
  (X-26), and the daemon unloads idle threads itself (X-12).
- `heartbeat` does nothing: the launcher sends the heartbeat of the daemon's
  threads at each tick.
- Settings: `bin` (default `codex`), `args` (options of the TUI). The check
  refuses the options that make the TUI not use the daemon (X-7), `-C`,
  `--cd`, the options that select a session (`--last`, `--all`,
  `--include-non-interactive`), the subcommands `resume`, `fork` and `exec`,
  and `--`.

### Integration and current session

- `vocabulary`: `ask_tool` is `request_user_input`. The brief and the skills
  tell the agent to run each `hyperspace` command alone with default
  permissions first. An existing allow rule can then match. Outside a project,
  Codex can refuse an explicit request for escalation before it checks the
  rule. If the sandbox blocks access to the configuration, state or network
  and Codex permits escalation, the agent can retry with
  `sandbox_permissions: "require_escalated"`. For follow-ups, the agent writes
  the brief separately and uses `launch --brief-file PATH`. A heredoc or stdin
  redirect can prevent the rule from matching.
- `current_session` reads `CODEX_THREAD_ID`. It is direct if
  `CODEX_TOOL_CALL_ID` is set (X-15).
- `session_vars`: `CODEX_THREAD_ID`, `CODEX_SESSION_ID`, `CODEX_TOOL_CALL_ID`.
- Settings: `bin` (default `codex`), `home` (default `$CODEX_HOME`, else
  `~/.codex`), and `plugin` (default true: the launcher installs and updates
  the plugin).
- `tail` reads the newest rollout of the thread on the server.

## Proof of the boundary

- A test reads the imports of each core module. A core module must not import
  `hyperspace_client.builtin` or a plugin. Only the registry loads them.
- A test fails if a core module has the words `claude`, `agy`, `codex` or
  `antigravity` outside a list of allowed top-level definitions, each with its
  reason (the default harness and the order of "The current session"). The
  name of a document is permitted: a word with `spec` after it on the same
  line.
- A test harness plugin in `tests/` registers a fake harness with each part.
  The end-to-end tests run sync, status, launch, wake, attach and restore for
  it, with a fake program.
- The Codex plugin has its own tests with recorded rollouts and hook payloads,
  and a manual check list (see the plan).

## Security

- A plugin runs in the client process with the rights of the client. Its
  install is a decision of the user, as the install of the client is.
- The registry loads only installed distributions (see "The registry").
- The Codex install trusts only the hooks of the Hyperspace plugin, by their
  current hash. It does not trust other hooks.
- The Codex driver starts the daemon with no session variables. Before it
  connects, it checks that the user owns the socket, the symlink to it and
  their directories, and that other users cannot write to the socket and the
  directories (X-24). It connects to the socket that it checked, not through
  the symlink.
- The server does not change, and it does not parse the files of any harness.

## Compatibility

- The commands, their options and the config files of today do not change. The
  `--harness` choices come from the registry.
- `hyperspace agy-plugin install` is an alias of
  `hyperspace harness install agy`.
- An older client does not know the harness `codex`. It does not list Codex
  sessions in `attach` as attachable, as for agy today.

## Phases

Each phase is a separate change, and the behavior of today does not change
until phase 4.

1. The harness API, the registry, and the move of Claude Code and agy into
   `builtin/`, behind the parts. `cli.py` uses only the registry.
2. The hook vocabulary and one state machine.
3. The core tick and the driver primitives. `attach.py` uses only the
   primitives. Settings tables.
4. The Codex plugin: files, hooks, install and trust, current session.
5. The Codex driver: launch, wake, attach, `attach --new`.
6. Codex restore, teleport and fork.
7. The release of the Codex plugin with the client (see "Release").

## Open questions

- Subagents: does a Codex subagent run in the daemon as a thread with its own
  lock? Its hooks have the root thread in `session_id` and the subagent in
  `agent_id` (X-20), but no probe started a subagent.
- Does a thread of a different ChatGPT account resume (`account_scoped`)?
- Does a launch in a directory that Codex does not trust run its turn, or does
  it wait for an approval that no client sees? The probes used a trusted
  directory.

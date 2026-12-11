# Hyperspace: Antigravity CLI (agy) sessions

Status: accepted. Date: 2026-12-11. This spec uses the terms of the
[main spec](2026-10-12-hyperspace.md), the
[status spec](2026-10-15-session-status.md), the
[wake spec](2026-10-28-wake.md), the [launch spec](2026-11-10-launch.md), the
[launcher options spec](2026-12-02-launcher-options.md) and the
[attach spec](2026-11-29-attach.md).

## Problem

Hyperspace knows one agent program, Claude Code. The user also runs the
Antigravity CLI (`agy`). An agy session is not backed up, it is not in
`hyperspace ls` or `hyperspace attach`, and nothing resumes it when a message
arrives for it.

agy has no background mode. Each session is a TUI in the foreground, and each
TUI is one agy process. Thus the launcher cannot start agy as it starts
`claude --bg`. It must give each agy process a terminal that continues when no
person looks at it.

The client gives one name, `claude-code`, to two things: the program that runs
a session (the harness), and the format of its files (which the adapter
parses). A different program can later write files in the Claude Code format,
and then the two are not the same.

## Goals

- Record the format of a harness's files (its flavor) apart from the harness.
  A launcher knows how to run one or more harnesses.
- The launcher runs agy sessions as TUIs in a tmux server of its own, on
  workstations and on runners.
- A wake for an agy session resumes it in tmux, as a wake for a Claude Code
  session resumes it with `claude --bg`.
- `hyperspace launch` starts a new agy session on a host.
- `hyperspace attach` lists agy sessions and connects the terminal to one,
  also on a different host.
- Hyperspace backs up the agy transcript, so that `ls`, `tail`, leases and
  wakes work for agy sessions.
- A launcher turns off its agy support when the host does not have the tools
  that it needs.

## Non-goals

These are parts of the final state. Later specs give them (see "Later parts").

- Restore, teleport and fork of an agy session. This spec backs up only the
  JSONL transcript, and that is not sufficient to resume a conversation (see
  G-1).
- An agy plugin for Hyperspace: hooks that set the status, give the brief and
  the notices, and close `done` sessions.
- Idle stop of agy sessions.
- A choice of harness in `hyperspace attach --new`.

These are not parts of Hyperspace:

- The model provider login of agy (`antigravity-oauth-token`). It is host
  configuration, as the Claude Code login is.
- Message delivery into an agy session. The subspace agy plugin does it.
- The Antigravity desktop app, `agy acp`, `agy -p` and `--remote-agent`
  sessions.

## Facts about agy

Measured with agy 1.5.22 on 2026-12-11 (G-1 to G-8, G-10, G-11). G-9 comes
from the subspace spike with agy 1.5.28 on 2026-12-10. `<data>` is
`~/.gemini/antigravity-cli` (`ANTIGRAVITY_APP_DATA_DIR`).

- **G-1. Storage.** For each conversation id, agy keeps:
  - `<data>/conversations/<id>.db`: SQLite, with protobuf blobs in the tables
    `steps`, `trajectory_meta`, `gen_metadata` and others. This is the state
    that agy loads.
  - `<data>/brain/<id>/.system_generated/logs/transcript_full.jsonl`: one JSON
    object for each step, with `step_index`, `source`, `type`, `status`,
    `created_at`, `content`, `thinking`, `tool_calls`, `model`, token counts
    and `error`. It is the concatenation of the files in
    `logs/chunks/transcript_full/` (`00000000.jsonl`, … of about 100 KiB
    each). `transcript.jsonl` is the same log with long fields cut
    (`truncated_fields`).
  - `<data>/brain/<id>/.system_generated/steps/<n>/output.txt`, `scratch/` and
    `.user_uploaded/`.
- **G-2. The log grows at the end.** In a probe with two turns and an exit and
  resume between them, `transcript_full.jsonl` kept its inode and all its
  earlier bytes, and agy added steps only at the end. Each step had `status`
  `DONE` when it showed in the file. Not checked: a long turn, the rotation of
  a chunk, and `agy conversations compact`.
- **G-3. Resume.** `agy --conversation <id> -i <prompt>` continues the
  conversation under the same id, and runs the prompt as the first turn.
- **G-4. Presence.** An agy process holds an exclusive `flock` on
  `<data>/presence/<id>.lock` for the conversation that it has open. The file
  stays after the process exits. `agy conversations list` shows `active` for a
  conversation whose lock a process holds.
- **G-5. The process in tmux.** When the command of a tmux session is an agy
  command, the pane pid is the pid of agy. Thus the id of the conversation of
  a pane is the presence file whose inode has a `FLOCK` of the pane pid in
  `/proc/locks`.
- **G-6. Environment.** The shells of the agent's `run_command` get
  `ANTIGRAVITY_CONVERSATION_ID`, `ANTIGRAVITY_APP_DATA_DIR` and the
  environment of the agy process (for example `TMUX_PANE`).
- **G-7. Trust.** agy shows a prompt before the first turn in a directory that
  is not in `trustedWorkspaces` of `<data>/settings.json`. A choice of "Yes"
  adds the directory.
- **G-8. Metadata.** `<data>/cache/conversation_metadata.json` gives each
  conversation's `Title`, `WorkspaceURIs` (`file://` URIs, can be `null`),
  `UpdatedAt` and `NumSteps`.
- **G-9. Two writers.** If a second agy process opens a conversation that a
  first process has open, both write it.
- **G-10. tmux configuration.** `tmux -L <name>` starts a separate server, but
  it reads `~/.tmux.conf`. In the probe, a session restore plugin in that file
  started the user's saved shells in the new server. A plugin that saves the
  sessions of a server can also write over the user's saved state.
- **G-11. Exit.** `/quit` ends agy. A tmux session whose only pane exits ends.

## Harness and flavor

- **Harness.** The program that runs a session. The harness makes the session
  id, so the session key is `(account, harness, session id)`, as in the main
  spec. Each value of `harness` in the protocol names a harness: the session
  routes, the wake route (a wake resumes the session in its harness), the
  launch routes (a launch starts a harness), and the heartbeat entries.
  Harnesses: `claude-code` and `agy`.
- **Flavor.** The format of the files of a harness. Only the client uses it:
  it selects the adapter that parses the files (metadata, activity, `tail`,
  the id changes of a fork, the file layout of a restore). The server never
  parses files, so the flavor is not in the protocol. Flavors: `claude-code`
  (of the harness `claude-code`) and `agy` (of the harness `agy`).

A harness can write more than one flavor, and two harnesses can write the same
flavor. For example, a harness that gives its sessions to other harnesses can
have the flavors of each of them. Today `claude-code` and `agy` each write one
flavor, so the client gets the adapter of a session from its harness. A
harness with more than one flavor needs a record of the flavor of each
session; the spec that adds such a harness gives it.

If a later harness writes files of the `claude-code` flavor, a move of a
session to that harness changes its key. A later spec handles this, if such a
harness comes.

## Harness drivers in the launcher

The launcher has a driver for each harness. A driver:

- tells if the host can run the harness (its availability),
- gives its config directory (the launcher lock and the heartbeat source),
- lists the live sessions of its harness on this host,
- resumes a session with an optional first prompt,
- starts a launch,
- gives the attach command for a session.

The code of Claude Code in `launcher.py` becomes the `claude-code` driver. Its
behavior does not change.

### Availability

| Driver        | Needs                                                    |
| ------------- | -------------------------------------------------------- |
| `claude-code` | `claude` on the `PATH` (today's behavior)                |
| `agy`         | `agy` and `tmux` on the `PATH`, and a `/proc/locks` file |

The launcher checks the needs at its start and every 10 minutes. A driver that
is not available sends no heartbeat, and the launcher logs this once. When it
becomes available, it starts at the next check.

A new client setting `harnesses` (a list of names) limits the drivers that the
launcher can use. The default is all drivers. A host where agy is installed,
but where the user does not want Hyperspace to run it, sets
`harnesses = ["claude-code"]`.

### Locks and sources

The lock stays one launcher for each host and harness config directory. One
launcher process holds a lock for each of its drivers, and sends one heartbeat
for each driver, with that driver's source (the sha256 prefix of its config
directory, as today). The config directory of the `agy` driver is `<data>`.

- A launcher with `--stay` runs each available driver.
- The launcher that a Claude Code SessionStart hook starts runs only the
  `claude-code` driver, as today.
- A new option `--harness <name>` (repeatable) limits the drivers of one
  launcher.

On a runner, `<data>` must be on the persistent volume. This spec gives no
restore of agy sessions. Thus, if `<data>` does not persist, a runner loses
its agy conversations when the pod restarts.

### The `harnesses` heartbeat field

A heartbeat gets an optional field `harnesses`: the harnesses that the
launcher of this source can start. The server keeps it with the source's
heartbeat. If it is absent (an older client), the value is `["claude-code"]`.
A new capability `heartbeat-harnesses` tells the client that the server uses
the field.

The server uses it for the verdicts:

- A wake gives `waking` only if a source of the lease host acts on wakes and
  its `harnesses` has the harness of the session. Else `queued`. Today any
  source that acts on wakes gives `waking`, also for a harness that it cannot
  start.
- A launch gives `starting` only if a source of the host acts on launches and
  its `harnesses` has the harness of the launch. Else `queued`.
- A launcher lists pending launches and wakes only for the harnesses of its
  drivers (the `harness=` filter of the lists).

## The agy adapter

The adapter of the flavor `agy` is in
`client/src/hyperspace_client/adapters/`. The server does not read agy
content.

- **Sessions.** Each directory `<data>/brain/<id>/` that has
  `.system_generated/logs/transcript_full.jsonl`. The session id is the
  conversation id. It is also the subspace session id of an agy session (the
  root conversation id of the subspace agy spec).
- **Files.** One log, `transcript_full.jsonl`, from that path. Its records end
  with a newline. The `.db`, `transcript.jsonl` (a copy with cut fields) and
  the other files of `brain/<id>/` are not backed up in this spec.
- **Activity.** One for each step record.
- **Metadata.**
  - Workspace: the first `file://` URI in `WorkspaceURIs` (G-8). If there is
    none, the directory where the driver started agy. If there is none, the
    session has no workspace, and `attach` cannot resume it.
  - Title: `Title` (G-8).
  - First and last timestamps: `created_at` of the first and last step.
  - Harness version: the output of `agy --version`, which the driver reads
    once at its start.
- **Tail.** `hyperspace tail` shows the `content` of `USER_INPUT` steps and of
  `PLANNER_RESPONSE` steps.
- **When it syncs.** This spec gives agy no hooks. Thus the `agy` driver syncs
  the agy sessions whose log changed (size or mtime) at each launcher tick,
  and once more when an agy process of the driver exits. `hyperspace sync`
  also syncs them.

The sync engine and the server need no change. The first append from a host
takes the lease, as for Claude Code. A rewrite of the log (G-2 does not
exclude it) gives a `rewrite` generation, as for Claude Code.

The implementation must check two things before it relies on them:

- How agy stores the conversations of subagents (the `parent_references`
  table, `has_subtrajectory`). A conversation with a parent is a child session
  ("Child sessions" in the main spec). If no reliable link exists, the adapter
  skips conversations that `conversation_metadata.json` marks `Internal`.
- That chunk rotation and `agy conversations compact` keep the bytes of
  `transcript_full.jsonl`. If they do not, the adapter backs up the chunk
  files as logs instead.

## The agy driver

### The tmux server

The driver runs each agy process in a tmux server of its own:
`tmux -L hyperspace -f <config>`. It never reads the user's `~/.tmux.conf`
(G-10). `<config>` is `$XDG_CONFIG_HOME/hyperspace/tmux.conf` if that file
exists. Else it is a file that the client writes to its state directory, with
these settings:

- `bind -n C-z detach-client`: Ctrl+Z goes back to the attach list, as it does
  from `claude attach` (attach spec, A-2).
- `set -g status off`.

Each agy process has a tmux session with one pane. The session name is
`agy-<id>`, or `launch-<launch id>` until the driver knows the id of a launch.
The command of the pane is the agy argv, with no shell. Thus the pane pid is
the agy pid (G-5).

The environment of each agy process is the child environment of the launcher
(without the session variables, as for Claude Code), plus:

- `SUBSPACE_AGY_TMUX_NUDGE=1`, for the tmux fallback of the subspace agy
  plugin.
- For a launch, the launch variables that Claude Code gets.

The launcher sets them with `new-session -e`, because the tmux server keeps
the environment of the client that started it.

### Liveness

A conversation is live on this host if a process holds the `flock` on its
presence file (G-4). The driver reads `/proc/locks`, and finds the presence
files by inode. It never takes the lock itself, because a lock test can make a
start of agy fail at the same time.

For each live conversation, the driver also records if its pid is a pane pid
of the Hyperspace tmux server (a managed process) or not (a process in a
terminal of the user). The heartbeat of the driver's source gives all live
conversations.

### Resume for a wake

The rule of "When a held session needs a process" (wake spec) does not change.
It uses the liveness of the driver: a conversation that is live on this host
has a process.

To resume a conversation, the driver:

1. Reads `/proc/locks` again. If a process holds the presence lock, it does
   not start agy (G-9).
2. If a tmux session `agy-<id>` exists, it does not start a second one. It
   logs that the session exists with no presence lock (for example, agy shows
   the trust prompt).
3. Runs
   `tmux -L hyperspace new-session -d -s agy-<id> -c <workspace> -e … -- agy <agy options> --conversation <id> -i <prompt>`.
   The prompt is the status message and the wake suffix of the wake spec, as
   for Claude Code (G-3). With no prompt (a resume from `attach`), there is no
   `-i`.
4. Waits for the pane pid to hold the presence lock of `<id>`. If the pane
   exits, if the pid holds the lock of a different id, or if 120 seconds go
   by, the resume failed. The driver stops the tmux session, logs the last
   lines of the pane, and handles the failure as a failed start of Claude
   Code. A resume from `attach` does not wait: the user sees the pane at once,
   and can answer a prompt of agy (for example the trust prompt, G-7).

`<agy options>` comes from a new client setting `launcher_agy_args`
(`HYPERSPACE_LAUNCHER_AGY_ARGS`), as `launcher_claude_args` gives the options
of Claude Code.

### Launch

`hyperspace launch` gets the option `--harness <name>` (default
`claude-code`). The request goes to `POST /v1/launch/<harness>`.

The driver starts the launch in a tmux session `launch-<launch id>`, in the
launch's workspace, with
`agy <agy options> [--model …] [--effort …] -i <prompt>`. The launch name has
no agy option. The driver then waits, as in step 4 above, for the pane pid to
hold a presence lock. The inode of that lock gives the new conversation id
(G-5). The driver renames the tmux session to `agy-<id>`, syncs the new
session, and links the launch to it. The link sets the origin, as for Claude
Code.

A launch has no person at the terminal. If the pane shows the trust prompt
(G-7), the driver does not answer it: trust is the user's decision. It stops
the tmux session and fails the launch with the reason
`agy does not trust <workspace>; run agy there once and choose Yes`.

### Process count

The process cap of the launcher counts the processes of each driver
separately.

### End of a process

An agy process ends when the user or the agent quits it (G-11). This spec
gives no idle stop and no close of `done` agy sessions: without hooks, the
driver cannot tell an idle TUI from a TUI where a person types. The agy plugin
(see "Later parts") adds them.

## Status of an agy session

The status of an agy session changes when:

- the agent runs `hyperspace status` or `hyperspace done`. The CLI finds the
  current session from `ANTIGRAVITY_CONVERSATION_ID` (G-6), with the harness
  `agy`, when `CLAUDE_CODE_SESSION_ID` is absent;
- a person runs them for the session;
- a wake reopens a `done` session, as for Claude Code.

Hyperspace's agent skills and the automatic changes (`working`, `ready` with
reason `idle` or `asked`) need the agy plugin (see "Later parts").

## Attach

The list shows the harness of each session. Enter on an agy session of this
host:

- **Managed and live.** `tmux -L hyperspace attach -t agy-<id>`. The attach
  command runs with no `TMUX` variable, so that tmux attaches also when the
  list runs in the user's own tmux. Ctrl+Z (or the tmux detach key) goes back
  to the list, and agy continues.
- **Live in a terminal of the user.** The list tells the user that the session
  runs in a terminal outside Hyperspace, and gives its pid. Attach cannot
  connect to it, as for a Claude Code session in a terminal.
- **Not live.** The driver resumes the session with no prompt, then attaches.

Remote attach does not change: it runs `hyperspace attach --no-remote <sid>`
on the other host, and that host's client finds the harness of the session.

## The wake contract with subspace

The subspace agy plugin spec ("Wake") expects these. This spec agrees:

- The wake arrives at `POST /v1/wake/agy`. `session` is the root conversation
  id. The server ignores the `harness` field of the body, as it ignores all
  fields that it does not know.
- The launcher resumes with `agy --conversation <id>` in tmux, with the status
  message and the wake suffix as the first prompt (`-i`). The id does not
  change (G-3).
- The launcher does not start agy for a conversation whose presence lock a
  process holds.
- The launcher sets `SUBSPACE_AGY_TMUX_NUDGE=1`.

Points that subspace must know:

- A wake for an agy session that Hyperspace has not synced gets `404`, as for
  an unknown Claude Code session. Hyperspace syncs a conversation at the next
  launcher tick after its first step.
- The verdict is `live` when the host's heartbeat gives the conversation as
  live (a process holds its presence lock), also for a process in a terminal
  of the user.
- The verdict is `waking` only if a launcher on the lease host has the `agy`
  driver (see "The `harnesses` heartbeat field").

## Security

- The tmux socket is in tmux's directory for the user (`/tmp/tmux-<uid>/`,
  mode `0700`). Only the user and root can attach.
- The driver never types into a pane. It does not answer the trust prompt.
- The first prompt is in the agy argv, and other users of the host can see it
  in the process list. This is the same as for Claude Code, and the prompt
  holds only Hyperspace's fixed text or the launch prompt.
- The server stores agy transcripts as it stores Claude Code transcripts, and
  does not parse them.

## Tests

- Unit: the agy adapter on fixture logs (metadata, activity, tail, a partial
  last line); `/proc/locks` parsing with fixture text; the availability check;
  the `harnesses` field and the wake and launch verdicts on the server.
- End to end, with a real tmux on a test socket and a fake `agy` script that
  takes the `flock` of a presence file in a temporary `<data>` and writes a
  log: resume for a wake, launch with the id from the lock, the refusal when a
  different process holds the lock, the trust prompt failure, and attach of a
  managed session.

## Later parts

Each part is a separate spec and session:

1. **The agy plugin for Hyperspace.** Hooks (`SessionStart`, `PreInvocation`,
   `Stop`) that set the status, give the brief and the notices, sync after a
   turn, and let the launcher stop idle sessions and close `done` sessions. It
   also brings the Hyperspace agent skills to agy.
2. **Restore, teleport and fork of agy sessions.** Which files resume a
   conversation (the `.db`, which changes in place, and `brain/<id>/`), and
   the restore of held agy sessions on a runner (`--resume-held`). This needs
   a spike.
3. **Harness choice in attach.** `attach --new` with a harness.

## Open questions

- Is `hyperspace` a good name for the tmux socket, and `agy-<id>` for the
  sessions? Names with the harness let the same server hold the TUIs of a
  later harness.

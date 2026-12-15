# Hyperspace: the agy plugin

Status: accepted. Date: 2026-12-11. This spec is part 1 of "Later parts" in
the [agy sessions spec](2026-12-11-agy-sessions.md), and uses its terms. It
also uses the terms of the [status spec](2026-10-15-session-status.md) and the
[follow-ups spec](2026-11-30-followups.md).

## Problem

The agy sessions spec gives agy no hooks. Thus, for an agy session:

- The status changes only when the agent runs `hyperspace status` or
  `hyperspace done`, or when a wake arrives. Nothing sets `working` or `ready`
  by itself.
- The agent gets no session brief and no notices (for example, that the user
  marked the session done from a different host).
- The launcher does not stop idle agy TUIs, and does not close `done`
  sessions. A TUI stays open until someone quits it.
- The Hyperspace agent skills (followups, session-status, session-overview)
  and `/done` are only in the Claude Code plugin.

The user wants agy sessions to reach parity with Claude Code sessions in these
points.

## Goals

- An agy plugin for Hyperspace whose hooks set `working` and `ready`, give the
  brief and the notices, block a prompt in a session that lives on a different
  host, and sync after a turn.
- The launcher stops idle managed agy TUIs, with a setting of its own for the
  idle time of `ready` sessions, and stops the TUI of a `done` session.
- The agent skills and a `done` skill in agy.
- The client installs and updates the plugin. The user does not.

## Non-goals

- agy on runners. No runner has agy today. The install of this spec works on
  any host where the launcher runs the `agy` driver, but this spec does not
  change the runner image.
- Restore, teleport and fork (part 2 of the agy sessions spec). The plugin has
  no restore decisions.
- Message delivery. The subspace agy plugin does it.
- A `ready` status for an agy permission prompt. agy gives no hook for it (see
  P-10).

## Facts about agy

Measured with agy 1.5.22 on 2026-12-11, with a probe plugin that logged each
hook's input and environment, in a tmux server of its own (P-1 to P-14). P-15
comes from the hook reference that agy has in its executable. The subspace agy
spike (agy 1.5.28, 2026-12-10) found P-2 and P-11 first. The subspace session
measured P-16 with agy 1.5.22 on 2026-12-11, with two probe plugins in an agy
home of their own.

- **P-1. Events.** agy has six hook events: `SessionStart`, `PreInvocation`
  (before each model call), `PostInvocation`, `PreToolUse`, `PostToolUse` and
  `Stop`. It has no event for the end of a process, for a permission prompt,
  or for a notification. `/quit` and a `tmux kill-session` run no hook.
- **P-2. When they run.** `SessionStart` runs at the first prompt of a new
  conversation (also after `/new`) and for each subagent. It does not run for
  `--conversation <id>` (checked again on 1.5.22) or `/resume`.
  `PreInvocation` runs before each model call of a turn. `invocationNum` is 0
  at the first call of a turn. A turn that a background task starts when it
  ends also starts at `invocationNum` 0.
- **P-3. Synchronous.** Each hook blocks the agent loop until it exits. Hooks
  of several plugins for one event run one after the other (order: P-16).
- **P-4. Input.** The input is camelCase JSON on stdin. Each event has
  `conversationId`, `rootConversationId`, `transcriptPath` (the
  `transcript_full.jsonl` of the conversation), `workspacePaths`, `cwd`,
  `modelName`, `lastUserInput` and `hookEventName`. `PreInvocation` and
  `PostInvocation` add `invocationNum` and `initialNumSteps`. `PreToolUse`
  adds `toolCall` (`id`, `name`, `args`) and `stepIdx`. `PostToolUse` adds
  `error` and `result`. `Stop` adds `terminationReason`, `fullyIdle`, `error`,
  `executionNum` and `continuationActive`. `lastUserInput` stays the last text
  that the user typed, also in a turn that the user did not start.
- **P-5. Environment.** The hook's parent process is the agy process. Its
  working directory is the plugin root. It gets `PLUGIN_ROOT`, `PLUGIN_DATA`,
  `ANTIGRAVITY_CONVERSATION_ID`, `TMUX_PANE`, and the environment of agy. The
  environment of agy includes the environment of the tmux server, so a server
  that a Claude Code session started gives `CLAUDE_CODE_SESSION_ID`,
  `CLAUDE_JOB_DIR` and other variables of that session to agy and its hooks.
- **P-6. Output.** `SessionStart`, `PreInvocation` and `PostInvocation` take
  `injectSteps`. A `systemMessage` step reaches the model and stays in the
  transcript as a `SYSTEM_MESSAGE` step. The injected steps of two plugins
  both reach the model. `PreInvocation` with `terminationBehavior: terminate`
  and an `errorMessage` step stops the turn before the model call: the TUI
  shows the error, the prompt stays in the transcript, and `Stop` runs with
  `terminationReason` `TERMINAL_CUSTOM_HOOK`.
- **P-7. `PreToolUse` output.** An output of `{}` denies the tool call. No
  output leaves the call to the normal flow. A matcher limits the hook to some
  tools.
- **P-8. The start of a turn.** At `invocationNum` 0 of a turn that the user
  started, the transcript already has the user's step: the step at index
  `initialNumSteps - 1` has `type` `USER_INPUT` and `source` `USER_EXPLICIT`.
  A turn that a background task started has a `SYSTEM_MESSAGE` step with
  `source` `SYSTEM` (`[Message] … sender=<task>`) and no `USER_INPUT` step,
  and its `initialNumSteps` does not count that step. A skill that the user
  calls (`/<plugin>:<skill> <text>`) is a `USER_INPUT` step.
- **P-9. Questions.** The `ask_question` tool shows the question in the TUI.
  `PreToolUse` runs when the question shows, and `PostToolUse` runs after the
  user answers, with the answer in `result`.
- **P-10. Background tasks.** A `run_command` that goes to the background
  gives `Stop` with `fullyIdle` false. When the task ends, `PostToolUse` runs
  for it, and a new turn starts. Its `Stop` has `fullyIdle` true.
- **P-11. Skills.** agy loads `skills/<name>/SKILL.md` of a plugin. It gives
  the model each skill's description. The model reads `SKILL.md` with
  `read_file` from the installed copy. The user can call a skill as
  `/<plugin>:<name>`; the text after it stays in the prompt, and agy adds the
  skill's body. agy has no `$ARGUMENTS`, and plugins have no commands.
- **P-12. Install.** `agy plugin install <dir>` needs no answer from a person.
  It copies the directory to `~/.gemini/config/plugins/<name>/` and keeps the
  mode bits of the files. A second install replaces the first, and keeps
  `<data>/plugin_data/<name>/`. `agy plugin list --json` lists the plugins,
  their versions and if they are enabled.
- **P-13. Updates reach running processes.** A changed hook script in the
  installed copy runs at the next hook of a running agy process.
- **P-14. A stop.** `tmux kill-session` ends agy at once. The presence lock
  goes, and the transcript keeps all its steps.
- **P-15. Skill options.** A skill's front matter can have
  `disable-model-invocation: true`, which keeps the skill out of the model's
  list but in the user's `/` menu (see "Checks", 3).
- **P-16. The order of plugins.** agy runs the hooks of several plugins in the
  order of the plugin names, not in the order of the installs. `pa` ran before
  `pb` in 7 of 7 processes. Probe plugins with the names `hyperspace` and
  `subspace` ran `hyperspace` first in 3 of 3 processes, also when `subspace`
  was installed first. When a `PreInvocation` hook returns
  `terminationBehavior: terminate`, agy does not run the `PreInvocation` hooks
  of the plugins that come after it. `Stop` runs for all plugins, with
  `terminationReason` `TERMINAL_CUSTOM_HOOK`. `PostInvocation` does not run,
  because it runs only after a model call. The steps that the earlier hooks
  injected stay in the transcript, before the `ERROR_MESSAGE` step, and the
  model got them at the next turn of that conversation.

## The plugin

The plugin is in the client package, at `hyperspace_client/agy_plugin/`:

```
agy_plugin/
├── .antigravity-plugin/plugin.json   # name "hyperspace"; the version is set at install
├── hooks.json
├── hooks/agy-hook.sh                 # the entry point of each hook
└── skills/
    ├── followups -> ../../../../../plugin/hyperspace/skills/followups
    ├── session-overview -> …/skills/session-overview
    ├── session-status -> …/skills/session-status
    └── done/SKILL.md                 # agy only: in place of the /done command
```

`hooks.json`:

| Event           | Matcher        | Timeout |
| --------------- | -------------- | ------- |
| `SessionStart`  |                | 15 s    |
| `PreInvocation` |                | 10 s    |
| `PreToolUse`    | `ask_question` | 5 s     |
| `PostToolUse`   | `ask_question` | 5 s     |
| `Stop`          |                | 10 s    |

There is no `PostInvocation` hook. The command of each hook is
`./hooks/agy-hook.sh <event>`.

### The hook script

`agy-hook.sh` is a POSIX shell script. Hooks are synchronous (P-3), and
`PreInvocation` runs before each model call, so the script must be fast when
it has nothing to do. A start of the CLI takes about 75 ms; a shell test takes
about 2 ms.

1. It reads the input from stdin.
2. For `PreInvocation` with an `invocationNum` that is not 0, it exits with
   the output `{}` unless the client left a notice flag for
   `ANTIGRAVITY_CONVERSATION_ID` (the flag directory of the Claude Code notice
   hook). This is the usual case, and it starts no other process except the
   read of stdin.
3. Else it finds the CLI as the Claude Code hooks do: `$HYPERSPACE_CLI`, else
   `hyperspace` on the `PATH`, else the absolute path that the install wrote
   to `cli-path` next to the script (see "Install and update"). It finds that
   file from its own path, not from the working directory or `PLUGIN_ROOT`,
   and it ignores a relative path in the file. A file in the working directory
   could name a program that is not trusted. With no CLI, it exits with `{}`
   (or no output for `PreToolUse`).
4. It runs `hyperspace hook --harness agy` with the input on stdin, and prints
   the CLI's output. For `PreToolUse` it never prints, also when the CLI
   fails, because `{}` denies the tool call (P-7). For the other events, a CLI
   that fails or prints nothing gives `{}`. The script discards the CLI's
   stderr, and always exits 0.

### The session of a hook

The CLI acts only on a hook whose `conversationId` equals its
`rootConversationId`. A subagent's hooks (P-2) change nothing. The session is
`(agy, conversationId)`, and its transcript is `transcriptPath`. The CLI never
uses `CLAUDE_CODE_SESSION_ID` or `CLAUDE_JOB_DIR` in an agy hook: a tmux
server can give agy these variables of a different session (P-5).

**The agy process.** The CLI is not a child of agy: agy runs the hook script
in a shell, and the script runs the CLI. The agy process is the nearest
ancestor of the CLI that holds the presence lock of the conversation (G-4).
The driver sees the same pid. If no ancestor holds it, the CLI takes its
parent. The CLI reads the locks of its ancestors only: on macOS, `lsof` then
reads the files of these processes, not of all processes (see "macOS" in the
agy sessions spec).

## Hook actions

`hyperspace hook --harness agy` reads the agy input and does the work. The
Claude Code path of `hyperspace hook` does not change.

### Transitions

| Event                                                       | Status write                                                                                                                                |
| ----------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `PreInvocation`, `invocationNum` 0, a prompt of the user    | `working`. If the status is `done`, the write reopens the session and is explicit, and the agent gets the reopen notice, as in Claude Code. |
| `PreInvocation`, `invocationNum` 0, other turn starts       | `working`, but no write if the status is `done`: a task or a message does not reopen it.                                                    |
| `PreToolUse` for `ask_question`                             | `ready`, reason `asked`.                                                                                                                    |
| `PostToolUse` for `ask_question`                            | `working`, if the status is `ready` with reason `asked`.                                                                                    |
| `Stop`, with an explicit status from the agent in this turn | No write. The declaration stays.                                                                                                            |
| `Stop`, with `fullyIdle` false                              | `waiting`, wake `local`.                                                                                                                    |
| `Stop`, otherwise                                           | `ready`, reason `idle`.                                                                                                                     |
| `SessionStart`                                              | No write. The `PreInvocation` of the same prompt comes next.                                                                                |

The rules of the status spec apply as for Claude Code: the declaration of the
agent, the base of a write, the queue, and the excerpt of the agent's last
message (from the last `PLANNER_RESPONSE` step) with `ready` and `waiting`.
The `Stop` of each `terminationReason` gives the same write; a turn that the
user cancels or that ends with an error also waits for the user.

**A prompt of the user.** The CLI reads the transcript at `invocationNum` 0
(P-8). The turn start is a prompt of the user if the step at index
`initialNumSteps - 1` is a `USER_INPUT` step with `source` `USER_EXPLICIT`. If
that step is not in the file, the turn start is not a prompt of the user: it
is safer to leave a `done` session done than to reopen it with no prompt.
`lastUserInput` cannot tell the two cases apart (P-4).

### Sync

The CLI starts a detached checkpoint sync of the session at a turn start and
at `Stop`, and after a status write. The sync sends the queued status after
the appends, as for Claude Code. The launcher's sync at each tick and at the
exit of a managed process (agy sessions spec) stays: no hook runs at the end
of a process (P-1).

### Brief and notices

- **New conversation.** `SessionStart` gives the brief, then the notices, as
  one `systemMessage` step. It also starts the launcher if none runs (with
  `--harness agy`, as the Claude Code hook starts one for its driver) and the
  hourly sweep, as the Claude Code `SessionStart` hook does.
- **A resumed conversation.** agy runs no `SessionStart` at a resume (P-2). So
  the first turn start of a conversation in an agy process gives the brief and
  the start notices, in its `PreInvocation` output. The client records the agy
  pid and its start time for each session that got the brief. A `/resume` in
  the TUI moves the process to another conversation, which then gets the brief
  at its first turn.
- **During a turn.** When the client has notices for the session, it leaves
  the notice flag. The next `PreInvocation` gives them as one `systemMessage`
  step. This takes the place of the Claude Code notice hook after each tool
  call.

The setting `brief`, `exclude_cwd` and the backfill rule apply as for Claude
Code. The brief of an agy session names `ask_question` and background tasks
where the Claude Code brief names AskUserQuestion, crons and Monitors. It also
tells the agent to run `hyperspace` commands with `BypassSandbox: true`,
because agy's terminal sandbox hides `~/.config/hyperspace` and
`~/.local/state/hyperspace` and blocks network access.

Injected steps stay in the transcript (P-6). Thus each brief and each notice
is in the history once, as with Claude Code.

### A session that lives on a different host

At the first turn start of a conversation in an agy process, the CLI does the
resume check of the Claude Code `UserPromptSubmit` hook (2-second timeout). If
the check blocks the prompt, the output is an `errorMessage` step with the
reason and `terminationBehavior: terminate` (P-6). The model gets no call, and
the user sees the reason in the TUI.

## Idle stop and close

The agy driver of the launcher stops idle managed TUIs, with the rules of
"Idle stop" in the status spec, changed as follows.

**Idle time.** The hooks keep a turn record for each agy session in the
client's state: the agy pid and its start time, if a turn runs, the end time
of the last turn, and `fullyIdle` of the last `Stop`. A turn start sets
"runs". `Stop` clears it and sets the end time. An open question (`ready`,
reason `asked`) is idle since the question showed. A process with no turn
record of its pid (for example, a resume from `attach` with no prompt) is idle
since the process started.

**What the driver stops.** Only a managed process: its pid is a pane pid of
the Hyperspace tmux server, and it holds the presence lock of the session. A
process in a terminal of the user never stops. The driver also keeps a TUI:

- while a tmux client is attached to its tmux session, because a person can
  type a prompt that no hook sees yet;
- while a turn runs, or after a `Stop` with `fullyIdle` false until a later
  `Stop` with `fullyIdle` true.

| Status                    | The driver stops the TUI when                                          |
| ------------------------- | ---------------------------------------------------------------------- |
| `done`                    | It is idle for `IDLE_STOP` (2 minutes).                                |
| `ready`                   | It is idle for `agy_idle_stop_minutes`.                                |
| `waiting`, wake `message` | It is idle for `agy_idle_stop_minutes`, and the launcher has `--stay`. |
| `waiting`, wake `local`   | Never.                                                                 |
| `working`, or no status   | Never.                                                                 |

**The stop.** As for Claude Code, the driver holds the session's sync lock,
reads the status and the turn record again, and checks that no client is
attached. Then it runs `tmux kill-session -t agy-<id>` (P-14), and syncs the
session. A wake or `hyperspace attach` resumes it later.

**Close of a `done` session.** For agy, the stop of the TUI is the close. agy
has no job list to clean, and the conversation stays on disk, so the user can
reopen it.

**The default idle time.** `agy_idle_stop_minutes` is 10 by default, and 0
turns off the stops of `ready` and `waiting` sessions. The Claude Code value
(65 minutes) gives Claude Code the time to do its own compaction before the
one-hour prompt cache expires. agy has no such compaction, and its cache does
not depend on the process (spike session df1fb029, 2026-12-11, agy 1.5.22 with
Gemini 4 Neon):

- Gemini 4 has only implicit caching. It is keyed by the content of the
  prompt, and has no guaranteed lifetime (Google's documentation).
- A resume in a new process (`agy --conversation <id>`) read the whole earlier
  request from the cache, the same as a call in a process that continues
  (probe).
- Hits fall with the pause: in reports of Antigravity CLI calls, 98% after a
  pause of less than a minute, 39% after 5 to 8 minutes, and 0% after 15
  minutes. The probes agree. agy has no compaction before the context is
  nearly full.

Thus a stop costs no cache. The idle time only limits the cost of a restart:
the start time of agy, and one more model call, because the subspace plugin
asks the agent to run its connect command again. 10 minutes covers a quick
answer of the user or a wake.

## Skills

The agy plugin has the three skills of the Claude Code plugin, with the same
text. Their files stay in `plugin/hyperspace/skills/`. In
`client/src/hyperspace_client/agy_plugin/skills/`, each shared skill is a
relative symlink to its directory there. There is no build step and no
generated copy in the repository:

- The client is installed with `uv tool install` from a git URL with
  `#subdirectory=client`. uv checks out the whole repository and builds the
  wheel on the host, so the symlink targets are present.
- hatchling follows the symlinks: the wheel and the sdist hold the skill files
  as regular files. Measured on 2026-12-11 with a scratch copy of the
  repository: `uv build --wheel`, `uv build` (an sdist, then a wheel from it),
  and `uv pip install 'hyperspace-client @ git+file://…#subdirectory=client'`.
- Git keeps the symlinks on Linux and macOS. An editable install uses them as
  they are.
- The Claude Code plugin does not change: its skills are real files, and the
  symlinks are outside it.

A change in `plugin/hyperspace/skills/` changes the agy plugin, so the client
release workflow also runs for that directory.

The shared text names both harnesses where the tools differ, for example "a
question tool (AskUserQuestion in Claude Code, ask_question in agy)". This
changes the Claude Code text a little. The skill names in the brief do not
change: agy shows a plugin's skill as `hyperspace:<name>` (P-11).

The `done` skill is only in the agy plugin. Its front matter has
`disable-model-invocation: true` (P-15), and its description says that only
the user calls it. The user types `/hyperspace:done <note>`. The skill tells
the agent to take the note from the text after `/hyperspace:done` in the
user's request, and to run `hyperspace done --by-user --note '<note>'` with
`BypassSandbox: true`, as the Claude Code command does.

## Follow-ups from an agy session

`hyperspace launch` with no `--harness` starts a session of the caller's
harness: `agy` when the CLI finds the current session from
`ANTIGRAVITY_CONVERSATION_ID`, `claude-code` when it finds it from
`CLAUDE_CODE_SESSION_ID`, and `claude-code` when there is no current session.
The CLI uses the rule that it uses to find the current session. `--harness`
still selects a harness. The followups skill says that a follow-up runs in the
harness of this session unless the brief needs a different one, and uses
`hyperspace launch --stdin <<'EOF'` instead of `$(...)` command substitution
so that agy's `command(hyperspace ...)` prefix rules still match.

## Install and update

The launcher's agy driver installs and updates the plugin, so that the plugin
always matches the client.

- **When.** At each availability check of the driver (at its start, and every
  10 minutes), if the driver is available and the setting `agy_plugin` is true
  (the default).
- **Version.** The plugin's version is the client version plus a short hash of
  the plugin files, for example `0.31.0+a1b2c3d4`. The hash gives a dev
  install with changed files a new version.
- **Check.** The driver reads `agy plugin list --json`. It installs if the
  plugin `hyperspace` is absent, or if its version is not the version of this
  client. If the user disabled the plugin, the driver does not install it.
- **Install.** The driver writes the plugin to
  `<state dir>/agy-plugin/hyperspace/` (mode `0700`), with the version in
  `plugin.json` and the absolute path of the running CLI in a file that the
  hook script reads as its last choice. Then it runs
  `agy plugin install <that dir>` (P-12). Running agy processes use the new
  hook script at their next hook (P-13).
- **By hand.** `hyperspace agy-plugin install` does the same at once, for
  example just after a client upgrade, or on a host with no launcher. It
  ignores `agy_plugin`. To remove the plugin, the user runs
  `agy plugin uninstall hyperspace` and sets `agy_plugin = false`.

## Settings

| Setting                 | Environment                        | Default |
| ----------------------- | ---------------------------------- | ------- |
| `agy_plugin`            | `HYPERSPACE_AGY_PLUGIN`            | `true`  |
| `agy_idle_stop_minutes` | `HYPERSPACE_AGY_IDLE_STOP_MINUTES` | `10`    |

## What this part needs from the first part

The first part (the agy driver and adapter) gives:

- the session of a conversation id, and its transcript;
- the sync of one agy session: `hyperspace sync --transcript <path>` selects
  the agy adapter from the path;
- the agy driver's list of managed processes, and its tmux server;
- `ANTIGRAVITY_CONVERSATION_ID` in the CLI's choice of the current session.

The probes found facts that the first part uses: its driver runs each tmux
command with the launcher's child environment, with no Claude Code session
variables (P-5). Thus the CLI can keep `CLAUDE_CODE_SESSION_ID` before
`ANTIGRAVITY_CONVERSATION_ID` for an agent's `hyperspace status`. The hooks of
this spec do not use the environment for the session.

## Coordination with subspace

- Both plugins have `PreInvocation` hooks. agy runs the Hyperspace hook first,
  because `hyperspace` sorts before `subspace`. When the resume check blocks a
  prompt, agy does not run the subspace hook (P-16). Thus subspace does not
  claim items in that turn, and acks nothing. The block occurs only at the
  first turn of a resumed process on a host that does not hold the lease.
- This order is a rule of this spec: the name of the plugin must sort before
  `subspace`. If the order changes (a rename of either plugin, or a later agy
  that orders hooks in a different way), a subspace claim can run before the
  block, and subspace can ack items that the model does not get. For that
  case, the subspace agy spec (section "The Hyperspace agy plugin") acks a
  claim at the next `PostInvocation`, not at `done`. Subspace must make that
  change before a rename. After an update of agy that changes its plugin
  hooks, measure P-16 again.
- The subspace agy spec has a tmux "nudge" fallback that types a line into the
  pane. A typed line is a `USER_INPUT` step, so it would reopen a `done`
  session. The nudge is not implemented. The subspace spec gives the line a
  fixed form: it starts with `subspace: ` (for example
  `subspace: 2 new messages`). Before the nudge ships, the agy adapter must
  take a `USER_INPUT` step with that prefix as a turn that the user did not
  start, as the Claude Code adapter knows the channel events.

## Security

- The hook output goes into the model's context. It holds only the client's
  fixed text, the brief, and notices, as in Claude Code.
- A `PreToolUse` hook never prints, so that a failure of the client cannot
  deny a tool call (P-7).
- Hooks block the agent (P-3). Network calls run in detached processes, except
  the resume check, which has a 2-second timeout.
- The install directory is private to the user. The install runs only the agy
  executable on the `PATH`.
- The CLI takes the session from the hook input, not from Claude Code
  variables in the environment (P-5).

## Tests

- Unit: the hook script with fixture inputs: the fast path of `PreInvocation`,
  the notice flag, no output for `PreToolUse` when the CLI fails, and `{}` for
  the other events.
- Unit: the agy transitions, the prompt-of-the-user check on fixture
  transcripts (a user prompt, a task turn, a step that is not in the file
  yet), subagent hooks, the brief once for each process, and the resume block
  output.
- Unit: the idle-stop decision with turn records, attached clients and each
  status; the plugin version and the install check from fixture
  `agy plugin list --json` output.
- End to end: the fake `agy` of the first part runs the plugin's hook script
  with recorded inputs, and the launcher stops an idle managed TUI and keeps
  an attached one.

## Checks

Measured with agy 1.5.22 on 2026-12-11, before the implementation:

1. A turn that `agentapi send-message` starts (a subspace DM): at
   `invocationNum` 0, the step at `initialNumSteps - 1` is the model's last
   `PLANNER_RESPONSE`, and the message step is not in the file yet. Thus the
   turn start is not a prompt of the user.
2. A stop while `ask_question` shows: the transcript marks the tool step
   `CANCELED`. After a resume with a prompt, the model asks the question
   again. Thus the driver can stop a session with an open question.
3. `disable-model-invocation: true` keeps a skill out of the model's list of
   skills. The user can still call it from the `/` menu.
4. A subagent's hooks have its own `conversationId` and the parent's
   `rootConversationId`; `ANTIGRAVITY_CONVERSATION_ID` is the subagent's. The
   parent's `Stop` has `fullyIdle` false while the subagent runs, and the
   subagent's reply starts a parent turn that is not a prompt of the user.

## Open questions

None.

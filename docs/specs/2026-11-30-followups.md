# Hyperspace: follow-up sessions

Status: accepted. Date: 2026-11-30. This spec uses the terms of the
[main spec](2026-10-12-hyperspace.md), the
[status spec](2026-10-15-session-status.md), the
[wake spec](2026-10-28-wake.md), the [launch spec](2026-11-10-launch.md), the
[attach spec](2026-11-29-attach.md) and the
[direct launch spec](2026-11-30-direct-launch.md).

## Problem

A user can read the list of open sessions (`hyperspace ls --open`,
`hyperspace attach`) as a backlog of tasks. For this, one session must be one
unit of work. Work that a session finds but that is not its own task must go
to a new session, and a session must mark itself `done` when its unit is
complete. Today, four things prevent this:

1. A launched session gets `links.parent`. The list hides sessions with a
   parent, because a parent link means that another session owns the child
   (for example a security review). A follow-up is a task of its own, so the
   list must show it.
2. No agent knows the model. The skills of the plugin tell an agent how to set
   its status, but no text tells an agent to load them. Thus agents almost
   never mark a session `done`.
3. The status skill says that work with open follow-ups is not finished. In
   this model, a session is finished when its own unit is complete and each
   follow-up has started.
4. Each session in the backlog keeps a Claude Code process, also when it only
   waits for the user. These processes use memory and count against
   `launcher_max_sessions`, so a large backlog stops new launches. Only a
   runner stops idle processes, and only of `done` sessions.

## Goals

- A session that a launch starts records the session that started it as its
  origin. The list shows it.
- Each agent gets a short description of the model at each session start, and
  the skills give the details.
- An agent starts a follow-up session with a brief that the follow-up can work
  from with no other context.
- An agent marks its session `done` when its unit is complete and each
  follow-up has started, and not before.
- The launcher stops the process of a `done` session soon, and of a session
  that has waited for 65 minutes with no activity. The session stays in the
  list, and `hyperspace attach` or a wake starts it again. The rule is the
  same on a runner and on a workstation.

## Non-goals

- A session that maintains a dashboard of the other sessions and gives them
  priorities. This design must not prevent it.
- Waits for events that Hyperspace does not know, for example a deploy of a
  PR.
- A change to the meaning of `links.parent`, or to the sessions that already
  have it.
- Guidance that is specific to a user or a repository (for example "a session
  ends with a PR"). That belongs in the user's own instructions.

## Origin and parent

`links.parent` and `links.origin` are different links:

| Link           | Meaning                                                       | In `ls --open` and `attach` |
| -------------- | ------------------------------------------------------------- | --------------------------- |
| `links.parent` | The parent owns the session. The session is part of its work. | Hidden, unless `--all`.     |
| `links.origin` | The origin session started the session as a task of its own.  | Shown.                      |

A session can have both links. Each of them is a session id of the account.

### Protocol and server

- The server copies `links.origin` of the latest metadata into a new column
  `origin`, as it does for `parent`, with an index on
  `(account, origin, activity)`. A migration fills the column from the
  metadata that the server has.
- `top_level` does not change: it is 1 for a session with no `parent` and no
  `automation`. Thus a session with only an origin is a top-level session.
- `GET /sessions` takes `origin=<session id>`, as it takes `parent`.
- The server advertises the capability `session-origin`.
- The launch request and the launch record get the optional field `origin`.
  The server checks it as it checks `parent`: it must be a session id in the
  account. A request can have `parent`, `origin`, or both.

### Client

- `hyperspace launch` sends `origin`, not `parent`, if the server advertises
  `session-origin`. Else it sends `parent`, as before.
- The origin is the current session, with the rule of `hyperspace status`
  (status spec, "Overview"). In a background job, `CLAUDE_CODE_SESSION_ID` can
  hold the job's own id, so the command uses the session of the job. If the
  session of the job is not known, the launch occurs with no origin, and the
  command writes
  `the session of this background job is not known; the new session gets no origin`
  to stderr. A value that is not a session id stops the command with exit
  code 2. The same rule applies to a direct launch.
- The launcher saves `links.origin` from the `origin` of a launch, and
  `links.parent` from its `parent`. The environment marker gets
  `HYPERSPACE_LAUNCH_ORIGIN` next to `HYPERSPACE_LAUNCH_PARENT`, and the hook
  saves each link that the marker has.
- A direct launch saves `links.origin`. It does not need the capability,
  because only the session metadata holds the link.
- `hyperspace show <id>` prints the `origin` of the session, and lists the
  sessions whose origin is `<id>` under "started", next to the children.
- A restore and a fork keep `links.origin` from the server metadata, as they
  keep `links.parent`.

## Agent guidance

### The session brief

The SessionStart hook adds a brief to the context of the agent, for each value
of `source` (`startup`, `resume`, `clear` and `compact`). Thus the brief is
also in the context after a compaction. The text is harness knowledge, so it
is in the Claude Code adapter. The setting `brief` (default `true`) turns it
off. A session in a workspace that `exclude_cwd` excludes gets no brief, and a
backfill turn gets no brief.

The brief comes first in the hook output, before the notices. It gives the id
of the session, because in a background job `CLAUDE_CODE_SESSION_ID` can hold
the id of the job, and an agent needs the id for the brief of a follow-up. Its
text:

```
[hyperspace] Hyperspace tracks this session (<session id>). The user reads
the list of open sessions as a backlog of tasks:

- One session is one unit of work. Start follow-up work as a new session.
  Before you start one, or when you find work that is not the task of this
  session, load the skill hyperspace:followups.
- When the work of this session is complete (pushed, merged, or in a PR that
  does not need this session), and each follow-up has started, run
  `hyperspace done --note '<one-line outcome>'`. If a follow-up failed to
  start, do not mark the session done.
- Before you end a turn to wait for an event, run
  `hyperspace status waiting --wake <kind> --note '<what you wait for>'`.
  The kind is `local` if the event comes from inside this process (a cron, a
  Monitor, a background task), else `message` (a message, a PR notification).
  While you wait, do not use AskUserQuestion: it holds the turn open, so
  wakes and messages cannot arrive. The skill hyperspace:session-status has
  the details.
```

### The follow-ups skill

A new skill, `hyperspace:followups`. Its description names the events that
load it: the agent finds work that is not the task of its session; the work of
the session is pushed, merged or in a PR and work remains; or the agent is not
sure if a follow-up is necessary. The skill gives these rules.

**When a follow-up is necessary.**

- Work that the user would review or merge separately, or that is outside the
  task that the user gave, is a follow-up. A small change that is part of the
  task stays in the session.
- Each specific, narrow follow-up gets a session of its own.
- If design work or iteration remains, one general follow-up session continues
  the conversation.
- If the agent is not sure that the user wants a follow-up, it starts the
  session. The first step of that session is to ask the user, with
  AskUserQuestion, if the task is necessary. A follow-up that waits for an
  answer is better for the backlog than an origin that waits for the user to
  decide.

**When to start it.**

- A separate track that the session found: start it at once.
- A follow-up that needs the work of the origin: start it after that work is
  merged or pushed, so that it starts from that work.
- A follow-up that needs the work of the origin, but can do research first:
  start it early. When the work of the origin is ready, tell the follow-up
  with a message (subspace), if the agent can send messages.

**Before you start it.** Look for an open session that does the same work:

```
hyperspace ls --open --json
```

If one does, send it the new information with a message, and do not start a
session. If the agent cannot send messages, it starts no session, and tells
the user which session to give the information to.

**The brief of a follow-up.**

- It starts with a problem statement: the user story that the follow-up must
  address.
- It gives the acceptance criteria, for that user story and for general code
  health.
- It includes each specific requirement that the user gave.
- It does not tell the follow-up which mechanism to use. For a bugfix or a
  mechanical change, it can give the technical facts that the origin found.
  For new work that needs a design, it does not give these facts as decisions:
  the follow-up first clarifies the intent of the user.
- It gives the origin session id (from the session brief), and tells the
  follow-up that `hyperspace tail <id>` shows the last turns of the origin.
- It does not refer to files that only the origin has (its scratchpad, its
  worktree). The follow-up starts in a new workspace state.

**How to start it.**

```
hyperspace launch --wait --name '<short task name>' --workspace <repository root> '<brief>'
```

- `--name` is the name in the list. Use the task, not a sequence number.
- The workspace is the root of the repository, not the worktree of the origin,
  because the origin can remove its worktree. The follow-up makes its own
  worktree if the repository uses worktrees.
- With `--wait`, the command prints the new session id, also when the launch
  goes through the server. Tell the user each follow-up, with its name and
  session id, in the final message of the turn.
- If the command fails, the follow-up did not start. Do not mark the session
  done. Say in the final message which follow-ups failed to start, and why, so
  that the session waits for the user.

### Changes to the status skill

- "The work is finished" uses the rule of the brief: the work is pushed,
  merged or in a PR that does not need the session, and each follow-up has
  started. The sentence "work with open follow-ups is not finished" changes to
  "work with a follow-up that failed to start is not finished".
- The description names the events that load it: a push, a merge or a PR; the
  start of a wait for CI, a review, a message, a cron or a Monitor.
- A new rule: while the session waits for an event, it does not use
  AskUserQuestion. If it needs the user, it starts a follow-up session that
  asks.

### Changes to the overview skill

The list now shows follow-ups. The skill says that a session with
`links.origin` is a task of its own, and that the overview can group
follow-ups with their origin.

## Idle stop

Today, only a launcher in runner mode stops idle processes, and only of `done`
sessions (`IDLE_STOP`, 2 minutes). On a workstation, the launcher does not
stop a process, because a user can be attached to the job. This spec gives
both modes one rule.

- The launcher looks at each live background job, at each sweep. Foreground
  sessions are not background jobs, so the launcher never stops them.
- The launcher reads the status of the session from the server, once for each
  idle period, and again after `RECHECK`, as runner mode does today.
- The time that a job is idle starts when its turn ended.

| Status                    | The launcher stops the process when                                     |
| ------------------------- | ----------------------------------------------------------------------- |
| `done`                    | The job is idle for `IDLE_STOP`.                                        |
| `ready`                   | The job is idle for `idle_stop_minutes`.                                |
| `waiting`, wake `message` | The job is idle for `idle_stop_minutes`, and the launcher has `--stay`. |
| `waiting`, wake `local`   | Never: the event comes from inside the process.                         |
| `working`, or no status   | Never.                                                                  |

- `idle_stop_minutes` is 65 by default. The prompt cache of Claude Code
  expires after one hour. Thus a later resume does not cost more than a
  continued session, and a compaction that Claude Code does before the cache
  expires has occurred. `idle_stop_minutes = 0` turns off the stops of `ready`
  and `waiting` sessions.
- A stopped `waiting` session needs a wake to continue, so only a launcher
  with `--stay` stops it: a launcher without `--stay` can exit before the wake
  comes. (Changed by the
  [launcher options spec](2026-12-02-launcher-options.md). Before, the rule
  was "this launcher acts on wakes", and only runner mode and `--stay` acted
  on wakes.)
- A message to a stopped `ready` session takes the wake path. If no launcher
  acts on wakes, the message waits until the user attaches the session. The
  session waits for the user in either case, so this is not a loss.
- The launcher does not stop a job that has a `claude attach` client (M-1), or
  a session with a cron or a scheduled wakeup (M-2). A background task or a
  Monitor keeps the status of the job at `shell`, so the idle time does not
  start (M-2). In runner mode, no client is attached, so the first rule has no
  effect there.
- The launcher stops the process with `claude stop <job>`, as runner mode does
  today. The job stays. `hyperspace attach` attaches a stopped job, and that
  starts it again (attach spec, A-3). A wake resumes it (wake spec).
- Runner mode resumes a held session for its status only when the status is
  `working` or `waiting` with wake `local` (`needs_process`). The launcher
  never stops a session with those statuses, so a resume does not undo a stop.

The launcher options keep their other differences, which are not about stops:
`--resume-held` restores the held sessions after a restart and resumes
interrupted work; `--stay` never exits; a launcher without `--stay` exits when
no session runs.

## Measurements

Done on 2026-11-30 with Claude Code 2.1.301, with probe sessions on a
workstation.

- **M-1. An attached client.**
  - `claude attach <job>` changes nothing in the registry record, the job
    state or the job directory. `claude agents --json` has no field for it.
    The client connects only to the control socket of the daemon.
  - The only sign is the process of the client: its command line is
    `claude attach <job>`. An attach from the list of `claude agents` makes no
    such process, because the `claude agents` process attaches itself.
  - When `claude stop` stops the job, a `claude attach` client prints
    `Session <job> has exited.` and a `claude --resume` command, and exits
    with status 0. A `claude agents` view goes back to its list. The job
    stays, so the user can attach it again.
- **M-2. Background tasks.** While a background Bash task or a Monitor runs
  after the end of a turn, the `status` of the registry record is `shell`, not
  `idle`. When the task ends, the session takes a turn to report it, and the
  status then becomes `idle`. A recurring cron (CronCreate) does not change
  the status: the session is `idle` while its cron waits.
- **M-3. The brief after a compaction.** After `/compact`, the SessionStart
  hook runs with `source: "compact"`. The transcript has its
  `additionalContext` after the compaction boundary, and the model sees it.
  The brief from `startup` is not in the context after the compaction, so the
  hook must add the brief again.
- **M-4. Timer tools.** The PostToolUse payloads of the timer tools, and the
  Stop payload. Times are in milliseconds since the epoch.
  - CronCreate: `tool_input` has `cron`, `prompt` and `recurring`.
    `tool_response` is an object, for example
    `{"id": "2aab2397", "humanSchedule": "Every 30 minutes", "recurring": true, "durable": false, "nextFireAt": 1796029350006.4868}`.
    A cron with `recurring: false` fires once: its prompt starts a turn (a
    UserPromptSubmit hook with that prompt), and then Claude Code removes the
    cron. A request with `durable: true` got `durable: false`.
  - CronDelete: `tool_input` and `tool_response` are `{"id": "2aab2397"}`. For
    an id that is not known, the tool call fails ("No scheduled job with id
    ..."), and no PostToolUse or PostToolUseFailure hook runs.
  - ScheduleWakeup: `tool_input` has `delaySeconds`, `reason` and `noop`, and
    sometimes `prompt`. `tool_response` is, for example,
    `{"scheduledFor": 1796028840000, "clampedDelaySeconds": 60, "wasClamped": false}`.
    `scheduledFor` is on a full minute, at most 60 seconds after the end of
    the delay. A delay of 5000 gave `clampedDelaySeconds: 3600` and
    `wasClamped: true`. A second ScheduleWakeup replaces the first. The wakeup
    fires as a turn with the loop prompt.
  - ScheduleWakeup with `stop: true`: `tool_input` is `{"stop": true}`, and
    `tool_response` is
    `{"scheduledFor": 0, "clampedDelaySeconds": 0, "wasClamped": false, "stopped": true, "cancelledWakeups": 1}`.
    `cancelledWakeups` is 0 when no wakeup waits, for example after the last
    wakeup fired.
  - Stop: the payload has `session_crons`, the crons of the process at the end
    of the turn, as `{"id", "schedule", "recurring", "prompt"}`. A wakeup is a
    one-shot cron in this list, with an id that ScheduleWakeup does not give,
    for example
    `{"id": "82caf388", "schedule": "54 3 * * *", "recurring": false}`. After
    a one-shot cron or a wakeup fires, the Stop of its turn does not list it.
    The payload also has `background_tasks`.

### What the measurements change

- A job whose status is `shell` is not idle, because the launcher already
  requires `idle` (`idle_since`). A background task or a Monitor thus never
  lets the idle time start.
- A cron is not visible in the registry. The PostToolUse hook records each
  CronCreate and ScheduleWakeup of a session in local state. It removes the
  record for a CronDelete, or for a ScheduleWakeup with `stop: true`. A
  one-shot cron and a wakeup fire once, so their records end 5 minutes after
  the fire time of the tool result (M-4). At each Stop, the hook removes the
  records of the crons that are not in `session_crons`, and all records when
  the list is empty. Thus a cron that Claude Code removed with no tool call
  does not keep the process. All records go when the process stops. The
  launcher does not stop a session with such a record. This protects a session
  whose agent did not set `waiting` with wake `local`.
- The launcher does not stop a job that has a `claude attach <job>` process in
  the same pid domain. This includes `hyperspace attach`, which runs
  `claude attach`. The launcher cannot see an attach from `claude agents`. For
  such a user, a stop goes back to the list of `claude agents`, and nothing is
  lost. Thus a `done` session waits `IDLE_STOP` in both modes.

## Changes to other documents

- Main spec: `links.origin`, the `origin` column and filter, and the
  capability `session-origin`.
- Launch spec: the `origin` field of a launch, and the marker variable
  `HYPERSPACE_LAUNCH_ORIGIN`. "Parent" and "Later" ("A note to the parent")
  use the origin for a launched session.
- Direct launch spec: a direct launch saves `links.origin`.
- Status spec: the SessionStart hook adds the brief, and the PostToolUse hook
  records the crons and scheduled wakeups of a session.
- Attach spec: the list shows sessions with an origin.
- `docs/deploy.md`: the settings `brief` and `idle_stop_minutes`.
- `docs/runners.md`: a runner stops `ready` and `waiting` sessions after the
  idle time.

## Decisions

Recorded on 2026-11-30:

- A launch records the origin, not the parent. The parent stays for sessions
  that another session owns.
- The brief goes in the SessionStart hook output, because a skill helps only
  when the agent knows that it must load it. The details stay in the skills,
  so that the brief stays short.
- An agent starts a follow-up when it is not sure that the user wants it. The
  follow-up asks first.
- A session with a follow-up that failed to start does not become `done`.
- The idle stop is the same in runner mode and on a workstation. It waits 65
  minutes for a `ready` or `waiting` session, which is more than the prompt
  cache lifetime.
- The brief gives the command for a wait, because the idle stop depends on the
  wake kind.
- A `done` session waits `IDLE_STOP` in both modes. The launcher does not stop
  a job with a `claude attach` client. It cannot see an attach from
  `claude agents`, and accepts that such a user goes back to the list (M-1).
- The launcher does not rely on the status alone to keep a cron: the hook
  records each cron (M-2).
- If the session of a background job is not known, a launch from the job
  occurs with no origin and a warning. The origin only shows where the session
  came from, so a launch that stops for it loses more than a missing link.

## Later

- **A reminder after a push.** If sessions still do not mark themselves `done`
  with the brief, the PostToolUse hook adds one line of context after a
  successful `git push` or merge: if the unit of the session is complete,
  start its follow-ups and run `hyperspace done`. This change waits for data:
  the number of sessions that become `done` in the first weeks with the brief.
- **A dashboard session.** A session that reads the list of open sessions,
  gives them priorities, and keeps a dashboard for the user. The
  [projects spec](2026-12-12-projects.md) makes it the root session of the
  account.

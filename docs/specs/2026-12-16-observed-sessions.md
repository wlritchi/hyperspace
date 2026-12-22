# Hyperspace: drivers that observe their sessions

Status: accepted. Date: 2026-12-16. This spec changes the harness interface of
the [harness plugins spec](2026-12-14-harness-plugins.md) to version 10. It
uses the terms of that spec, of the [main spec](2026-10-12-hyperspace.md) and
of the [status spec](2026-10-15-session-status.md).

## Problem

A harness plugin gets the state of its sessions from hooks. The harness runs
`hyperspace hook`, the plugin translates the payload into events, and the core
writes the status and starts a sync (see "Hook events" in the harness plugins
spec).

Some harnesses cannot run hooks on the host. Examples: a harness whose agent
runs on a service, or in a container that has no Hyperspace client. The driver
of such a harness learns the state of a session only when it reads it, at its
tick (`maintain`). It keeps a local copy of the session's log (a mirror), and
the sync backs up the mirror.

The interface gives such a driver no supported way to do these things:

1. **Give a status.** The driver must write the status with the API itself. It
   must copy the rules of the core: the base of the write, the retry after a
   conflict, no automatic write over an explicit `done`, the clean note, and
   the queue until the server has the session.
2. **Sync a session whose files it changed.** The driver must start
   `hyperspace sync --checkpoint` itself. The Claude Code driver does this
   too, after a resume.
3. **Close a session in the harness when the session becomes `done`.** The
   driver sees the `done` only at its next tick.

Also, the spec does not say which values the driver primitives give for
sessions that run elsewhere. A plugin must find them in the code of the core.

## Goals

- A driver gives the state of its sessions as events of the hook vocabulary.
  The one state machine of the core (`status.transition`) decides the status
  writes, and the rules of a hook write apply, with no copy in the plugin.
- A driver asks for a sync. The core starts it with the locks of a hook sync,
  and the server gets the appends before the status.
- An optional operation of the driver part closes a session in the harness
  immediately after a `done` write.
- The spec tells how a driver gives its primitives for sessions whose agent
  runs elsewhere.
- No change to the behavior of the `claude-code`, `agy` and `codex` plugins,
  and no change to the server or the protocol.

## Non-goals

- **A refusal of `done` by a plugin.** `done` is a mark, not a close (see
  "Closing a done session" in the status spec). The user or the agent decides
  that the work is complete, and a close that fails shows as
  `done, not closed: <reason>`. A refusal would also apply only on a host that
  has the plugin: a `done` from a different host, or from a different writer,
  would not get it.
- **A `remote` flag on `Harness`.** Primitives that give true values give the
  correct behavior (see "Sessions that run elsewhere"). A flag would change
  many behaviors of the core together, and each one already has a primitive.
- **Restore, teleport and fork of such sessions, and a move of a mirror to a
  different host.** No use case needs a move now. A later spec can add it as a
  transfer of the lease with no restore of the files: the new host makes its
  mirror again from the harness, and its bytes continue the branch on the
  server (see "The host of a mirror").
- **Status from the harness without a tick,** for example a webhook of a
  service.

## The tick kit

`Driver.maintain(live, kit)` gets a `TickKit`, as `Hooks.extra` gets a
`HookKit`. The kit has three operations.

- **`kit.status(event: HookEvent)`.** The driver gives one event of the hook
  vocabulary for each change of a session's state that it saw. The core does
  the status work of a hook for the event:
  - the wake rule: `by_user` is false for a prompt that starts with the wake
    prefix (see "Hook events" in the harness plugins spec);
  - `status.transition` on the known status, and the queue of the write, with
    the base that the client knows now.

  Only the kinds `TurnStart`, `Activity`, `AskStart`, `AskEnd` and `TurnEnd`
  change the status. The core ignores the other kinds. `known` and `subagent`
  have the meaning of a hook event. The core does no other work of a hook: no
  brief, no notices, no block of a prompt, no lease check and no start of the
  launcher.

- **`kit.end(session: LocalSession, note: str)`.** The session ended in the
  harness, for example because a person closed it in the harness's own
  interface. The core queues an automatic `done` with the note (source kind
  `hook`, `explicit` false), if the known status is not `done`. A prompt of
  the user reopens the session, as for each automatic `done`. The hook
  vocabulary has no event for this, because an agent with hooks ends its
  session with `hyperspace done`.

- **`kit.sync(session: LocalSession)`.** The files of the session changed.

After `maintain` returns, the core starts one sync for each session that got
`status`, `end` or `sync` in this tick. It is the checkpoint of a hook: the
core marks the session dirty and starts a detached
`hyperspace sync --checkpoint --transcript <transcript>`. Only one process
syncs a session at a time, and the process that holds the sync lock syncs
again for a later mark (see "Checkpoint scheduling" in the main spec). If
`maintain` raises an error, the core still starts the syncs of the kit calls
before the error.

The order of the writes on the server:

1. The kit queues the status write in the tick, before the sync starts.
2. The sync appends the new bytes of the files. The first append of a new
   session makes the session on the server and gives this host its lease.
3. The sync sends the queued status write after the appends.

A status write for a session that the server does not have yet stays in the
queue, with the base 0, until a later sync. A `TurnEnd` write gets the end of
the agent's last reply from `Adapter.excerpt` of the session's transcript (the
mirror), as for a hook.

Rules for the driver:

- Give events only for a change. A driver that polls keeps the last state that
  it saw for each session, and compares the new state with it. The state
  machine ignores some repeated events, for example a `TurnStart` while the
  status is `working`, but not all: each `TurnEnd` queues a write.
- Give the events of one change in their order, in one tick. Examples: a run
  that starts is `TurnStart`; a run that waits for an answer of the user is
  `AskStart`; a run that gets the answer is `AskEnd`; a run that stops is
  `TurnEnd`, with `pending` true if work in the background can start a turn.
- If the mirror shows a turn that started and ended between two ticks, give
  `TurnStart` and `TurnEnd` for it. Set `by_user` from the record of the
  prompt. Thus a prompt of the user reopens a `done` session, also if the
  driver did not see the run.
- Use `kit.end` only for an end in the harness. Do not use it for a session
  that is `done` on the server; the driver closes that session (see "Close
  after done").

## Close after done

The driver part gets an optional attribute:

```python
close: Callable[[Context, str, float], str | None] | None = None
```

The arguments are the context, the session id, and a time limit in seconds.

- `hyperspace done` and `hyperspace status done` call `close` for each session
  of the harness after the write gives a `done` event: a new event, or the
  current event if the session is already `done`. They do not call it for a
  write that the client queued, or for a write that the server refused.
- The command calls it for each source of the write: the agent, the user
  (`--by-user`), and a different session.
- The command calls it only if `unavailable()` of the driver part gives None.
- The plugin must return within the time limit (`CLOSE_TIMEOUT`, 30 seconds).
  The core does not stop it.
- None: the session is closed, or the harness has nothing to close. A string:
  the reason why the session is not closed. The command prints
  `<sid>: done; not closed: <reason>` on stderr. The exit code does not
  change, because the mark is written. An exception is a reason too: the
  command logs it and prints it.
- The driver keeps the reason for `unclosed()` of its heartbeat, as for a
  close at its tick. `hyperspace ls` then shows `done, not closed: <reason>`.
- `close` must be idempotent. A `done` session can get it from more than one
  host and from the tick.

The order is the write, then the close. If the close came first and the write
then failed, for example with a conflict because a different writer reopened
the session, the harness would close an open session. With this order, a close
that fails leaves a `done` session that is not closed, which the tick tries
again.

`close` makes the close faster. It does not replace the close at the tick. A
`done` from a host without the plugin, from a host whose driver part is not
available, or from a different writer, does not call `close`. The driver
closes such a session when its tick sees the `done`, and a plugin with `close`
must keep that path.

`close_job` of the Claude Code plugin stays as it is. A later change can make
`close` the one close operation of the driver part.

## The Claude Code driver and the kit

The Claude Code driver gets its status from hooks, but it has two operations
of its own that are similar to kit calls. They do not change, because the kit
cannot give the same behavior:

- After a resume, the launcher starts `sync --checkpoint` for the session if
  the session is dirty. The launcher holds the session's sync lock during the
  resume, so a checkpoint from a hook of the new process can fail to get the
  lock, and then does not sync. The kit exists only in `maintain`, and the
  tick calls `maintain` before the resumes. With `kit.sync`, the checkpoint
  would come one tick later, and it would also start for a session that is not
  dirty.
- A session that continued in a background job gets an automatic `done` (see
  "Transitions" in the status spec). The sync of the session or of the job
  decides it, in a process that has no kit. The tick of the launcher also
  decides it, and sends the write at once, while it holds the session's sync
  lock. `kit.end` would only queue the write, and start a different process to
  send it. The result is the same, but later, and the two deciders would use
  different paths.

## Sessions that run elsewhere

A driver whose sessions run elsewhere keeps a mirror of each session's log on
this host. It only appends to the mirror, and it syncs it with the kit. Its
primitives give these values:

| Primitive                                      | Value                                                                                                                                                                                                                                                                                                                                      |
| ---------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `live()`                                       | The sessions whose run is in progress in the harness, with `managed` true and the harness's name of the run as `handle`. A session whose run is not in progress is not live; a wake then resumes it with `resume`.                                                                                                                         |
| `processes()`                                  | 0. The process cap counts processes on this host, so running sessions do not fill it. The tick still counts each start toward the cap for the rest of the tick: one tick starts at most `max_sessions` sessions, and the next tick starts more. A limit of the harness is a failure of `launch` (`Started.reason`) or of `resume` (False). |
| `idle_since()`                                 | None. No process on this host can stop.                                                                                                                                                                                                                                                                                                    |
| `stop()`                                       | Nothing.                                                                                                                                                                                                                                                                                                                                   |
| `resume(sid, prompt, home)`                    | Send `prompt` to the session in the harness. Return True if the harness accepted it.                                                                                                                                                                                                                                                       |
| `launch(item, workspace, launch_id)`           | Start a session in the harness. Return its id.                                                                                                                                                                                                                                                                                             |
| `unclosed()`                                   | The `done` sessions that the harness did not close, with the reason.                                                                                                                                                                                                                                                                       |
| `maintain(live, kit)`                          | Read the state of the sessions, append to the mirrors, give the kit calls, and close the `done` sessions.                                                                                                                                                                                                                                  |
| `local(state)`                                 | The sessions of `live`, from the same code. Attach calls it in a thread: give that code `state`, not `ctx.state` (see "Drivers" in the harness plugins spec).                                                                                                                                                                              |
| `attach_argv()`, `resume_attach()`, `settle()` | As the harness permits, for example the harness's own client for a session.                                                                                                                                                                                                                                                                |

The session must be in `live()` while its run is in progress. Otherwise
`--resume-held` and a wake give the session a second run with `resume`.

Liveness on the server names the host whose driver follows the run. The server
does not change.

`attach_words` gives the words of `attach`, for example `running` as
`running remotely`, and `moves` false.

`Harness` gets an optional attribute `no_restore: str = ""`: why the sessions
of the harness cannot be restored, moved or forked. A harness with no
`restorer` part can give it. Restore, teleport and fork print it in place of
the general refusal (the plugin has no `restorer` part), and `attach` prints
it in place of `<noun> sessions cannot move to another host`. Teleport checks
for the `restorer` part before the send, because the send moves the local copy
aside with the operations of the restorer.

### The host of a mirror

One host keeps the mirror of a session, gives its status, and resumes it for a
wake. At the start of a session, more than one host can mirror it and give its
status for a short time (see below). More than one host can run a driver of
the same harness, and each driver sees each session of the harness, also a
session that the harness started without a driver, for example from its own
interface.

The launcher holds the host lock of the driver's `config_dir`, so one driver
on each host follows the sessions of one harness directory.

A driver follows a session, unless the client knows that a different host
holds the lease of the session. Each append response names the holder, and the
sync records it in the local record of the session. The function
`follows(state, harness, sid, host)` of `harness_api` reads it. In `local`,
give it the `state` argument, not `ctx.state`. A driver that follows a session
mirrors it, gives its kit calls, gives it in `live()` and `local(state)`, and
closes it after `done`. A driver that does not follow a session ignores it.

Thus:

- The first append of a new session gives the lease to the host whose sync
  comes first. This can be a host that did not launch the session.
- Each other host stops at its next append to the session, because the
  response names the holder.
- Until then, more than one host appends to the session and gives status
  events for it. A status event of two hosts gives two writes, for example two
  `TurnEnd` writes for one turn.
- A host that loses the lease stops the mirror of the session. The sync does
  not move the mirror aside for a harness with no `restorer` part, because the
  restore of a mirror is not possible (see `no_restore`). It only adds the
  notice of the lost lease (see "Loss" in the main spec).

The appends of more than one host make no branch if the mirrors have the same
bytes. The server takes a second append of the same bytes at the same offset
as a retry. After a `409`, the client compares the server's bytes with its
own, and moves its cursor past the bytes that are the same, also when its copy
is shorter than the server's copy, because the host is behind. A client with
no cursor continues the branch if its copy has all bytes of the server's copy,
or is a prefix of it (see "Append protocol" in the main spec).

Thus the bytes of a mirror must depend only on the records of the session in
the harness:

- not on the host, the time of the read, or the order in which the driver
  found the records;
- a record goes into the mirror only when it is complete. A record that the
  harness can still change, for example a reply that it streams, waits for a
  later tick.

If two mirrors have different bytes, for example because two versions of a
plugin write a record differently, the late host makes a `diverge` branch. If
both branches have activity, the session is conflicted (see "Branches and
conflicts" in the main spec). The host that holds the lease continues its
backup, and the other host stops. A fork is not available for such a session
(see `no_restore`). The session needs no fork, because a restore of it is not
possible.

## Interface version 10

Version 9 added the `search` part (see the
[transcript search spec](2026-12-21-transcript-search.md)). Version 10 changes
these points of version 9:

- `Driver.maintain(live, kit)` gets a `TickKit` (see "The tick kit").
- The driver part has the optional `close` (see "Close after done").
- `Harness` has the optional `no_restore` (see "Sessions that run elsewhere").

The `claude-code`, `agy` and `codex` plugins give `api_version` 10, and their
`maintain` takes the kit and does not use it. Their behavior does not change.

## Proof of the boundary

The fake harness of the tests gets a second plugin, an observed harness. It
has no `hooks` part. Its driver reads a state file that the test writes, in
place of a service, appends to a mirror, and uses the kit. The tests show:

- the running sessions of the observed harness do not fill the process cap;
- a change of state gives one status write, and the same state at the next
  tick gives none;
- the status of a new session goes to the server after its first append, not
  before;
- an automatic status from the kit does not write over an explicit `done`;
- a prompt of the user, also in a turn between two ticks, reopens a `done`
  session, and a message or a prompt with the wake prefix does not;
- `kit.end` writes an automatic `done` with its note;
- `hyperspace done` calls `close` after the write. With a reason, the command
  prints it, the exit code is 0 and the status is `done`. With None, the
  status is `done`. An error of `close` is a reason. `hyperspace reopen` does
  not call `close`;
- restore, teleport and fork print `no_restore`;
- the tick starts one sync for each session of the kit calls, also after an
  error of `maintain`, and ignores a session of a different harness;
- two hosts follow a session that no driver launched. The host whose copy is
  behind the server's makes no branch, the host without the lease stops, and
  the session stays normal.

## Compatibility

- A plugin of version 9 does not load in a client of version 10 (see "The
  interface version" in the harness plugins spec). A plugin outside this
  repository changes its `maintain` and its `api_version`.
- The commands, their options and their output do not change for the harnesses
  of today. A command that needs a part that a plugin does not give now prints
  the refusal and exits with 1, in place of a traceback.

# Hyperspace: the harness of a new session in attach

Status: accepted. Date: 2026-12-11. This spec is part 3 ("Harness choice in
attach") of the [agy sessions spec](2026-12-11-agy-sessions.md). It extends
the [attach new session spec](2026-12-03-attach-new-session.md) and the
[remote attach spec](2026-12-01-remote-attach.md), and uses their terms.

## Problem

`hyperspace attach --new`, and `n` in the attach list, start only Claude Code
sessions. The user also runs agy sessions, and Hyperspace can run them in its
tmux server. To start a new agy session and attach to it, the user must run
agy in a terminal outside Hyperspace, or use `hyperspace launch` with a first
prompt.

## Goals

- The user selects the harness of a new session in `attach --new` and in the
  list, on this host and on a different host.
- The command offers only the harnesses that the selected host can start.
- A new agy session starts with no first message. The user types the first
  message in agy.
- A new agy session that gets no message leaves no process.
- For a user who never selects agy, `attach --new` does not change.

## Non-goals

- Options for each new session (model, effort). The launcher options of the
  host apply, as in the attach new session spec.
- A new agy session through the launch queue of the server.
- A local override of the harnesses of a host in `[attach.hosts]`.

## Facts

Measured with agy 1.5.22 on 2026-12-11, in a probe home with its own `<data>`.
The agy facts G-1 to G-15 are in the agy sessions spec.

- **H-1. Trust with no prompt.** With no `-i`, in a directory that is not in
  `trustedWorkspaces`, agy shows its trust prompt first. It makes no
  conversation, and it holds no presence lock. "Yes" adds the directory to
  `trustedWorkspaces`, and then agy shows its input line.
- **H-2. The first message.** With no `-i`, agy makes no files in
  `conversations/` or `brain/`, and it holds no presence lock, until the user
  sends the first message (G-12). When the user sends it, agy takes the
  presence lock of a new conversation (in less than 0.1 seconds), and writes
  the log.
- **H-3. Kill.** A kill of the tmux session of an agy process with no
  conversation stops agy, and leaves no conversation.
- **H-4. `/clear`.** `/clear` releases the presence lock of the conversation,
  and at once takes the presence lock of a new conversation. The new
  conversation has `conversations/<id>.db` and `brain/<id>/`, but no log until
  its first message.

## Decisions

Recorded on 2026-12-11:

- The command asks for the harness after the host, and only if the host can
  start more than one harness. `--harness` gives it on the command line.
- The first row of the harness question is the harness of the last new session
  for which the user selected a harness.
- When the attach to a new agy session ends and agy has no conversation, the
  command stops agy.
- Each host tells the server which harnesses it can start, in its host record.

## Command

`hyperspace attach --new [--host H] [--harness N] [--workspace W]`

- `--harness` selects the harness: `claude-code` or `agy`. It needs `--new`.
  Without it, the command asks for the harness (see "In the list"). An unknown
  name is an argument error (exit status 2).
- If the selected host cannot start `N`, the command starts nothing and exits
  with status 1.
- The other options do not change.

## Which harnesses a host can start

**This host.** A harness that the `harnesses` setting permits (agy sessions
spec, "Availability"), and whose program the host has:

| Harness       | Needs                                                        |
| ------------- | ------------------------------------------------------------ |
| `claude-code` | `claude_bin` on the `PATH`                                   |
| `agy`         | the needs of the `agy` driver (`agy`, `tmux`, `/proc/locks`) |

**A different host.** The `harnesses` field of its host record (see "The host
record"). If the record has no field (an older client or server), the host can
start only `claude-code`. The client ignores the names that it does not know.

The command uses the value only to select the questions and the rows. The
client on the selected host checks again before it starts the session.

## In the list

The steps of the attach new session spec ("In the list") change as follows:

1. **Host.** As before, but with `--harness N`, the rows are only the hosts
   that can start `N`. A host that can start no harness is not a row. If this
   host can start no harness (or not `N`), it is not a row.
2. **Harness.** New step. If the host can start one harness, or the command
   has `--harness`, there is no question. Else the command asks with the
   typeahead selector:

   ```
   harness of the new session
   > agy           Antigravity CLI
     claude-code   Claude Code
   ```

   The first row is the last choice (see below) if the host can start it, else
   `claude-code`. The other rows follow in the sequence `claude-code`, `agy`.
   Esc goes back to the list.

3. **Workspace.** As before. The rows come from the open sessions of all
   harnesses.
4. **Start.** For Claude Code, as before. For agy, see "The start of an agy
   session on this host".
5. **Attach.** For agy, `tmux -L hyperspace attach-session -t =<name>`, as for
   a managed agy session (agy sessions spec, "Attach").
6. **Return.** As before. For agy, the cursor goes to the new conversation if
   it got a message.

**The last choice.** When the user selects a harness in the question, or gives
`--harness`, the client records the name in its local state
(`attach_new_harness`). A start on a different host records it on the client
that asks, not on that host.

## The start of an agy session on this host

1. The command does the checks of the attach new session spec, step 1, with
   the agy values: with `launches = false`, it starts nothing. The workspace
   must be an absolute path of a directory that exists. If the host runs
   `max_sessions` agy processes, it starts nothing and shows the limit.
2. It does not check `trustedWorkspaces`. With no `-i`, agy runs nothing
   before the first message, and the user is at the terminal to answer the
   trust prompt (H-1, H-2). "No, exit" stops agy, and the attach ends.
3. It runs agy in a new tmux session of the driver's tmux server:

   ```
   tmux -L hyperspace -f <config> new-session -d -s new-<token> -c <W> -e … -- agy <agy options>
   ```

   `<token>` is 8 random hexadecimal characters. `<agy options>` is
   `launcher_agy_args`. The environment is that of a resume (agy sessions
   spec, "The tmux server"), with no launch variables.

4. It records the pid of the pane, and attaches.
5. When the attach ends, it settles the session (see below), with no minimum
   age.

The process cap of the agy driver counts each agy process that holds a
presence lock, and each pane of the tmux server. Thus it counts a new agy
process before its first message.

## The settle of a new agy session

A tmux session `new-<token>` gets a name `agy-<id>` when agy has a
conversation, or stops when agy has none. The command does this when its
attach ends. The `agy` driver does it at each launcher tick, and
`hyperspace attach` does it when it starts, because the command can end before
(for example when an SSH connection breaks).

For each tmux session whose name starts with `new-`:

- **The pane holds the presence lock of a conversation with a log.** The
  session got a message (H-2). The driver renames the tmux session to
  `agy-<id>`, records the start directory of the tmux session as the workspace
  of the conversation, and syncs it. If a tmux session `agy-<id>` exists, the
  name does not change, and the driver logs this once.
- **Else.** The session got no message, or it has only an empty conversation
  after `/clear` (H-4). If no client is attached to the tmux session, the
  driver kills it (H-3). The launcher tick and the start of
  `hyperspace attach` do this only for a tmux session older than 10 minutes
  (`#{session_created}`), as for an empty Claude Code job.

When the attach of the command ends and the pane pid is not in the tmux server
(agy exited, for example after `/quit`), the command syncs the agy sessions
whose log changed. The next tick does the same.

Thus a new agy session that got a message is a managed agy session, and the
list shows it after its first sync.

The [agy clear spec](2026-12-11-agy-clear.md) applies these rules also to the
tmux sessions `agy-<id>`, so that a managed agy process after `/clear` gets
the name of its new conversation.

## The start on a different host

The remote command gets the harness:

```
<client> attach --no-remote --new --harness=<N> --workspace=<W>
```

- The command adds `--harness=<N>` only if the host record has a `harnesses`
  field. An older client on that host does not know the option, and sends no
  field. Its start of Claude Code does not change.
- `<N>` is a name that the client knows, so it cannot be an option.
- The client on that host checks that it can start `N`. If it cannot, it exits
  with status 1, and the list shows the status.

## The host record

`PUT /hosts/self` gets an optional field `harnesses`: the harnesses that
`attach --new` can start on the host (see "Which harnesses a host can start",
"This host"). `GET /hosts` gives it.

```json
{
  "client": "/home/user/.local/bin/hyperspace",
  "harnesses": ["claude-code", "agy"]
}
```

- The server keeps the field if it is a list of at most 16 valid harness
  names, with no duplicates. Else it drops the field and keeps the rest of the
  record. The server does not check that it knows the names.
- The client sends the field each time it registers. It registers again when
  the value changes (`register_host`), for example when the user installs agy.
- The value is an advertisement, as `reach` is. It does not permit or prevent
  a start.

## Security

- A host sets its own `harnesses`. A wrong value can only hide a harness, or
  show a harness that the host cannot start. The client on that host checks
  again.
- The client puts in a remote command only a harness name that it knows.
- The driver does not answer the trust prompt. A new agy session with no `-i`
  runs no tool before the user types (H-1, H-2).
- A new agy session gets the launcher options of its host, as a launch does.

## Compatibility

- The server keeps a new optional field of the host record. No new capability:
  an older server drops the field, and the client then sees only `claude-code`
  on the other hosts.
- An older client on a different host: no `harnesses` field, so the command
  offers only `claude-code` there, and sends no `--harness`.

## Tests

- Unit: the harnesses of this host (the setting and the availability); the
  `harnesses` of a host record (absent, unknown names, too long); the host
  rows with `--harness`; the harness question and its first row; the remote
  command with and without `--harness`; the server keeps and drops the field.
- End to end, with a real tmux on a test socket and the fake agy: a new agy
  session that gets a message gets its `agy-<id>` name and syncs; a new
  session with no message stops; the tick keeps a young empty session and
  stops an old one; the tick keeps an empty session with an attached client;
  the remote command of a host with agy.

## Changes to other documents

- Agy sessions spec: "Later parts", item 3, refers to this spec; remove the
  non-goal "A choice of harness in `hyperspace attach --new`".
- Attach new session spec: `--harness` in "Command", and the harness step in
  "In the list".
- Remote attach spec: `harnesses` in "What a host sends".
- Main spec: `harnesses` in the row of `PUT /hosts/self`.
- `docs/deploy.md`: the harness question of `hyperspace attach --new`.

## Open questions

None. The open question about `/clear` in a managed agy process (H-4) has its
answer in the [agy clear spec](2026-12-11-agy-clear.md).

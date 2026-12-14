# Hyperspace: start a new session from the attach list

Status: accepted. Date: 2026-12-03. This spec extends the
[attach spec](2026-11-29-attach.md) and the
[remote attach spec](2026-12-01-remote-attach.md), and uses their terms. It
also uses the terms of the [launch spec](2026-11-10-launch.md) and the
[direct launch spec](2026-11-30-direct-launch.md).

## Problem

`hyperspace attach` connects the terminal to a session that is open. To start
a new session and then attach to it, the user must run
`hyperspace launch --wait "<prompt>"`, copy the session id, and then run
`hyperspace attach <sid>`. The launch needs a first message, so the user must
write it on the command line, not in Claude Code.

The "Later" section of the attach spec has this item: a key in the list that
starts a session and then attaches to it.

Also, an attach that must resume a session fails when Claude Code does not
trust the workspace of the session (A-5). The user must then run `claude` in
that directory, accept the trust prompt, and try again.

## Goals

- In the list, a key starts a new background session on this host, or on a
  host that remote attach can reach, in a workspace that the user selects. The
  command then attaches to it. The command line has the same function.
- The new session starts with no first message. The user types the first
  message in Claude Code.
- A new session that gets no message leaves no job.
- When Claude Code does not trust the workspace, the user gets the trust
  dialog of Claude Code, for a new session and for a resume from the list.

## Non-goals

- A new session through the launch queue of the server. A launch needs a
  prompt and the `launch` scope. Also, the attach of a remote session finds
  the session on the server, and the server knows a session only after its
  first message (N-2).
- Options for each new session (model, effort, name). The launcher options of
  the host apply. See "Later".
- A trust dialog for a wake or a launch. The launcher has no terminal.
- An origin link. A person starts the session, not a session.

## Facts

Measured with Claude Code 2.1.301 on 2026-12-03, with a temporary
`CLAUDE_CONFIG_DIR`:

- **N-1.** `claude --bg` with no prompt starts an idle job, and exits with
  status 0 after about 20 seconds. It prints
  `backgrounded · <short> (idle — send a prompt to start)`. The job state has
  `sessionId` and `resumeSessionId` equal to the new session id, and
  `needs: "send a prompt to start"`. The registry record of the process has
  `status: "idle"`.
- **N-2.** The SessionStart hook of the job runs, with `source: "startup"` and
  a `transcript_path`. The transcript file does not exist. After
  `claude attach <short>` and Ctrl+Z with no message, the transcript file
  still does not exist. Thus the hooks send no status and the sync uploads
  nothing: the server does not know the session. The idle stop of the launcher
  gets `NotFound` for the session, so it never stops the job.
- **N-3.** In a directory that the user did not trust, with no terminal,
  `claude --bg` exits with status 1 and prints `Workspace not trusted. Run`,
  then the command to run in the directory once. It makes no job.
- **N-4.** In the same directory, with a terminal on standard input and
  standard output, `claude --bg` first shows the trust dialog of Claude Code.
  After "Yes, I trust this folder", it starts the job and prints the same line
  as in N-1. After "No, exit", it exits with status 1 and makes no job.
- **N-5.** The run of N-3 fails in about 1 second, and it does not start the
  Claude Code daemon. Thus, if no daemon runs, the second run of "Trust"
  starts it. In that case too, the runner of "Trust" got the exit of
  `claude --bg` at once.

## Command

`hyperspace attach --new [--host H] [--workspace W]`

- It starts a new session (see "The start on this host" and "The start on a
  different host"), and then attaches to it. When Claude Code ends, the
  command removes the job if the session got no message (see "Cleanup"), and
  exits.
- `--host` selects the host. With `--workspace` and no `--host`, the start is
  on this host. With neither, the command asks for both, as the list does (see
  "In the list").
- `--workspace` is an absolute path on that host.
- `--harness` selects the harness of the session, and the list asks for the
  harness after the host (see the
  [attach new harness spec](2026-12-11-attach-new-harness.md)).
- `--new` cannot have a session argument. `--host` and `--workspace` need
  `--new`. `--new --no-remote` with a `--host` that is not this host is an
  error. These errors give exit status 1.
- The command needs a terminal. With no TTY, it exits with status 2.

## In the list

The key `n` starts a new session. The footer shows `n new`. The command ends
the list screen, as for an attach. It asks for the host and the workspace with
a typeahead selector (see "The selector"), and asks its other questions in the
terminal.

1. **Host.** If remote attach can reach no other host, the command uses this
   host and does not ask. Else it shows this host first, then each host that
   has a usable way (remote attach spec, "Selection"), in name order, with the
   way.
2. **Workspace.** The paths on the selected host:
   - for this host, the current directory first;
   - then the workspaces of the leases that the host holds, from the open
     sessions of the list, the session with the latest append first, with no
     duplicate paths. For this host, only paths that are directories here.

   The user can also type a path (see "The selector"). It must be an absolute
   path. On this host, it must be a directory, and `~` is the home directory.

3. **Start.** The start takes about 20 seconds (N-1), so the command first
   prints `Starting a session in <W> on <H>…`.
4. **Attach.** As for a job that runs (attach spec, "Actions").
5. **Return.** After the cleanup, the list shows again. A session that got a
   message shows after its first sync. The list asks the server again at once,
   and puts the cursor on the session if it is there.

An error in a step shows in the list, as an error of an action does.

### The selector

The selector uses the whole screen. It shows the question, the typed text, and
the rows that match the text. The first row is selected at the start, so Enter
with no text selects this host or the current directory.

- A row matches when the characters of the text are in the row, in sequence,
  as in fzf. Lower case text matches either case. The rows with adjacent
  characters and with characters at the start of a word or a path part show
  first. Rows with the same score keep the sequence of step 1 or step 2.
- A row can have a note in grey after its text, for example `this host`. If
  the text does not match the row, it can match the note. A session row shows
  the title of the session, and its short id as the note (projects spec, "The
  attach list").
- For the workspace, text that starts with `/` or `~` is a path. The typed
  path is then the first row, so that Enter selects what the user typed. The
  matches follow it. On this host, the directories that start with the path
  are rows too. A hidden directory shows only if the typed name starts with a
  dot.
- Up and Down (or Ctrl+P and Ctrl+N) move the selection. Tab puts the selected
  row in the text, with a slash at the end for a path. If the typed path is
  selected, Tab uses the first row after it.
- Enter selects the row. If the client rejects a typed path or a directory,
  the reason shows on the screen, and the user can change the text.
- Backspace removes a character, Ctrl+W removes the last word or path part,
  and Ctrl+U removes all the text. Esc goes back to the list.

## The start on this host

1. The command does the checks of a direct launch (direct launch spec, "When
   the command uses a direct launch" and "The start", step 1), but it needs no
   prompt. With `launches = false`, it starts nothing. The workspace must be
   an absolute path of a directory that exists. At the `max_sessions` limit,
   it starts nothing and shows the limit.
2. It runs Claude Code in the workspace, with the launcher options
   (`launcher_claude_args`), with no prompt and no environment marker:

   ```
   claude [launcher options] --bg
   ```

   It uses the runner of "Trust", so that the user can accept the workspace.

3. It reads the job id from its own output, and reads the job state, as the
   launcher does after a launch (launch spec, "Which session a launch made").
   The line of an idle job has a note in parentheses after the job id (N-1).
   The real path of the job's `cwd` must be the real path of the workspace.
4. It records the job in local state as a new empty job:
   `new_job:<source id>:<short>`, with the session id and the time. The source
   id is the id of the config directory, as in the other launcher keys.
5. It runs `claude attach <short>`.

The command does not run `claude --bg` again after step 2, except for the
second run of "Trust". The results:

| Result                                        | The command                                                |
| --------------------------------------------- | ---------------------------------------------------------- |
| Job id found, `cwd` agrees                    | Attaches.                                                  |
| `claude` exits with an error and makes no job | Shows the first line of its output. No attach.             |
| No job id, or no job state, or other `cwd`    | Shows the job id if it has one, and the reason. No attach. |
| `claude` does not exit in time                | As for no job id.                                          |

## The start on a different host

The command runs the start on the other host, through the way of remote attach
(remote attach spec, "How it works"). Only the remote command changes:

```
<client> attach --no-remote --new --workspace=<W>
```

On the other host, this command does the steps of "The start on this host",
the attach and the cleanup, with the credential and the configuration of that
host. When it ends, `ssh` or `kubectl` ends, and the local list shows again.

The confirmation of the way is the same as for a remote attach (remote attach
spec, "Confirmation"). A way that the user confirmed for an attach needs no
new confirmation for a start.

The local command checks `<W>` before it puts it in the command: an absolute
path, at most 4096 characters, with no control characters. It gives the path
as one argument after `--workspace=`, so that the path cannot be an option.
For SSH, the remote command line quotes it, as it quotes the session id now.
The remote command checks that the path is a directory.

A client on the other host that does not know `--new` exits with status 2 (an
argument error). For a non-zero exit status of a remote start, the list shows
the status, and tells the user that the client on that host can be too old for
`attach --new`.

## Cleanup

A new session that gets no message has no transcript and no server record
(N-2), so no list and no idle stop shows or stops it. Thus the command removes
its job.

When `claude attach` ends, the command removes the job with
`claude rm <short>` only if all of these are true:

- The job state has `sessionId` equal to the new session id, and
  `resumeSessionId` equal to it or absent. (After a `/clear` or a `/resume` in
  the job, the job continues a different session. The command must not remove
  that session's job.)
- The job has no worktree.
- This host has no transcript of the new session.
- No client is attached to the job (`attached`, as for the idle stop). The
  user can attach from a different terminal.
- The process of the job is not in a turn: it has no process, or its registry
  status is `idle`.

When the job is gone, or when the session has a transcript or is no longer the
session of the job, the command removes the `new_job` record. The job is then
a normal session: its first sync tells the server about it. When an attached
client or a turn keeps the job, or when `claude rm` fails, the record stays
for the next check.

The command can end before the cleanup, for example when an SSH connection
breaks. Thus the launcher, at each tick, and `hyperspace attach`, when it
starts, check the `new_job` records of the host. For a record older than 10
minutes, they do the same checks, and remove the job if all are true. They
remove a record whose job is gone, or whose session has a transcript.

## Trust

The attach command runs `claude --bg` through a runner that can show the trust
dialog. It uses this runner for a new session, and for the resume of a session
with no job (attach spec, "Resume with no first message"). The launcher's
`resume` already takes a runner (`run_claude`), so the attach command gives
this runner to its launcher.

1. The runner runs `claude --bg` with no terminal, as the launcher does now.
2. If the exit status is not 0, the output has `Workspace not trusted` (N-3),
   and standard input and standard output are terminals, the runner prints
   that Claude Code does not trust the workspace and asks now. It then runs
   the same command again, on a pseudo-terminal that it connects to the
   terminal of the user. Claude Code shows its trust dialog (N-4). The runner
   copies the output to the terminal and keeps it.
3. It removes the terminal escape sequences from the output that it kept, and
   gives the exit status and the output to its caller, as in step 1. The
   caller reads the job id as before.

The second run is safe, because the first run made no job (N-3). For the
launcher's `resume`, the two runs are one call of `run_claude`, so they count
as one resume.

During the second run, the runner puts the terminal in raw mode, gives the
pseudo-terminal the size of the terminal, and sets the terminal back after the
run. The change to raw mode discards the keys that the user pressed before, so
that an earlier Enter cannot select "No, exit", the default row of the dialog.
The runner waits for the process to exit, not for the end of the output,
because a daemon that the run starts can keep the pseudo-terminal open (see
`run_bg` and N-5).

If the user selects "No, exit", Claude Code makes no job (N-4). The output is
then the dialog, so the runner gives
`no job after the trust dialog of Claude Code (status 1)` as the output, and
the command does not attach.

A remote start or a remote resume gets the dialog too, because the remote
command runs in a terminal (`ssh -t`, `kubectl exec -it`).

Wakes and launches do not change. The launcher has no terminal, so it cannot
show the dialog. Their resume fails, and the log gives the reason.

## Security

- A host that holds a lease sent its workspace with its own credential, so the
  workspaces in the list of step 2 are not trusted. The user sees the path and
  selects it. The client checks it, and gives it as one argument (see "The
  start on a different host"). The remote command checks that it is a
  directory.
- A new session gets the launcher options of its host, as a launch and a
  direct launch do. The user starts the session, so this gives the user no new
  power.
- `--new` through a way gives no more access than a remote attach: with the
  way, the user can already run `claude` on that host.
- Data from the server cannot start a session. The user must press `n` and
  select a host and a workspace.

## Compatibility

- No change to the server or to the protocol. No new capability.
- An old client on the other host: see "The start on a different host".

## Changes to other documents

- Attach spec: remove "A new session from the list" from "Later"; add `--new`
  to "Command" and `n` to the keys; A-5 refers to "Trust" in this spec.
- Remote attach spec: the remote command can be
  `attach --no-remote --new --workspace=<W>`.
- `docs/deploy.md`: `hyperspace attach --new`.

## Decisions

Recorded on 2026-12-03:

- A new session from the list starts with no first message (N-1). The user
  types the first message in Claude Code. The list does not use the launch
  queue of the server.
- A start on a different host runs on that host, through the way of remote
  attach.
- The user selects the workspace from the lease workspaces of the host, or
  types a path.
- The host and the workspace questions use a typeahead selector, not numbered
  rows (2026-12-11).
- When the attach ends, the command removes the job of a new session that got
  no message.
- The attach command shows the trust dialog of Claude Code, for a new session
  and for a resume.

## Later

- Model, effort and name for a new session: options of `--new`, and fields in
  the list.
- A client version in the host record, so that the list does not offer `n` for
  a host with a client that is too old.

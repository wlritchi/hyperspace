# Hyperspace: direct launch on the caller's own host

Status: accepted. Date: 2026-11-30. This spec extends the
[launch spec](2026-11-10-launch.md) and uses its terms, and those of the
[main spec](2026-10-12-hyperspace.md). The
[follow-ups spec](2026-11-30-followups.md) changed the link of the new session
from `links.parent` to `links.origin`.

## Problem

`hyperspace launch` needs a credential with the `launch` scope, also for a
launch on the caller's own host. A workstation credential often has only
`append`, `read` and `grant`. A session on such a host cannot use Hyperspace
to start a session for a follow-up task. It can run
`claude --bg -- "<prompt>"`, and the hooks back up the new session as usual.
But the new session then has no origin link, and the caller must find the
session id in the output of Claude Code itself.

The server must not accept a launch without `launch`, also when the target is
the caller's host. The server records a launch, and a launcher acts on it
later: a launcher in runner mode or with `--stay`, or the next launcher of the
host if the local pass did not start it. If the server accepted a launch
without `launch` for the caller's host, a person with a stolen `append`
credential could put a prompt in the queue, and the launcher of that host
would run it with the credentials of the host. The server knows the host only
from the credential, so a rule that accepts only the caller's own host does
not stop this. `launches = "own"` has the same limit.

A local launch does not need the queue. The command runs on the target host,
and it can start the session itself, as `claude --bg` does. Only the origin
link goes to the server, and it is session metadata, which `append` already
uploads.

## Goals

- In a session, a command starts a new session with a prompt on the same host,
  with a credential that does not have `launch`.
- The new session records the session that started it as its origin.
- The command prints the new session id when it exits.
- A stolen credential without `launch` cannot start a session on any host.
- No change to the server.

## Non-goals

- A launch on a different host without `launch`.
- A server record of a direct launch.
- A limit on the permissions of the new session. A direct launch uses the
  launcher options, as a launch does. A caller that can run
  `hyperspace launch` with no prompt from the user can also run `claude --bg`
  with no prompt from the user.

## When the command uses a direct launch

`hyperspace launch` makes a direct launch when these are both true:

- The target is this host: the command has no `--host`, or `--host` is the
  host of the configuration.
- The credential does not have the `launch` scope (`scopes` in `GET /whoami`).

Else the command sends a launch request, as the launch spec says ("Client").
Thus a credential with `launch` keeps the server path, also for a local
launch. Runners, their validation, and `launches = "own"` continue to use that
path.

The setting `launches` applies as for a local launch: with `false`, the
command does not start a session, and it exits with an error. With `true` or
`"own"`, it makes the direct launch.

## The start

1. The command checks the request. The prompt must not be empty. The workspace
   (`--workspace`, else the current directory) must be an absolute path of a
   directory that exists. The command counts the Claude Code processes on the
   host as the launcher does. At the `max_sessions` limit, it starts nothing
   and exits with an error. The limit is the limit of the launcher that runs
   on the host. If no launcher runs, it is the limit in the command's
   configuration. The local pass does the same (launch spec, "Client").
2. It starts Claude Code in the workspace, with the launcher options
   (`launcher_claude_args`), and the request options over them, as for a
   launch:

   ```
   claude [launcher options] [--model=M] [--effort=E] [--name=N] \
     --bg -- "<prompt>"
   ```

   The command adds no environment marker (see "No environment marker"). The
   environment of `claude` is the one that the launcher gives: it has no
   session variables of the caller.

3. It finds the new session id from the output of its own `claude --bg`, and
   checks the workspace of the job, as the launcher does (launch spec, "Which
   session a launch made").
4. In a Claude Code session (`CLAUDE_CODE_SESSION_ID`), it saves the current
   session as `links.origin` in the local state of the new session (see the
   [follow-ups spec](2026-11-30-followups.md), "Client", for a background
   job), as the launcher does for a launch, but with no `links.launch`. The
   sync of the new session keeps the link in each metadata upload (launch
   spec, "Origin and parent"). Only the session metadata holds the link, so
   this does not need the capability `session-origin`.
5. It prints the session id.

The SessionStart hook of the new session can sync before step 4. Then the
first metadata upload has no origin, and the next upload with transcript data
has it, at the end of the first turn at the latest. Metadata is "the latest
event wins", so the server then shows the link.

The command does not start Claude Code again after step 2, for any result:

| Result                                         | The command                                                                          |
| ---------------------------------------------- | ------------------------------------------------------------------------------------ |
| Session id found                               | Saves the origin link, prints the session id, exit code 0.                           |
| `claude` exits with an error and makes no job  | Prints the first line of its output, exit code 1.                                    |
| No session id (no job id, no state, other cwd) | Prints the job id if it has one, and that the session can run, exit code 1. No link. |
| `claude` does not exit in time                 | As for no session id.                                                                |

## No environment marker

The launcher puts the launch id and the origin in the `env` of `--settings`,
so that the hook of the new session can report the link (launch spec, "The
environment marker"). The tools of the new session get the same environment. A
`claude --bg` or a `/background` copy that the session starts gets its own job
directory, so the hook check accepts it, and it reports the same origin. If
that `claude --bg` starts the Claude Code daemon, the daemon keeps the
variables, and each later background job on the host reports them.

For a launch, the launch id limits this. The server links one session to a
launch, and gives `409` for a second one. Then the sync of that second session
removes its `launch`, `origin` and `parent` links. A direct launch has no
launch id, so nothing would remove a wrong origin. A wrong origin puts the
session in the "started sessions" of a session that did not start it.

Thus a direct launch has no marker. Only the command links the session, from
the output of its own `claude --bg`. If the command cannot read that output,
the session has no origin, and the command tells the caller.

## Output

- Standard output: the session id, with or without `--wait`. The start is
  complete when the command exits, so `--wait` has no effect.
- Standard error: `direct launch: no launch record`, so that the caller does
  not look for a launch id.
- `--json`: `{"state": "started", "host": "<host>", "session": "<id>"}`. When
  the start fails, `state` is `failed`, with `reason`, and `job` if the
  command found one. The object has no `launch`.

`--show` and `--cancel` need a launch id. A direct launch does not change
them.

## What a direct launch does not have

| Launch feature                                 | Direct launch                                               |
| ---------------------------------------------- | ----------------------------------------------------------- |
| Launch id, `--show`, `--cancel`                | None. The command gives the result when it exits.           |
| The state `failed` with a reason on the server | The command prints the reason.                              |
| `request`, to send a lost request again        | No request goes to the server before the start.             |
| The server checks that the origin exists       | No check. The origin is the caller's current session.       |
| A read grant to the caller                     | Not necessary: a host can read its own sessions.            |
| `links.launch`                                 | None. `links.origin` alone shows that a session started it. |

## Security

- A direct launch does only what the host can already do: start `claude`,
  write its local state, and upload metadata with `append`. A stolen
  credential gets nothing new, because the server does not change.
- The rules of the `launch` scope do not change.
- In a session, a direct launch is a command, as `claude --bg` is, and the
  same permission rules apply. A user who lets sessions run
  `hyperspace launch` with no prompt lets them start sessions, with or without
  `launch`.

## Changes to other documents

- Launch spec, "Client": the direct launch, for a local launch with a
  credential that does not have `launch`. "Decisions": the rule that a local
  launch has no start path of its own applies only to a credential with
  `launch`. "Later", "A note to the origin": the note uses `links.origin`, so
  that it applies to each started session, with or without a launch.
- `docs/deploy.md`, "The `launch` scope": a host without `launch` can start
  sessions on itself.

## Decisions

Recorded on 2026-11-30:

- The server path keeps the `launch` scope, also for the caller's own host,
  because a stolen credential identifies as its host.
- A direct launch occurs only when the credential does not have `launch`. A
  credential with `launch` uses the server path, so that one path starts
  launches on runners and in their validation.
- A direct launch has no environment marker. The command links the origin from
  the output of its own `claude --bg`.
- `launches = false` also stops a direct launch.
- A direct launch uses the launcher options. It does not use the permissions
  of the caller.

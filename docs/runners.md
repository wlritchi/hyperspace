# Hyperspace on container runners

A runner is a container (for example, a Kubernetes Deployment) where an agent
runs, with a stable name and a workspace on a persistent volume. See "Hosts"
in the [spec](specs/2026-10-12-hyperspace.md). This guide assumes that the
server runs (see [deploy.md](deploy.md)).

## Requirements

- The workspace (the agent's working directory) is on a persistent volume.
- The runner has a stable name. Pod names change at each restart, so set it
  with `HYPERSPACE_HOST`.
- The harness config directory (`~/.claude`) can be on a persistent volume,
  but it does not have to be (see "At boot").

## The image

Add the client and the plugin to the runner image, from one checkout of a
release, so that the plugin's hooks match the client that they call:

```dockerfile
RUN git clone --filter=blob:none https://github.com/wlritchi/hyperspace /opt/hyperspace \
    && git -C /opt/hyperspace checkout --detach X.Y.Z \
    && uv tool install /opt/hyperspace/client \
    && claude plugin marketplace add /opt/hyperspace \
    && claude plugin install hyperspace@hyperspace
```

Keep the checkout in the image: the marketplace registration and the client's
`hyperspace-protocol` dependency refer to it. The clone needs its history and
tags, because the client takes its version from the latest `client-v` tag.

## Credential and environment

Create a credential for the runner (see deploy.md), with `--read granted`, and
put the token in a Secret:

```sh
kubectl -n agents create secret generic agent-1-hyperspace --from-literal=token='<token>'
```

```yaml
env:
  - name: HYPERSPACE_URL
    value: https://hyperspace.example.com
  - name: HYPERSPACE_TOKEN
    valueFrom:
      secretKeyRef:
        name: agent-1-hyperspace
        key: token
  - name: HYPERSPACE_HOST
    value: agent-1
```

## At boot: the launcher

The entrypoint runs `hyperspace launcher --stay --resume-held` as its main
process, in the runner's workspace, in place of its own supervisor. See
"Launcher" in the [session status spec](specs/2026-10-15-session-status.md),
and the [launcher options spec](specs/2026-12-02-launcher-options.md).
`--stay` keeps the launcher up, makes it wait for the server at its start, and
makes it act on launches. `--resume-held` makes it restore and resume the
sessions whose lease the runner holds. If the image has `agy` and `tmux`, the
launcher also runs agy sessions (see the
[agy sessions spec](specs/2026-12-11-agy-sessions.md)). It restores held agy
sessions too (see the [agy restore spec](specs/2026-12-11-agy-restore.md)), so
the conversations in `~/.gemini/antigravity-cli` come back after a restart.
The runner's setup must still give agy its login and trust its workspace: add
the workspace to `trustedWorkspaces` in
`~/.gemini/antigravity-cli/settings.json`. Hyperspace never changes that file,
and agy does not resume a session in a workspace that it does not trust. The
launcher:

1. Registers the host. If the server or the proxy is not available, it waits
   and tries again, from 5 seconds to at most 5 minutes between tries. A
   permanent error stops it at once with an error: a bad credential
   (`unauthorized` or `forbidden`), a proxy that refuses its credential or
   authentication method (HTTP `407`, or a SOCKS refusal), no server URL, a
   token with a space or a control character, or a local error in the request,
   for example a redirect loop.
2. Restores each session whose lease the runner holds and that has no local
   copy (the same as `hyperspace restore --held`). If the server is not
   available, or a restore fails, the launcher tries again at later ticks,
   after 1, 2, 4 minutes and so on, to at most one hour between tries, until a
   restore has no failure. A session resumes after its restore. A session with
   an unfinished restore (its teleport request is not confirmed) does not
   resume until a retry completes the restore.
3. Resumes each held session that needs a process: a session that was
   `working` when the runner stopped, and a session that is `waiting` for an
   event that only its process can receive (`wake: local`). It runs
   `claude <args> --bg --resume <session id> <message>` in the session's lease
   workspace (where it started on the runner), after it checks that the
   session does not run. Claude Code refuses to start in a directory that the
   runner does not trust, and the resume then puts the session back in its own
   last directory, for example a worktree. Then, before `claude --bg`, it
   removes a stopped job record of the session with `claude rm` (the
   transcript stays), because with a record and `<args>` Claude Code continues
   the session under a new id. If `claude rm` fails, the session does not
   resume, and the launcher tries again later (see the wake spec for a job
   that `claude rm` cannot remove while no daemon runs). A job with a worktree
   stays, and resumes with no `<args>`, with its saved options. In `<args>`,
   the launcher replaces an `--effort` with the effort level of the session's
   last turn, because `claude --resume` does not take the effort level from
   the transcript. It takes the model from the transcript, unless
   `ANTHROPIC_MODEL` or a `--model` in `<args>` replaces it. In the saved
   options of a job with a worktree, it writes `<args>` (for example, a
   changed channel), and the model and the effort level of the last turn. It
   holds the session's sync lock from these checks until `claude --bg`
   returns, and it does not resume a session while a sync or a restore of it
   runs. If the session changed during the hold, the launcher then starts a
   checkpoint. It does not resume a session that the server shows as `live` on
   any host, also on the runner itself (for example from a different harness
   config directory). The message tells the agent that the runner restarted,
   and that its crons, Monitors and background tasks stopped. `claude --bg`
   returns before the job's process starts, so the launcher then reads the
   job's `state.json` for at most 10 seconds. If the job failed at its start,
   the launcher logs the job's `detail` and counts the resume as a failed
   resume.
4. Does not resume a `done` session. Resumes a session that is `ready`,
   `waiting` with `wake: message`, or that has no status only for a pending
   wake request (see "Wakes"). Sessions from before the session status feature
   have no status until the backfill gives them one
   (`hyperspace backfill-status`).
5. Each minute: sends the heartbeat, closes the background jobs of `done`
   sessions with `claude rm`, and resumes again a held session that needs a
   process and does not run. It resumes one session at most 5 times in an
   hour. At that limit, it logs an error, and the session stays stopped for
   the rest of the hour. It does not resume while 10 Claude Code processes run
   on the runner (`HYPERSPACE_LAUNCHER_MAX_SESSIONS`), so that many wakes at a
   time do not use all of the pod's memory. It logs a warning, and the resume
   waits until a process stops.
6. At each tick, stops the process of an idle background job with
   `claude stop <job>`: a `done` session after 2 minutes, and a `ready`
   session or a session that waits for a message (`waiting`, wake `message`)
   after 65 minutes (`HYPERSPACE_IDLE_STOP_MINUTES`, 0 turns it off). The idle
   time starts when the turn of the job ends. While a background task or a
   Monitor runs, the job is not idle. A session that is `working` or waits
   with wake `local`, or that has a cron or a scheduled wakeup, never stops.
   The job stays: a wake resumes it (see "Wakes"). Step 3 resumes only a
   session that is `working`, or `waiting` with wake `local`. A session that
   the idle stop stopped has a different status, so only a wake resumes it. A
   launcher without `--stay` does not stop a session that waits for a message,
   because it can exit before the wake comes (see "Idle stop" in the session
   status spec).

With `--stay`, the launcher never stops when no session runs. A runner with no
session that needs a process runs only the launcher.

The SessionStart hook also starts a launcher if none runs, with no options, on
each host. If a session starts on the runner before the entrypoint's launcher
(for example a probe with `claude -p`), the entrypoint's launcher takes the
lock over: the other launcher stops at its next tick (see "The launcher lock"
in the session status spec). The runner's job is to keep its own launcher up.

### From `--runner`

`hyperspace launcher --runner` still works. It is the same as
`--stay --resume-held`, and it logs a warning that it is deprecated. To
migrate, replace it with `--stay --resume-held` in the entrypoint, and remove
`HYPERSPACE_HOST_KIND` from the environment. The client ignores
`HYPERSPACE_HOST_KIND`, and the launcher warns about a `host_kind` in
`config.toml`.

The image must provide:

- The client and the plugin (see "The image"), and `claude` on the `PATH` (or
  `HYPERSPACE_CLAUDE`).
- The environment of "Credential and environment", and the Claude Code options
  for each resume as a JSON list in `HYPERSPACE_LAUNCHER_CLAUDE_ARGS`. The
  launcher sets some options itself and refuses a list that contains one of
  them, also in the `--option=value` form: `--bg`, `--background`, `--resume`,
  `-r`, `--continue`, `-c`, `--fork-session`, `--session-id`, `--print` and
  `-p`. It also refuses a bare `--` and a group of short options such as
  `-pc`, because these can hide a refused option. The launcher puts its first
  message after the list, so the last option in the list cannot be an option
  that takes a list of values, for example `--add-dir`, `--allowed-tools`,
  `--mcp-config` or `--dangerously-load-development-channels`, also in the
  `--option=value` form: that option would take the message as a value. Put an
  option that takes no list of values after it. Do not put `--name` in the
  list: the list applies to each session that the launcher resumes. Do not put
  `--model` in the list, and do not set `ANTHROPIC_MODEL`: each of them
  replaces the model that the session's transcript gives. Give a fresh session
  its model with `--model` at its start, or with `model` in the settings. For
  example:

  ```yaml
  - name: HYPERSPACE_LAUNCHER_CLAUDE_ARGS
    value: >-
      ["--dangerously-load-development-channels",
       "plugin:subspace@subspace",
       "--agent", "claude"]
  ```

- An entrypoint that starts in the workspace and then runs the launcher:

  ```sh
  cd "$WORKSPACE_DIR"
  rm -f "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"/sessions/*.json
  exec hyperspace launcher --stay --resume-held
  ```

  The `rm` removes the live-session registry of Claude Code. The registry
  stays on a persistent config directory after the container stops. Claude
  Code 2.1.301 counts a record from an earlier container as a live process, so
  `claude --bg --resume` of its session starts a copy. No process of an
  earlier container runs in a new container, so the removal is safe. The
  launcher does not resume a session that has such a record. It logs an error
  with the file names.

### Wakes

When a message arrives for a stopped session, subspace sends a wake to the
server, and the server records a wake request on the session. At its next
tick, the launcher resumes each held session that has a pending request and
does not run, whatever its status, with a first message that says that
messages arrived. The relay in the resumed session then connects to subspace
and delivers the messages. Thus the channel that relays subspace messages must
be in `HYPERSPACE_LAUNCHER_CLAUDE_ARGS`, as in the example above; without it,
the resumed session does not get its messages. The launcher tells the server
that it acts on wakes in each heartbeat, so subspace gets the verdict `waking`
while the runner is up, and `queued` while it is down. See the
[wake spec](specs/2026-10-28-wake.md).

## At boot, with your own supervisor

If the entrypoint keeps its own supervisor, the plugin's hooks still back up
the sessions. The SessionStart hook also starts a launcher with no options. It
sends heartbeats and acts on wakes while sessions run, and it stops 10 minutes
after the last session stops. It does not restore or resume held sessions, and
it does not act on launches. With `HYPERSPACE_LAUNCHER=off`, no launcher
starts, the runner sends no heartbeats, and its sessions show liveness
`unknown`. Two rules keep leases correct across restarts:

1. If the harness config directory does not persist, restore the sessions
   whose lease the runner holds before the agent starts:

   ```sh
   hyperspace restore --held
   ```

   Each session goes back to the workspace where it ran.

2. If the entrypoint resumes background sessions (for example, from
   `~/.claude/jobs/*/state.json`), resume only sessions whose lease this
   runner holds. A session that was teleported away must not start again:

   ```sh
   holder="$(hyperspace show "$session_id" --json | jq -r '.state.lease.host // ""')"
   [ "$holder" = "$HYPERSPACE_HOST" ] && claude --resume "$session_id"
   ```

## Teleports to and from a runner

A workstation or another runner sends a session with
`hyperspace teleport <session id> --to agent-1`, which also grants it to the
runner. On the runner, `hyperspace restore <session id>` in the target
workspace takes the lease. To send a session from a runner, run
`hyperspace teleport` there after the session stops.

## Attach from a workstation

`hyperspace attach` on a workstation can connect to a session of the runner
with `kubectl exec`. At registration, the runner sends its namespace, its pod
name and, if set, its container. Give it these values with the downward API,
if the service account token is not mounted:

```yaml
env:
  - name: POD_NAME
    valueFrom: { fieldRef: { fieldPath: metadata.name } }
  - name: POD_NAMESPACE
    valueFrom: { fieldRef: { fieldPath: metadata.namespace } }
  - name: HYPERSPACE_K8S_CONTAINER
    value: agent # only for a pod with more than one container
```

The user on the workstation needs the `create` permission on `pods/exec` in
that namespace. The pod name changes at each restart. To use a stable name,
set `pod = "deploy/<name>"` in `[attach.hosts.<host>]` on the workstation (see
[deploy.md](deploy.md)).

## Start a session

From a client with the `launch` scope, run:

```sh
hyperspace launch --host runner-1 --workspace /workspace --wait "Review the changes"
```

Use this command instead of a command inside the runner container. The
launcher claims the request and starts one new session. `--wait` prints its
session id. In a Claude Code session, the new session records the current
session as its origin.

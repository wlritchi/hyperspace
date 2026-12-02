# Launcher options in place of the host kind

## Problem

Each host has a kind today: `host_kind` in `config.toml` or
`HYPERSPACE_HOST_KIND`, with the values `workstation` and `runner`. The kind
is not a good fit for the domain. A host is a place where sessions run, and
what its launcher does is a decision of the deployment, not a type of the
host.

The kind has one effect: the SessionStart hook starts a launcher only on a
`workstation`. The client also sends the kind in `PUT /hosts/self`, and the
server stores it, but no code reads it after that. The behaviors that people
think of as "runner behavior" come from the launcher option `--runner`, not
from the kind.

This spec removes the kind. Each behavior of `--runner` becomes a separate
launcher option, or a behavior of every launcher.

## What the user decided

On 2026-12-01.

1. **No host kind.** The client has no `host_kind` setting, and no code path
   reads a host kind. The SessionStart hook can start a launcher on each host,
   also on a runner whose launcher stopped. It is the runner's job to keep its
   own launcher up.
2. **Restore and resume of held sessions** is an opt-in on the launcher:
   `--resume-held`.
3. **Wakes** work on each host: each launcher acts on wakes while it runs.
4. **Idle stop.** The launcher stops idle sessions at 65 minutes when a wake
   can start them again. A launcher without `--stay` exits when no session
   runs, so only a launcher with `--stay` stops an idle session that waits for
   a message.
5. **The retry of the first connection** comes with `--stay`.
6. **Launches** stay with `--stay`.
7. **`--runner`** stays as an alias of `--stay --resume-held`, with a
   deprecation warning.
8. **The `kind` field** of `PUT /hosts/self`: the server accepts and ignores
   it. The client sends a fixed value so that older servers accept the
   request.

## Launcher options

| Behavior                                                                    | Each launcher | `--stay` | `--resume-held` |
| --------------------------------------------------------------------------- | ------------- | -------- | --------------- |
| Heartbeat, sweep, close `done` jobs                                         | yes           |          |                 |
| Idle stop of `done` (2 minutes) and `ready` (`idle_stop_minutes`) sessions  | yes           |          |                 |
| Act on wakes (send `wakes: true`)                                           | yes           |          |                 |
| Idle stop of `waiting` sessions with wake `message` (`idle_stop_minutes`)   |               | yes      |                 |
| Act on launches (send `launches: true`, if `launches` permits)              |               | yes      |                 |
| Do not exit when no session runs                                            |               | yes      |                 |
| Wait and try again when the server is not available at the start            |               | yes      |                 |
| Take the launcher lock from a launcher without `--stay` (see "The lock")    |               | yes      |                 |
| Restore the held sessions at the start (`restore --held`, with its retries) |               |          | yes             |
| At each tick, resume held sessions that are `working` or `waiting` `local`  |               |          | yes             |

- The options are independent. `--resume-held` without `--stay` is valid: the
  launcher restores and resumes, and exits when no session runs.
- `--runner` is the same as `--stay --resume-held`. The launcher logs a
  warning that the option is deprecated and gives the new options. A later
  major release can remove it.
- A runner's entrypoint runs `hyperspace launcher --stay --resume-held` in the
  runner's workspace. A workstation can run `hyperspace launcher --stay` from
  a service manager, as today.
- The launcher that the SessionStart hook starts has no option. It acts on
  wakes while it runs. It does not act on launches, and it does not stop an
  idle `waiting` session.

### Wakes on each launcher

Each launcher lists its held sessions with `wake=pending` at each tick, and
resumes a session for a pending wake (wake spec, "When a held session needs a
process"). It sends `wakes: true` in each heartbeat, so the server gives the
verdict `waking` while it runs. Its last heartbeat clears the mark, so the
verdict is `queued` after it exits. A queued wake stays pending, and the next
launcher of the host acts on it, for example the launcher that the next
SessionStart hook starts.

A launcher with `--resume-held` lists its held open sessions instead
(`open=1`), as runner mode does today, and that list also gives the pending
wakes.

A launcher that acts on wakes and not on launches sends `wakes: true` and no
`launches`. The server then clears the launch mark of the host (launch spec).
Thus the launch verdict for a host with only a hook's launcher stays `queued`,
as today.

### Idle stop

The table of "Idle stop" in the status spec changes in one row:

| Status                    | The launcher stops the process when                                     |
| ------------------------- | ----------------------------------------------------------------------- |
| `waiting`, wake `message` | The job is idle for `idle_stop_minutes`, and the launcher has `--stay`. |

A stopped `waiting` session continues only after a wake. A launcher without
`--stay` exits 10 minutes after the last session stops, and after that no
launcher acts on the wake until a session starts on the host. A launcher with
`--stay` is always there to act on the wake. The other rows do not change: a
`ready` session stops after `idle_stop_minutes` on each launcher, because it
waits for the user, and the user can attach it.

### The lock

The launcher lock stays: one launcher for each host and harness config
directory. The hook's launcher can now start on a runner before the
entrypoint's launcher, for example in a `claude -p` probe. The takeover of
"The launcher lock" in the [status spec](2026-10-15-session-status.md) covers
this: a launcher with `--stay` (also `--runner`) waits on the takeover lock,
and the hook's launcher sees it at its next tick and stops, with no last
heartbeat. Thus the entrypoint's launcher starts within one tick interval.

## The `kind` field

### Server

- `PUT /hosts/self`: `kind` is optional. The server ignores it, also a value
  that is not `workstation` or `runner`, and does not store it. Old clients
  send it, and they continue to register.
- `GET /hosts` and the response of `PUT /hosts/self`: the host records have no
  `kind`. The server removes `kind` from the records that older servers
  stored.

### Protocol

- `HostInfo` has no `kind`.
- No code uses `HostKind` and `HOST_KINDS`, but the package keeps the names. A
  released client imports `HostKind`, and an install of that client can get a
  newer `hyperspace-protocol`, because the client does not pin its version. A
  later major release of the protocol can remove them.
- `HostInfo` keeps `home`, `os` and `config_dirs`. The
  [remote attach spec](2026-12-01-remote-attach.md), when it is accepted, adds
  `client` and `reach`.

### Client

- The client sends `"kind": "workstation"` in `PUT /hosts/self` on each host,
  only because a server before this change refuses a request without a valid
  `kind`. The value has no meaning. A later release can remove it, when no
  server before this change is in use.
- `host_kind` in `config.toml` goes into the list of removed options: the
  launcher logs a warning that the client ignores it (main spec,
  "Configuration"). The client ignores `HYPERSPACE_HOST_KIND`.

## Compatibility

- **An old client and a new server.** The old client sends `kind`, and the
  server ignores it. Nothing else changes.
- **A new client and an old server.** The new client sends the fixed `kind`,
  and the old server stores it. No code reads it.
- **A runner image with `launcher --runner`** continues to work, with a
  deprecation warning in its log. On a runner where `HYPERSPACE_HOST_KIND` is
  `runner`, the hook now starts a launcher if none runs. If the entrypoint's
  launcher starts later, it takes the lock over (see "The lock").
- **A runner with `HYPERSPACE_LAUNCHER=off`** has no launcher and no
  heartbeats, as today. The hook does not start a launcher.
- **A workstation launcher without `--stay`** now acts on wakes while it runs.
  A message to a session whose lease the workstation holds, and that has no
  process, now resumes the session as a background job while some other
  session runs on the workstation. The relay must load as a channel (wake
  spec, "The relay").

No change is breaking, so the commits are `feat` and `fix`.

## Changes to other documents

- Main spec:
  - "Places: hosts and workspaces": a host has a name and attributes, no kind.
    Workstations and runners stay as examples of deployments.
  - The table of routes: `PUT /hosts/self` registers the host's attributes.
  - "Compatible protocol extensions": `kind` is optional and ignored.
  - "Configuration": no `host_kind`.
  - "Paging" (the list of commands that read every page): "the launcher with
    `--resume-held`", not "in runner mode".
  - "Plugin": the runner's Deployment has no `HYPERSPACE_HOST_KIND`.
- Status spec: "Idle stop" (the `waiting` row), "Launcher" (the list, the
  hook's launcher on each host, the lock takeover, the options in place of the
  modes), "Restart for a new version", and "Messages to a session".
- Wake spec: "Which launchers act on wakes" (each launcher), the verdict
  examples, "The first message", and "The relay".
- Launch spec: "Which launchers act on launches" (`--stay`), and the `queued`
  example.
- Direct launch spec: "a launcher with `--stay`".
- Follow-ups spec: "Idle stop" (the `waiting` row, and the modes).
- `docs/runners.md`: the entrypoint runs `launcher --stay --resume-held`; no
  `HYPERSPACE_HOST_KIND`; the migration from `--runner`.
- `docs/deploy.md`: the hook's launcher acts on wakes; `--stay` for launches
  and for the idle stop of `waiting` sessions; no host kind in the credential
  table (the scopes stay a convention for each deployment).

## Decisions

- No host kind. The options of the launcher say what a host does, and a host
  can change them without a new credential or a new registration.
- Each launcher acts on wakes, because a wake that the launcher does not act
  on waits until a launcher acts on it. A launcher that runs for a short time
  is better than none.
- Only `--stay` stops idle `waiting` sessions, because only a launcher that
  stays can act on the wake that starts such a session again.
- Only `--stay` acts on launches. A launch starts a new session with the
  host's credentials, and a host must opt in to it with a launcher that is
  always there.
- `--runner` stays as an alias, so that runner images work after an upgrade of
  the client with no change.
- The client sends a fixed `kind` and not a new server capability, because the
  field is only for older servers, and a capability for one field that goes
  away later costs more than it gives.

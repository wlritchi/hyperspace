# Plan: drivers that observe their sessions (interface version 10)

Spec:
[2026-12-16-observed-sessions](../specs/2026-12-16-observed-sessions.md).

## Decisions of this plan

- One branch and one merge. The commit type is `feat(client)`: the client gets
  new operations for plugins, and the built-in plugins do not change their
  behavior.
- The kit queues status with the code that hooks use. The status step of
  `hook_core` (the wake rule, then `status.on_event`) moves to one function
  that the hooks and the kit both call.
- The kit starts a detached `sync --checkpoint`, as a hook does. The tick does
  not sync in the launcher process, so that a long first upload does not hold
  the heartbeat.

## Steps

1. `harness_api.py`: `API_VERSION = 10`. A `TickKit` protocol with `status`,
   `end` and `sync`. `Driver.maintain(live, kit, /)`. The optional `close`
   attribute of `DriverPart`. `Harness.no_restore: str = ""`. The module
   docstring names version 10.
2. `status.py`: `end(state, session, note)` queues an automatic `done` with
   the note if the known status is not `done`. It reads the queue before the
   record, as `on_event` does. `hook_core`: move the status step to a function
   in `status.py` (`on_hook_event`, with the wake rule), and call it from
   `Run._status`.
3. `drivers.py`: `Ticker` gets `start: Detach = detach`. `tick` makes a kit
   for each tick that records the sessions of its calls, calls
   `d.maintain(found, kit)`, and in a `finally` starts one checkpoint for each
   recorded session
   (`["--quiet", "sync", "--checkpoint", "--transcript", path]`). A status
   error of one event is logged and does not stop the tick, as in
   `Run._status`.
4. `cli.py`: `_write_all` calls `close` after `set_status` gives a `done`
   event, for a harness whose driver part has `close` and whose
   `unavailable()` is None. `CLOSE_TIMEOUT = 30`. A reason, or an exception,
   prints `<sid>: done; not closed: <reason>` on stderr; the exit code does
   not change.
5. `cli.py` and `attach.py`: restore, teleport and fork print
   `Harness.no_restore` in place of the `MissingPart` message for the
   `restorer` part, and `attach` prints it for a harness whose `moves` is
   false, if it is set.
6. The built-in plugins and `harnesses/codex`: `api_version` 10, and
   `maintain(live, kit)`. The Claude Code `Launcher.sweep` passes a kit that
   does nothing, or the core kit. No other change.
7. Tests:
   - `tests/harness_fake/`: a second plugin, `fake-observed`, with no `hooks`
     part. Its driver reads a state file that the test writes, appends to a
     mirror log, and uses the kit. Its `processes()` gives 0. Its `close`
     reads a reason from the state file.
   - Unit tests of the kit in the tick: one write for a change and none for
     the same state; the syncs start after `maintain`, also after an error;
     one start for each session.
   - End-to-end tests of each item of "Proof of the boundary" in the spec.
   - The tests of the built-in plugins and of Codex pass with no change to
     their expected values.
8. Docs: the harness plugins spec. Rename "Interface version 8" to "Interface
   version 10", add versions 9 and 10 to its history, change the `maintain`
   row of the table in "Drivers", and update the reference in the Codex
   section. Change the status of the observed sessions spec to accepted.

## Checks before the merge

- `uv run -qs tests/run.py`, also with `UV_PYTHON=3.12`.
- `uvx ruff@0.17.0 format`, `uvx ruff@0.17.0 check`, pyright, prettier.
- The comment review of the house style on the branch.

## What the implementation did

- The transcript search took interface version 9 before this change, so this
  change is version 10.
- The status step is `hook_core.queue_status`, not a function in `status.py`:
  `status` cannot import `launch_common` (for the wake prefix), because
  `launch_common` imports `sync`, which imports `status`. `status.end` is in
  `status.py`, and the Claude Code `end_continued` uses it.
- The driver part has `close` as an attribute that each plugin sets, as for
  `close_job`. The built-in plugins and Codex set it to None.
- `require` raises `MissingPart` with `no_restore` for the `restorer` part,
  and the CLI prints a `MissingPart` as an error (exit code 1). Teleport now
  checks for the `restorer` part before the send: it cast the adapter.
- `after_sync` gets `can_move`. The sync of a harness with no `restorer` part
  adds only the notice of a lost lease, and calls no operation of the restorer
  on the adapter.
- The tick counts each start toward the cap for the rest of the tick, also for
  a driver whose `processes()` is 0. The spec says so.
- Tests: `tests/harness_fake/observed.py` and
  `tests/test_e2e_observed_sessions.py`. `FakeFiles` takes its harness name
  from `harness`, so that the observed plugin uses it as its adapter.

# Plan: a new session from the attach list

Spec:
[2026-12-03-attach-new-session](../specs/2026-12-03-attach-new-session.md).

## Steps

1. Launcher, `hyperspace_client/launcher.py`:
   - `launch_argv(..., idle=True)` ends with `--bg` and has no prompt.
     `launch_direct(item, idle=True)` does the checks of a direct launch with
     no prompt check.
   - `launch_job_id` also reads `backgrounded · <short> (<note>)` (N-1). It
     still refuses other text after the job id.
   - `start_idle(workspace)`: a direct launch with `idle`, and a record
     `new_job:<source id>:<short>` with the session id and the time.
   - `drop_empty(short, sid)`: the checks of "Cleanup", then `claude rm`.
   - `drop_empty_jobs()`: `drop_empty` for each record older than
     `EMPTY_JOB_AGE` (10 minutes). `sweep` calls it at each tick.
2. State: `items(prefix)` gives the keys with a prefix and their values.
3. Reach: `new_argv(way, client, workspace, kube_context)` and
   `workspace_ok(path)`. `argv` and `new_argv` share `_remote`.
4. Attach, `hyperspace_client/attach.py`:
   - `run_bg_trusting`: `run_bg`, then for `Workspace not trusted` on a
     terminal, `run_on_terminal` and the removal of the escape sequences.
   - `run_on_terminal`: `pty.fork`, raw mode (which flushes earlier input), a
     copy loop that ends when the process exits.
   - `Actions.new(found, host, workspace)`: the questions for the host and the
     workspace, then `_new_here` (start, attach, `drop_empty`) or `_new_there`
     (`new_argv` after the confirmation of the way). `_confirmed` is shared
     with the remote attach.
   - `Actions.workspaces(found, host)`: the rows of step 2 of "In the list".
   - `Picker`: `n` calls `Actions.new`, then selects the new session.
5. CLI: `attach --new`, `--host`, `--workspace`, and their errors. The
   launcher of the attach command gets `launches`, the process limit of a
   direct launch, and `run_bg_trusting`. The command calls `drop_empty_jobs`
   when it starts.
6. Tests: `tests/test_e2e_attach.py` (start, attach, cleanup, the launcher
   rules, the remote command, the questions, `n`, the trust runner, and a real
   pseudo-terminal), `tests/test_unit_reach.py` (`new_argv`),
   `tests/test_e2e_launcher.py` (`launch_argv` with `idle`, the idle line).
7. Documents: the attach spec, the remote attach spec, the main spec, and
   `docs/deploy.md`.

## Live checks

On 2026-12-03, with Claude Code 2.1.301 and a temporary `CLAUDE_CONFIG_DIR`:

- `run_bg_trusting` in an untrusted directory showed the trust dialog. After
  "Yes", it gave the job id in 24 seconds, also though that run started the
  daemon (N-5). After "No, exit", it gave status 1 and no job.
- `hyperspace attach --new --workspace <untrusted directory>` showed the
  dialog, started the session, and attached. After Ctrl+Z with no message, it
  removed the job and its record.

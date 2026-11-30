# Plan: direct launch

Spec: [2026-11-30-direct-launch](../specs/2026-11-30-direct-launch.md).

## Steps

1. Launcher: `Launcher.launch_direct(request)` does the checks, the start and
   the parent link of "The start", and gives a `DirectLaunch` with `session`,
   or `reason` and maybe `job`. It uses `launch_argv`, `launch_job_id` and
   `launch_session`. A request has no launch id, so `launch_argv` adds no
   marker. `save_launch_links` takes `launch: str | None`.
2. CLI: `cmd_launch` reads `scopes` from `GET /whoami`. For a launch with no
   `--show` or `--cancel`, on this host, with a credential that does not have
   `launch`, it calls `_direct_launch`. That function checks the parent from
   `CLAUDE_CODE_SESSION_ID` before the start, and prints the result as
   "Output" says.
3. Tests: the CLI with a credential without `launch` (start, parent link in
   local state and on the server after a sync, no launch record, `--wait`);
   the refusals (`launches = false`, a bad parent, a different host); and the
   failures of `launch_direct` (error, no job state, other cwd, no workspace,
   process limit).
4. Docs: the launch spec ("Client", "Decisions", "Later") and `docs/deploy.md`
   ("The `launch` scope").

# Plan: harness plugins, and the Codex plugin

Spec: [2026-12-14-harness-plugins](../specs/2026-12-14-harness-plugins.md).

## Decisions of this plan

- Each phase of the spec is one branch and one merge. Phases 1 to 3 are
  `refactor` commits (no change in behavior). Phase 4 is the first `feat`
  commit.
- The built-in plugins go in `client/src/hyperspace_client/builtin/` as
  packages: `builtin/claude_code/` and `builtin/agy/`. The modules that move
  keep their history (`git mv`) and their test files.
- The kits go in `client/src/hyperspace_client/kits/`, and `harness_api.py`
  re-exports the public names. A plugin imports only
  `hyperspace_client.harness_api`.
- The neutral launcher code (`host_lock`, `source_id`, `needs_process`,
  `save_launch_links`, `DirectLaunch`, `detach`, `connect`, `reexec`,
  `installed_version`, `RunResult`, `child_env`, `without_option`) moves from
  `launcher.py` and `adapters/claude_code.py` to `launch_common.py` in phase
  1, before the other moves. This breaks the imports from `agy_driver.py` into
  `launcher.py`. The constants that both drivers use (`MAX_SESSIONS`,
  `IDLE_STOP`, `RECHECK`, `EMPTY_JOB_AGE`, the resume limits and messages),
  `process_start` and `SELF_ONLY_ENV` move with it.
- Each phase keeps all tests of today green with no change to their expected
  values. A test may change its imports.

## Phase 1: the registry and the move

1. `launch_common.py`: the neutral launcher code (see above). Update the
   imports.
2. `harness_api.py`: `API_VERSION = 1`, the `Harness` protocol, the
   `HarnessContext`, the parts as protocols (`Files`, `Restorer`, `Hooks`,
   `Driver`, `Integration`, `Tail`), `Current`, `Live`, `Started`, `NewStart`,
   and the data types that `adapters/__init__.py` has today. Keep
   `adapters/__init__.py` as a re-export until phase 3 ends.
3. `registry.py`: load entry points by name and all at once, the duplicate and
   load-error rules, the `api_version` check, and an override for tests
   (`registry.use({...})`).
4. Move `adapters/claude_code.py`, `hooks.py`, `children.py`, `backfill.py`,
   `launcher.py` (the driver) and the Claude Code parts of `notices.py` into
   `builtin/claude_code/`. Move `adapters/agy.py`, `adapters/agy_db.py`,
   `agy_driver.py`, `agy_hooks.py`, `agy_install.py`, `agy_turns.py` and
   `agy_plugin/` into `builtin/agy/`. Each package has a `HARNESS` object that
   gives the parts as adapters around the moved code.
5. `client/pyproject.toml`: the entry points of the two built-in plugins.
   Check that the wheel has `builtin/agy/agy_plugin/`.
6. `cli.py`: replace `_context`, `_agy_context`, `_restorer`, `new_harnesses`,
   `_TAILS`, `harness_of` and the `HARNESSES` choices with registry calls.
   `current_harness` and `_current` use `current_session` of each plugin, with
   the order of the spec.
7. `config.py`: `harnesses` checks against the registry. `SESSION_VARS` comes
   from `session_vars` of each plugin.
8. Tests: the import boundary test and the word test of "Proof of the
   boundary". The word test has an allow list that phases 2 and 3 make
   shorter; it is empty of driver and hook lines after phase 3.

What phase 1 did, in addition to the steps above:

- The interface is version 1 of "Interface version 1" in the spec. The
  `hooks`, `driver`, `sync` and `backfill` parts wrap the code of today.
- The modules in `builtin/claude_code/`: `adapter.py`, `hooks.py`,
  `launcher.py`, `children.py`, `backfill.py`, `notices.py` (the SessionStart
  notice), `status.py` (`transition`, `on_hook`, `end_continued`) and
  `plugin.py` (the parts and `HARNESS`). In `builtin/agy/`: `adapter.py`,
  `db.py`, `driver.py`, `hooks.py`, `install.py`, `turns.py`, `status.py`
  (`agy_transition`, `on_agy_hook`), `plugin.py` and `agy_plugin/`.
  `status.py` of the core keeps the queue and the helpers of the machines
  (`make_want`, `known_of`, `apply_want`).
- The allow list of the word test is by top-level definition. After phase 1 it
  has `registry.DEFAULT` and `registry.FIRST` (they stay), and `cmd_attach`,
  `cmd_agy_plugin` and `build_parser` of `cli.py`, `attach.py` and `config.py`
  (phase 3 removes them).
- The help texts of some options of `cli.py` no longer name a harness.

For later phases:

- Phase 2 moves the two state machines from `builtin/*/status.py` into the one
  machine of `status.py`.
- Phase 3 removes the protocols `JobFiles`, `JobDriver` and `TmuxDriver` of
  `attach.py`, the `run_alone` and `close_job` of the driver part, and
  `sync.before_sweep` (`parent` replaces it).

## Phase 2: hook events and one state machine

1. `harness_api.py`: `HookEvent` and its kinds, `Reply`.
2. `hook_core.py`: the work of `hooks.handle` for each event (status, sync,
   checkpoint, brief and notices, prompt block, launcher start, heartbeat),
   from the events.
3. `status.py`: one `transition(event: HookEvent, known, ...)`. Run the tests
   of `transition` and of `agy_transition` against it through two thin
   translators.
4. `builtin/claude_code` and `builtin/agy`: `translate`, `render` and `extra`.
   The Claude Code-only work (job id mapping, timer records, `_close_if_done`)
   goes in `extra` or in the translator.
5. `cli.py`: `cmd_hook` calls `hook_core` for each harness.
6. The brief and the skills: one text with the fields of "Integration".
   Compare the output for Claude Code and agy with the text of today, word for
   word, in a test.

What phase 2 did, in addition to the steps above:

- The interface is version 2 of "Interface version 2" in the spec.
- The vocabulary has two more kinds of event: `Notices` (the `--notices` hook
  of Claude Code, and the later model calls of an agy turn) and `Other` (a
  hook that only starts a checkpoint). The `hooks` part has `start_notice`,
  `resume_event` and `sync_cwd`, so that the output for both harnesses stays
  the same as in phase 1 (see "Hook events" in the spec).
- `vocabulary` is an attribute of the `Harness` object (see "Interface version
  2" in the spec). Only the core has a session brief
  (`hook_core.session_brief`).
- The skills are templates in `client/src/hyperspace_client/skills/`, which
  `guidance.py` renders (see "Integration" in the spec). The user selected
  this on 2026-12-14: the skills keep one text that names all harnesses.
  `plugin/hyperspace/skills/` is the output for the built-in plugins, byte for
  byte, and a test checks it. A second test checks that the templates name no
  harness.
- `builtin/*/status.py` keep `transition`, `on_hook` and `agy_transition` as
  translations into the one machine, for their tests.
  `builtin/claude_code/hooks.py` and `builtin/agy/hooks.py` keep `handle` (and
  `notices` of Claude Code) as entry points into `hook_core`, for the tests.
- At a SessionStart, agy now keeps the status notices pending, as Claude Code
  does. A new agy conversation has no status notice, so the output does not
  change.
- `sync.after_sync` stays. `end_continued` runs after each sync of a session
  with its sync lock, not at a hook, so the vocabulary cannot replace it. A
  later phase can move it into `maintain` of the Claude Code driver, or keep
  it as a part.
- The wake prefix rule of "Hook events" is not in phase 2. It changes the
  status in one case: a wake prompt that arrives after someone marked the
  session `done` reopens the session today, and would not with the rule. It
  comes with the Codex plugin, as a `fix` commit. The `<event>` argument of
  `hyperspace hook` also comes with the Codex plugin.

## Phase 3: the core tick and the driver primitives

1. `drivers.py`: the core tick of the spec. The heartbeat builder from
   `launcher.py` and `agy_driver.py` becomes one function.
2. `builtin/claude_code`: the `Launcher` gives the primitives. The job
   records, `claude rm` and the resume rate limits go in `maintain` and in
   `resume`.
3. `builtin/agy`: the `AgyDriver` gives the primitives. The tmux code becomes
   `kits/tmux.py`, and the `/proc/locks` liveness becomes `kits/locks.py`.
4. `attach.py`: `LocalRun` becomes `Live`. Remove the `AGY` and `CLAUDE_CODE`
   branches: labels from `Live`, commands from `attach_argv`, `attach --new`
   from `start_new` and `settle`, refusals from missing parts. `HARNESS_NAMES`
   comes from `display_name`.
5. `cmd_launch`, `_direct_launch` and `cmd_launcher`: one path through the
   registry.
6. Settings tables `[harness.<name>]`, the aliases, and the conflict log.
7. `hyperspace harness install <name>`, and the alias `agy-plugin install`.
8. A fake harness plugin in `tests/harness_fake/`, with a fake program. The
   end-to-end tests of sync, status, launch, wake, attach and restore run for
   it.

What phase 3 did, in addition to the steps above:

- The interface is version 3 (see "Interface version 7" in the spec, which
  also says what version 3 has). `harness_api.API_VERSION` is 3.
- The user selected one shared form of the core tick on 2026-12-14 (see
  "Drivers" in the spec). It changes these details: the agy settle runs after
  the heartbeat; the idle stop and the plugin check of agy run before the
  resumes and the launches; the resume cap of agy also counts the new TUIs
  that have no conversation yet; the idle stop of agy asks the server once,
  and a `NotFound` no longer ends the tick; the idle stop of Claude Code
  checks the attached clients and the timers again under the session lock; the
  log lines of the core tick start with `launcher: <harness>:`.
- The user selected the availability rule of the launcher on 2026-12-14: a
  launcher whose only harness is the default harness takes its lock with no
  check, and every other launcher checks each driver with `unavailable()`.
  This is the behavior of phase 2 as one rule. `attach` uses the same rule.
  All launchers take their host locks before they connect to the server.
- The user selected two more rules on 2026-12-14. `attach` makes the driver of
  each harness with the same options, so `attach --new` for agy now respects
  `launches = false` and the process cap of the host, as for Claude Code. A
  failed start counts toward the process cap for the rest of the tick if the
  program of the harness ran (`Started.ran`), as for Claude Code before; a
  failed agy start now counts too.
- `drivers.py` has `Ticker` (the core tick of one driver) and `Group` (the
  loop of a launcher with its locks, availability checks, takeover, idle exit
  and upgrade restart). `Launcher` and `AgyDriver` keep their earlier entry
  points (`tick`, `launch_pending`, `resume_needed`, `restore` and others) as
  thin wrappers into their `Ticker`, for the tests.
- `Live`, `Started`, `NewStart`, `Settled`, `AttachCommand` and `AttachWords`
  are in `harness_api`. `LocalRun` is now in the Claude Code adapter only.
- `attach_words` is an attribute of the `Harness` object, so that `attach` can
  show the rows of a harness that this host cannot run. It keeps the messages
  of phase 2 word for word.
- `adapters/__init__.py` is removed.
- `close_job` of the driver part stays: `launcher --close-job` is a command of
  Claude Code jobs. `sync.before_sweep` stays (see "Changes to the adapter" in
  the spec, and the notes of phase 4).
- The fake harness is `tests/harness_fake/`, and its tests are
  `tests/test_e2e_harness_fake.py`. It registers through `registry.use`, not
  through an entry point.

## Phase 4: the Codex plugin, without the driver

1. `harnesses/codex/pyproject.toml` (`hyperspace-harness-codex`, entry point
   `codex`), with ruff and pyright settings as for the client. Add the package
   to the type check command of `CLAUDE.md`.
2. Files: discovery, `read` with zstd, logs and `main_log`, commit boundary,
   activity, metadata from the index (read-only, WAL), `parent`, `depends_on`,
   `is_stub`. Tests with recorded rollouts: a plain one, a compressed one, a
   fork with `history_base`, a revert.
3. Hooks: `codex-hook.sh`, `hooks.json`, `translate`, `render`. Tests with the
   payloads of the probe.
4. Integration: install with `codex plugin`, the trust write (`hooks/list`,
   then a `config.toml` change that keeps comments; use `tomlkit`), the
   vocabulary, `current_session`, `session_vars`.
5. A small RPC client (`rpc.py`): connect to the socket, the ownership check,
   `hooks/list`, `thread/read`, `thread/start`, `turn/start`, `thread/resume`.

What phase 4 did, in addition to the steps above:

- Two `refactor` commits and one `fix` commit come before the `feat` commit.
  The interface is version 4 (see "Interface version 7" in the spec):
  `Adapter.read` (the sync reads through a `Source`, which gives the bytes of
  `read` or of the file on disk), `Tail.log(paths)`, the kits `plugin_version`
  and `cli_path` (moved from the agy install to `kits/plugin_dir.py`), and
  `render_skills()`.
- The wake prefix rule for `by_user` is in the core (`hook_core._wake_rule`),
  not in each plugin. The user selected this on 2026-12-14. It is a `fix`:
  before it, a resume message of the launcher reopened a `done` agy session.
- The adapter has no method `parent`. The user selected on 2026-12-14 that a
  plugin sets `links.parent` in `update_metadata`, and that
  `sync.before_sweep` stays for Claude Code.
- `hyperspace hook` has no `<event>` argument: each Codex payload has
  `hook_event_name` (X-20).
- `PreToolUse` gives `Notices` after its other event, so that the agent gets
  the pending notices at its next tool call. `Interrupt` gives `TurnEnd`.
- The install writes a local marketplace and uses `codex plugin` (X-19). The
  trust uses `hooks/list` of a stdio `codex app-server` (X-22), so that the
  install needs no daemon. The hash of `hooks/list` has two parts, which go to
  `trusted_hash` and `trusted_content_hash` (X-17).
- `files` gives `links.forked_from` and `history_base` in the metadata of a
  fork. `depends_on` and the restorer wait for phase 6.
- The tests do not install the package. `tests/conftest.py` puts
  `harnesses/codex/src` on the path, and the Codex tests register the plugin
  with `registry.use`. `tests/fake_codex.py` is the `codex` of the tests:
  `plugin marketplace add`, `plugin add`, `plugin list` and a stdio
  `app-server` with `hooks/list`. `tests/codex_rollouts.py` makes rollouts,
  index rows and hook payloads in the form of 0.177.4. The facts with
  "(source)" in the spec come from the source code, not from a probe; the
  manual checks below check them.
- A test checks that the plugin imports only `hyperspace_client.harness_api`
  from the client.
- `codex-hook.sh` reads `cli-path` next to itself, and takes only an absolute
  path. A follow-up gave `agy-hook.sh` the same rule: before, it read
  `hooks/cli-path` in the working directory when `PLUGIN_ROOT` was not set.

Manual checks with the real Codex CLI, in a `CODEX_HOME` for tests (see the
memory note on Codex probes), after `uv tool install` of the client with
`--with ./harnesses/codex`:

1. `hyperspace harness install codex`: `codex plugin list` shows
   `hyperspace@hyperspace` enabled, and `hooks/list` shows each Hyperspace
   hook as trusted. A second run reports that the version is installed. A
   change of a skill installs again and trusts the new hashes.
2. In a new thread, the `SessionStart` brief tells the agent to try default
   permissions first. With a `hyperspace` allow rule, the standalone command
   `hyperspace status` finds the thread (current session, direct), also
   outside a project. Check a follow-up with `launch --brief-file PATH` too.
3. A prompt sets `working`, the end of the turn sets `ready` with the excerpt,
   and an interrupt (Esc) also sets `ready`.
4. A notice (for example a `hyperspace launch` from a different session)
   reaches the agent at its next tool call.
5. The rollout syncs. `hyperspace tail` shows the last turns.
6. A subagent: its thread syncs as a session with `links.parent`, and the
   status of the parent does not change.
7. A rename sets the title on the server at the next sync.
8. A compressed rollout: compress a rollout with `zstd --rm`, then sync. The
   log on the server continues with no new branch. Resume the thread and send
   a prompt: the plain file comes back and the log continues.
9. A fork and a revert: the fork has `history_base` in its metadata, and after
   the revert the main log is the new rollout.

## Phase 5: the Codex driver

1. The daemon start with the child environment, and the environment check of a
   running daemon.
2. `live`, `resume`, `launch`, `start_new`, `settle`, `attach_argv`, `stop`,
   the settings and their check.
3. Answer the open questions about `attach --new`, the session picker and the
   unload RPC with a probe (see the memory note on Codex probes), and update
   the spec.

What phase 5 did, in addition to the steps above:

- One `refactor`, two `feat` and one `fix` commit. The interface is version 5
  (see "Interface version 7" in the spec): the kits `start_refusal` and
  `session_vars`, and the project of `attach --new` after the settle for a
  `NewStart` with no session and no pid. Claude Code gives the session and agy
  the pid, so they do not take that path.
- The probes of 2026-12-15 gave the facts X-23 to X-27, and they answered
  three open questions. The settle of `attach --new` finds the thread that the
  TUI made (X-23). The session picker shows launched threads (X-25). No RPC
  unloads a thread (X-26), so `stop` does nothing.
- The user selected four rules on 2026-12-15: the client name
  `codex_app_server_daemon` on the daemon socket, so that Hyperspace does not
  set the originator of the user's threads (X-25); RPC `thread/resume` and
  `turn/start` for a resume, not `codex queue` (X-27); the project of
  `attach --new` from the core after the settle; and a cap that counts the
  loaded threads.
- The fix: the control socket is a symlink (X-24), and the ownership check of
  phase 4 refused it. The check now follows the symlink.
- `tests/fake_codex_daemon.py` is the daemon of the tests: `fake_codex.py`
  starts it with the Python of the tests (`FAKE_CODEX_PYTHON`), because it
  needs `websockets`. It serves the RPC of the driver on a symlinked socket,
  and holds the writer locks of its loaded threads. The tests are in
  `tests/test_e2e_codex_driver.py`.
- The attach command starts with `env CODEX_HOME=<home>` if the setting `home`
  is not the home of the environment, because attach runs the TUI with the
  environment of the user.

Manual checks of the driver with the real Codex CLI, in a `CODEX_HOME` for
tests (see the memory note on Codex probes). A probe on 2026-12-15 did checks
1 to 5 with the driver's code (no launcher, no server), and check 7 with a
stand-in for the CLI in the hooks:

1. The driver starts the daemon. Its environment has no session variables, and
   the driver logs one warning for a daemon that a shell with session
   variables started.
2. A launch with a name: the thread runs its first turn, the index has the
   name, and the rollout has the originator `codex_cli_rs`, not Hyperspace's
   name.
3. After the daemon unloads the thread, a wake (`resume` with a prompt) loads
   it and runs the turn. A resume of a loaded thread does nothing.
4. `attach --new`: the TUI of `attach_argv` with a message gives a thread that
   the settle finds. With no message, the settle finds none.
5. The attach command `codex resume -C <workspace> <sid>` shows the thread,
   also while it is loaded.
6. With a launcher and a server: `hyperspace launch --harness codex` starts a
   thread that syncs with its launch links, `hyperspace attach` lists it as
   `loaded`, a wake of an unloaded thread resumes it, and `attach --new` with
   a project gives the new session that project.
7. The `SessionStart` hook runs at the first turn of a launch and of the TUI,
   with `startup`, and at the first turn after a resume, with `resume`.
8. Ctrl+Z in an attach goes back to the list, and the turn continues in the
   daemon.

## Phase 6: Codex restore, teleport and fork

1. The restorer of the spec, with `after_restore` and `depends_on`.
2. A probe: restore on a second `CODEX_HOME`, resume with the driver and with
   attach, fork, teleport back.

What phase 6 did, in addition to the steps above:

- One `refactor`, two `feat` and one `fix` commit. The interface is version 6
  (see "Interface version 7" in the spec): `main_log(paths)`, `restore_target`
  with the main log, `after_restore`, `fork_path`, the `Fork` of `fork_log`,
  and `depends_on`.
- The source of Codex gave the facts X-28 to X-31, and the probe of 2026-12-15
  checked them and gave X-32. The spec was wrong in three points. The
  `thread_id` of a `history_base` is a rollout id, which after a revert is not
  a thread id (X-28), so the metadata has `bases`, the threads of the bases,
  not `history_base`. A revert also writes a `history_base`, into the thread
  itself (X-29), so a fork must give the rollouts of a revert new rollout ids.
  And a fork cannot add `forked_from_id` to a rollout that a different rollout
  points into, because the byte offsets then change.
- The user selected three rules on 2026-12-15 (see "Changes to the adapter"
  and "Restorer" in the spec): a restore restores the dependencies with their
  own leases; a teleport refuses a session that a local session depends on,
  and a lost lease keeps its copy; only the main log of a fork gets
  `forked_from_id`.
- The main log on a host with no index row is the newest rollout name, as in
  Codex (X-30), not the newest file time. A test of phase 4 changed its
  expected value for this.
- The fix: a rollout with a `history_base` is not a stub. The sync skipped the
  main log of a reverted thread, and a restore refused it.
- `driver.start_daemon` and `driver.program` are functions, so that the
  restorer starts the daemon for `after_restore` and gives the command of
  `restore --resume`.
- `tests/test_unit_codex_restore.py` has the unit tests of the restorer.
  `tests/test_e2e_codex_driver.py` has a teleport to a different workspace and
  back, a fork, and a Codex fork whose base the restore brings, with the fake
  daemon. `tests/test_e2e_harness_fake.py` has the core rules of `depends_on`
  with the fake harness.

Manual checks with the real Codex CLI, in two `CODEX_HOME`s for tests (see the
memory note on Codex probes), with an in-process test server. A probe on
2026-12-15 did checks 1 to 6 with the code of the plugin (no launcher, no
CLI), with no Hyperspace plugin in the homes:

1. A thread P with two turns, a revert of the second turn, and a Codex fork F
   of P (RPC `thread/fork`) with one turn. After a sync, the metadata of F has
   `bases: [P]`, and the main log of P on the server is the rollout of the
   revert.
2. `teleport` of P is refused while F is on the host. `teleport` of F, then of
   P, moves all their rollouts aside, and Codex finds none of them.
3. `restore` of F on the second host, in a different workspace, restores P
   first. Both threads get the new directory (`thread/read` gives it), and
   their rollouts have a `thread_settings_applied` event.
4. A wake of F with the driver: the reply has the words of P before the revert
   and of F, not the word of the reverted turn.
5. `fork` of P (a thread with a revert) and of F (a Codex fork): each fork
   resumes with the driver as a thread of its own, with the history of its
   source. The fork of F has `bases: [P]`.
6. A teleport of all four threads back to the first host, a restore of F
   (which restores P), and a wake: the state stays `normal`. The TUI
   `codex resume <F>` in the workspace, with no `-C`, shows the history with
   no question about the directory.
7. With a launcher and a server: `hyperspace attach` on the second host lists
   a Codex thread of the first host, and its restore and attach work.
   `hyperspace restore <id> --resume` runs `codex resume <id>` in the
   workspace.
8. A lost lease: `hyperspace restore <P> --steal` on the second host. The
   first host keeps its copy of P while F is there, and gives a notice.

### Phase 6, edge cases of the restore

Two open questions of phase 6, with the rules that the user selected on
2026-12-15 (see "Restorer" in the spec and "Changes to the restorer"):

1. The index row. After the restore, the Codex plugin makes the index row of
   the thread name the restored main log, and marks the thread not archived
   (X-33). A restore with `--force` moves each different local copy aside with
   `move_aside` of the adapter, so that all rollouts of an archived copy go
   aside (X-34).
2. `bases` at the restore. The core merges `session_metadata` into the local
   metadata of a restored session, as a sync does. The interface does not
   change: it stays version 6.

What the work did:

- One `test` commit: the fake daemon finds a thread by its index row, else by
  the newest rollout name, and adds the row, as Codex does (X-30, X-33).
- Three `fix` commits: the index row (Codex plugin), the move aside of a
  different copy (core), and the metadata at the restore (core). No expected
  value of an existing test changed.
- `tests/test_unit_codex_restore.py` has unit tests of the index write.
  `tests/test_e2e_codex_driver.py` has a teleport back after a revert on the
  other host, a forced restore of an archived copy, and a teleport of a base
  that a restored fork reads before its first sync.

Manual checks with the real Codex CLI, as for phase 6. A probe on 2026-12-15
did checks 9 and 10:

9. A thread with two turns (two words) on the first host, a teleport to the
   second host, a revert of the second turn there, and a teleport back. Before
   the restore, the index row of the first host names the old rollout. With
   that row, `thread/read` gives both turns; after the restore, the row names
   the rollout of the revert, and `thread/read` gives one turn. A wake gives
   only the first word, and the state stays `normal`.
10. A thread with a revert, archived with RPC `thread/archive`: its two
    rollouts are in `archived_sessions/`, and its row has `archived = 1`. The
    restore with no `--force` is refused. With `--force`, both archived
    rollouts go aside, the row names the rollout of the revert in `sessions/`
    with `archived = 0`, `thread/list` shows the thread, and a wake gives the
    word of the first turn.

### Phase 6, an older copy at its own place

The last open question of phase 6. A host keeps its copy of a thread after a
lost lease, because a local fork reads it. The other host reverts the thread
and teleports it back. The index row of the first host names the older
rollout, so `find_transcripts` gave it, and the core refused it as "a copy of
this session is in another project directory". The user selected on 2026-12-15
to accept such a copy with no `--force`, with a method of the interface (see
"Changes to the restorer" and "Restorer" in the spec).

What the work did:

- One `refactor` commit: the interface is version 7, with
  `Restorer.other_copies(session_id, target, paths)`. Claude Code, agy and the
  fake harness give each local copy at a different place than `target`. No
  expected value of an existing test changed.
- One `fix` commit: the Codex plugin gives no copy if each local rollout is at
  the restore path of a rollout on the server. The core then compares each
  local rollout with the backup.
- `tests/test_unit_codex_restore.py` has unit tests of `other_copies`.
  `tests/test_e2e_codex_driver.py` has the restore of the kept copy, a kept
  rollout that differs from the backup, and a local rollout that the server
  does not have.

Manual check with the real Codex CLI. A probe on 2026-12-15 did check 11:

11. A thread P with two turns (two words) and a Codex fork F of P with one
    turn, on the first host. `restore --steal` of P on the second host; the
    first host keeps P, with a notice that names F. A revert of the second
    turn of P on the second host, and a teleport back. The restore with no
    `--force` succeeds: the old rollout gets the bytes of the second host (a
    `thread_settings_applied` event), nothing goes aside, and the row names
    the rollout of the revert. `thread/read` gives one turn for P and three
    for F, and a turn on each gives the words of its history.

## Phase 7: the release of the Codex plugin

1. The client extra `codex`, with the source `../harnesses/codex`.
2. `harnesses/codex/` in the paths of the `client-v` tag stream
   (`packages.yaml`).
3. A unit test that the extra, its source path, the tag pattern of the plugin
   version and the workflow paths agree.
4. Docs: the spec ("Release" in "The Codex plugin"), the READMEs and
   `docs/deploy.md`.

Notes:

- The user selected the client extra on 2026-12-15, from four ways: the extra,
  a built-in plugin in the client, a tag stream of its own, and `--with` a
  second URL at the same client tag. The extra keeps the plugin a distribution
  of its own, so the boundary rules and their test do not change, and a client
  with no Codex does not get `websockets` or `tomlkit`.
- A test install with `uv tool install` from a git URL: a plugin of a
  different commit than the client fails ("conflicting URLs for package
  hyperspace-client"), because the plugin's source for the client is a path.
  So a tag stream of its own would need the client from the plugin tag too.
- uv resolves the dependency cycle of the extra (the client depends on the
  plugin, the plugin on the client) with no problem, from a git URL and from a
  local path.
- From this phase, the manual checks install with
  `uv tool install './client[codex]'`, in place of `--with ./harnesses/codex`.

Manual check: `uv tool install` into a scratch `UV_TOOL_DIR`, from a
`git+file://` URL of the branch commit, with and without the extra.
`hyperspace harness install --help` lists `codex` only with the extra, and
only the extra installs `websockets` and `tomlkit`.

## Checks before each merge

- `uv run -qs tests/run.py` with `UV_PYTHON=3.12`.
- `uvx ruff@0.17.0 format` and `uvx ruff@0.17.0 check`.
- The pyright command of `CLAUDE.md`, with the Codex package from phase 4.
- `bunx prettier@3.9.10 --write '**/*.md'`.
- From phase 4: `rg -i codex client/src` finds nothing. Run the tests with a
  `PATH` that has no real `claude`, `agy` or `codex`.
- Manual checks on a workstation: a Claude Code session and an agy session
  sync, attach, wake and launch as before. From phase 4, the same for a Codex
  session, in a `CODEX_HOME` for tests.

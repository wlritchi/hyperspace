# Hyperspace: trust a new workspace without an interactive session

Status: accepted. Date: 2026-12-24. This spec uses the terms of the
[launch spec](2026-11-10-launch.md), the
[direct launch spec](2026-11-30-direct-launch.md), the
[harness plugins spec](2026-12-14-harness-plugins.md) and the
[attach new session spec](2026-12-03-attach-new-session.md).

## Problem

A session often starts a follow-up in a repository that it cloned a short time
before: a new fork, or a new application of the user. The harness does not
trust such a directory yet. `hyperspace launch` then fails, for example:

    Workspace not trusted. Run `claude` in /home/u/newrepo once and accept the trust prompt, then retry.

The user must stop, start an interactive `claude` in the directory, accept the
dialog, and tell the session to try again. agy gives the same failure
(`agy does not trust …`). A wake or a resume in such a directory also fails.

## What trust is

The trust of a harness is not a permission of the agent. It lets the files of
the workspace direct the agent: hooks, MCP servers, settings, skills and agent
guidance. It stops this attack: "to apply for this job, clone our repository
and start Claude", with hooks or guidance that make the agent run harmful
code.

Thus the agent that starts a session in a workspace is the correct party to
decide. It knows where the repository comes from, and it can read the files
that trust enables. The user decided that a session can grant trust, with no
approval of the user (2026-12-24). Hyperspace must tell the agent clearly that
it is responsible for this decision, and what it must check first.

## Goals

- `hyperspace trust [WORKSPACE]` trusts a workspace in each installed harness
  that has a trust mechanism. It does not start a session and it needs no
  terminal.
- `hyperspace launch --trust` trusts the workspace, then starts the session.
- A launch in a workspace that the harness does not trust starts nothing. Its
  message tells the caller why trust is necessary, what to check, and the
  command to run.
- A linked git worktree is trusted if the harness trusts its main checkout.
- A plugin gives the trust mechanism of its harness, as an optional part.

## Non-goals

- A pending launch that starts when the workspace becomes trusted. The caller
  decides about trust, so it can try again at once.
- Trust on a different host. A launch with `--trust` must be on this host. For
  a different host, a session in a trusted workspace there can check the new
  workspace and trust it. A host with no trusted workspace is a configuration
  problem.
- Rules that trust a directory because of where it is (for example all
  directories under `~/wk`).
- A change to the server or the protocol.

## Facts

Probes on 2026-12-24 with Claude Code 2.1.337, Codex 0.178.0, and a temporary
configuration directory for each.

- **T-1. Claude Code.** Trust is
  `projects["<directory>"].hasTrustDialogAccepted: true` in `.claude.json` of
  the configuration: `$CLAUDE_CONFIG_DIR/.claude.json`, else `~/.claude.json`.
  A subdirectory of a trusted directory is trusted. Claude Code then writes an
  entry for the subdirectory with `false`, so a check must examine each
  parent, not only the exact key. Claude Code has no command that writes
  trust.
- **T-2. Claude Code, an outside write.** A program read `.claude.json`, set
  the key, wrote a temporary file and renamed it over the original while the
  daemon of Claude Code ran. The next `claude --bg` in that directory started,
  and the entry stayed after more writes of Claude Code.
- **T-3. agy.** G-7 of the [agy sessions spec](2026-12-11-agy-sessions.md):
  agy trusts the exact paths in `trustedWorkspaces` of `<data>/settings.json`.
  A directory in a trusted directory is not trusted. With `-i`, agy runs the
  first turn while it shows its prompt, so a start must check first.
- **T-4. Codex.** Trust is `[projects."<path>"] trust_level = "trusted"` in
  `config.toml` of the Codex home. "Trust and continue" in a git repository
  wrote the root of the repository. A linked worktree of a trusted repository
  and a subdirectory of a trusted repository opened with no prompt. A git
  repository that is not trusted showed "Trust this folder?". A directory that
  is not in a git repository showed no prompt. A launch of Hyperspace uses a
  thread of the daemon, not the TUI, and no probe examined a thread in a
  directory that Codex does not trust.

## The trust part

Interface version 14 adds the optional part `trust` to `Harness`. It is a
factory that takes a `HarnessContext`, as the other parts do, and makes a
`Trust`:

- `effects: str`: what the files of a trusted workspace can do. It completes
  the sentence "A trusted workspace can direct the agent with its own files:".
  It names the files, for example `.claude/`, `.mcp.json` and `CLAUDE.md`.
- `installed() -> bool`: True if the harness is installed on this host (its
  program is on the `PATH`, or its configuration exists). `hyperspace trust`
  writes no trust for a harness that is not installed, so that it makes no
  configuration file for a harness that the host does not use.
- `trusts(workspace) -> bool`: True if the harness trusts the workspace, or if
  the workspace is a linked worktree of a main checkout that the harness
  trusts (see "Worktrees"). It writes nothing.
- `ensure(workspace) -> bool`: as `trusts`, but for a worktree that the
  harness itself does not trust, it first writes the trust of the worktree.
  The core calls it before a launch. A driver calls it before a start or a
  resume.
- `grant(workspace) -> bool`: write the trust. Return True if the trust
  changed, False if the harness trusted the workspace already. Raise `OSError`
  if it cannot write the configuration.

`workspace` is an absolute path. The part compares real paths
(`os.path.realpath`).

A harness with no trust part has no trust mechanism, or none that Hyperspace
knows. The core then does not check the workspace.

### Claude Code

- `effects`: hooks, MCP servers, settings, skills and agents in `.claude/` and
  `.mcp.json`, and the guidance in `CLAUDE.md` files.
- `trusts`: the workspace or one of its parents has
  `hasTrustDialogAccepted: true` (T-1), or the worktree rule.
- `grant`: set `hasTrustDialogAccepted: true` for the workspace. The write
  keeps the other keys, and it is atomic: a temporary file in the same
  directory, with the mode of the original, then a rename (T-2). If the file
  does not exist, the write makes it with mode 0600. If the file is not a JSON
  object, `grant` raises `OSError` and writes nothing.

Claude Code writes `.claude.json` often. If Claude Code writes a copy that it
read before the grant, the grant can be lost. The next start then fails with
the message of Claude Code, and a second grant is safe.

### agy

- `effects`: rules, workflows and skills in `.agents/`, and the guidance in
  `AGENTS.md` and `GEMINI.md` files (names in the agy 1.5 program).
- `trusts`: the workspace is in `trustedWorkspaces` (T-3), or the worktree
  rule.
- `grant`: add the workspace to `trustedWorkspaces`, with the same atomic
  write.

The driver calls `ensure` before each start and each resume with a prompt. It
calls `ensure`, not `trusts`, because agy compares the exact path: without the
entry, agy shows its prompt in the worktree.

### Codex

- `effects`: the settings and hooks in `.codex/`, and the guidance in
  `AGENTS.md` files.
- `trusts`: the entry of the workspace itself, if it has one. Thus a
  `trust_level` other than `"trusted"` for the workspace (for example
  `"untrusted"`) wins over its main checkout. Else `trust_level = "trusted"`
  for the root of the main checkout of its git repository (T-4).
- `grant`: write `trust_level = "trusted"` to the entry of the workspace if it
  has one. Else write it for the root of the main checkout if the workspace is
  in a git repository, else for the workspace, as Codex itself does (T-4).
  Thus a grant for a subdirectory trusts the whole repository, as the trust
  dialog of Codex does. The write uses `tomlkit`, so that it keeps the format
  and the comments of `config.toml`.

Codex resolves a worktree to its main checkout itself (T-4), so `ensure` is
the same as `trusts`.

## Worktrees

A worktree of a trusted repository has the same history and the same
configuration as the main checkout. Sessions make worktrees all the time, so
the user does not want to trust each one.

The function `main_checkout(path)` of the plugin kit gives the root of the
main working tree of the git repository that contains `path`, or None. It
reads files only, and it does not run git:

1. Find the nearest directory, `path` or a parent, that has an entry `.git`.
2. If `.git` is a symbolic link, the result is None: git does not make one,
   and a link to the `.git` file of a real worktree would pass step 4. If
   `.git` is a directory, that directory is the main checkout.
3. If `.git` is a file with the line `gitdir: <dir>`, read `<dir>/commondir`.
   The common directory is `<dir>` joined with its content. If the name of the
   common directory is `.git`, its parent is the main checkout. Else (for
   example a bare repository) the result is None.
4. The files of a worktree can be forged, for example in a downloaded archive.
   Thus the main repository must confirm the link, as `git worktree add`
   writes it: `<dir>` must be in `worktrees/` of the common directory, and
   `<dir>/gitdir` must name this `.git` file. Else the result is None.

The worktree rule: a workspace is trusted if it is the root of a linked
worktree and the harness trusts `main_checkout(workspace)` by its own rule.
Claude Code trusts most worktrees by its parent rule already (T-1), because
they are in `.claude/worktrees/` of the main checkout. The rule also covers a
worktree at a different place.

## `hyperspace trust`

`hyperspace trust [WORKSPACE] [--harness H] [--check]`

- `WORKSPACE` is a directory on this host. The default is the current
  directory. A relative path is relative to the current directory. The
  directory must exist; else the exit status is 1.
- With no `--harness`, the command acts for each registered harness that has a
  trust part and that `installed()` says is installed. With `--harness`, only
  for that harness, also if it is not installed.
- The command writes one line for each harness, for example
  `Claude Code: trusts /home/u/newrepo (added)`, or `(already)`.
- `--check` writes nothing. Each line says `trusts` or `does not trust`. The
  exit status is 0 if each harness trusts the workspace, else 1.
- If a write fails, the line gives the error, and the exit status is 1. The
  command continues with the other harnesses.

The command does not ask a question and needs no terminal. A session can run
it after it decides that the workspace is safe to trust.

## Launch

These changes apply when the target is this host (no `--host`, or the host of
the configuration), for a direct launch and for a launch request alike. The
check is before the request goes to the server, so that the server records no
launch that cannot start.

1. If the harness of the launch has a trust part, the command calls `ensure`
   for the workspace.
2. If the result is False and the command has `--trust`, the command does what
   `hyperspace trust <workspace>` does, for each installed harness, and prints
   its lines on stderr. If a write fails, the command starts nothing and exits
   with status 1. Then it launches as usual.
3. If the result is False and the command has no `--trust`, the command starts
   nothing. It prints the message of "The message", and exits with status 1.

`--trust` with a target that is not this host is an error with exit status 1:
the trust must be on the target host (see "Non-goals").

`--trust` does not change a launch in a workspace that is trusted already.

### The launcher

The launcher claims a launch, and also a launch of the local pass. Before it
starts a session, the core calls `ensure`. If the result is False, the core
fails the launch with the reason
`<harness> does not trust <workspace>; check the workspace, then run "hyperspace trust <workspace>" on <host>`.
The caller of a launch on a different host reads this reason with
`hyperspace launch --show` or `--wait`.

### The message

```
hyperspace: not started: Claude Code does not trust the workspace /home/u/newrepo.
A trusted workspace can direct the agent with its own files: hooks, MCP servers, ….
A repository can use these files to make an agent run harmful code.

You decide if this workspace is safe to trust. Hyperspace does not ask the user.
Before you trust it:
- Know where it comes from. Your own repository, or one that the user told you
  to use, needs less checking than an unknown repository.
- Read the files above. Look for instructions or commands that do not agree
  with the purpose of the repository, for example commands that download and
  run code, or that read credentials.
- For a large or unknown repository, you can first launch a review session in
  a trusted workspace, and give it this check as its task.

If you trust it, run the same command again with --trust, or run:
  hyperspace trust /home/u/newrepo
Both trust the workspace in each installed harness: Claude Code, Antigravity CLI.
```

The second line is the `effects` of the harness. The last line names the
installed harnesses, because `--trust` trusts the workspace in each of them.
The message and the launcher reason quote the path for the shell
(`shlex.quote`) in each suggested command. The words "the same command" apply
to the caller that ran `hyperspace launch`.

## Resume and attach

- The resume of a wake does not grant trust. The worktree rule applies
  (`ensure`). If the harness does not trust the workspace, the resume fails as
  now. For agy, the log line names `hyperspace trust`.
- `hyperspace attach --new` does not change. Claude Code and agy show their
  own dialog to the user in the terminal.

## The followups skill

"How to start it" gets a paragraph: if `hyperspace launch` says that the
harness does not trust the workspace, the session decides if the repository is
safe, as the message says, and then runs the same command with `--trust`. The
session gives the decision and its reason in the final message of the turn.

## Security

- A session can trust a workspace with no approval of the user. This is the
  decision of the user (see "What trust is"). Hyperspace makes the decision
  explicit: a launch never grants trust without `--trust` or
  `hyperspace trust`, and the message tells the caller what to check.
- `--trust` and `hyperspace trust` change only the configuration of this host.
  A launch request to a different host cannot grant trust there. The protocol
  does not change.
- The worktree rule trusts only a linked worktree of a trusted main checkout.
  A worktree can have a branch from a different source (for example a pull
  request of a stranger). Claude Code and Codex already trust such a worktree
  (T-1, T-4), so the rule adds no new exposure for them.
- The trust part writes only the trust keys. It keeps the other contents of
  each file, and it does not follow a symbolic link to write a file at a
  different place: it writes the file at its real path.

## Compatibility

- Interface version 14. The plugins in this repository change with it.
- A client without this change fails a launch in an untrusted workspace as
  before.

## Tests

- Unit tests of each trust part: parents and worktrees, the atomic write and
  the kept keys, a file that does not exist, a file that is not valid.
- Unit tests of `main_checkout`: a main checkout, a linked worktree, a
  subdirectory, a bare repository, no repository.
- CLI tests: `hyperspace trust` with and without `--check` and `--harness`;
  `hyperspace launch` in an untrusted workspace with and without `--trust`;
  `--trust` with a different host.
- A launcher test: the reason of a launch that the launcher fails for trust.

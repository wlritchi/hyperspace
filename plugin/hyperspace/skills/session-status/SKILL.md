---
name: session-status
description:
  Use when you push, merge or open a PR for the work of this session, when you
  finish the work of this session, when you start to wait for an event other
  than the user (CI, a PR review, a message, a cron or a Monitor), or when you
  get a Hyperspace notice that the session was marked done. Sets the session's
  Hyperspace status, so that the user's list of open work stays correct.
---

# Session status

Hyperspace keeps a status for each session: `working`, `waiting`, `ready`
(waits for the user) or `done`. The user and other agents use it to find the
sessions that still need work. The hooks set `working` and `ready` for you.
You set the status only in these cases:

- **The work is finished.** The work of this session is complete (pushed,
  merged, or in a PR that does not need this session; or, for work with no
  code, the user has what they asked for), and each follow-up session has
  started (see the skill hyperspace:followups). As the last step of the turn,
  run:

  ```
  hyperspace done --note '<one-line outcome>'
  ```

  A plan that the user did not execute yet, or work with a follow-up that
  failed to start, is not finished: do not mark it done.

  A due subspace wake reopens a `done` session. Before `done`, delete each
  subspace wake of this session that you no longer need (`wake_list` and
  `wake_delete`, if you have the subspace tools).

  If open sessions show under this session (the session brief says so, or
  `hyperspace project` lists them), load the skill hyperspace:projects first.
  After `done`, the command tells you where they show now.

- **You wait for an event, not for the user.** Before you end the turn, run:

  ```
  hyperspace status waiting --wake <local|message> --note '<what you wait for>'
  ```

  Use `--wake local` when only this process receives the event (a cron, a
  Monitor, a background task). Use `--wake message` when something outside
  delivers it (a message, a PR notification), so that the process can stop.
  For CI or a review, the kind depends on how the event arrives: `local` if a
  Monitor or a background task in this process checks for it, `message` if a
  PR notification or a message tells you.

  When you wait for an event, do not use a question tool (AskUserQuestion in
  Claude Code, ask_question in agy), before or after you set `waiting`: it
  holds the turn open, so wakes and messages cannot arrive. If you need the
  user, start a follow-up session that asks (see the skill
  hyperspace:followups).

- **You ask the user a question.** Do nothing: the hooks set `ready`.

Notes are one line, at most 300 characters. `done` does not close the session
or the UI. If the user writes again, the session reopens.

If you get a notice that someone marked this session done, finish the current
step, do not start new work, and end your turn.

If `hyperspace` reports that the server needs an upgrade, or that no session
id is set, tell the user once and continue.

In agy, run `hyperspace` commands with `BypassSandbox: true`: the CLI needs
the Hyperspace configuration, local state, and network access, which agy's
terminal sandbox blocks.

---
name: followups
description:
  Use before you start a follow-up session with `hyperspace launch`, when you
  find work that is not the task of this session, when the work of this
  session is pushed, merged or in a PR and work remains, or when you are not
  sure if a follow-up session is necessary. Tells you if a follow-up is
  necessary, when to start it, and how to write its brief.
---

# Follow-up sessions

The user reads the list of open Hyperspace sessions as a backlog of tasks. One
session is one unit of work. Work that is not the task of this session goes to
a follow-up session, which `hyperspace launch` starts. The follow-up shows in
the list as a task of its own.

## When a follow-up is necessary

- Work that the user would review or merge separately, or that is outside the
  task that the user gave, is a follow-up. A small change that is part of the
  task stays in this session.
- Each specific, narrow follow-up gets a session of its own.
- If design work or iteration remains, one general follow-up session continues
  the conversation.
- If you are not sure that the user wants a follow-up, start the session. In
  its brief, tell it that its first step is to ask the user, with a question
  tool (AskUserQuestion in Claude Code, ask_question in agy), if the task is
  necessary. A follow-up that waits for an answer is better for the backlog
  than an origin session that waits for the user to decide.

## When to start it

- A separate track that you found: start it at once.
- A follow-up that needs the work of this session: start it after that work is
  merged or pushed, so that it starts from that work.
- A follow-up that needs the work of this session, but can do research first:
  start it early. In its brief, tell it to do the research first, and to wait
  for a message from this session before it changes code. When the work of
  this session is ready, send that message (with the subspace message tools),
  if you have them.

## Before you start it

Look for an open session that does the same work. Compare the title, the
workspace and the note of each session:

```
hyperspace ls --open --json
```

If one does, send it the new information with a message, and do not start a
session. If you cannot send messages, start no session, and tell the user
which session to give the information to.

## The brief of a follow-up

The follow-up starts with only its brief. Write the brief so that the
follow-up can do its work with no other context.

- Start with a problem statement: the user story that the follow-up must
  address.
- Give the acceptance criteria, for that user story and for general code
  health.
- Include each specific requirement that the user gave.
- Do not tell the follow-up which mechanism to use. For a bugfix or a
  mechanical change, you can give the technical facts that you found. For new
  work that needs a design, do not give these facts as decisions. Tell the
  follow-up to clarify the intent of the user first.
- Give the session id of this session (the first line of the Hyperspace
  session brief gives it), and tell the follow-up that
  `hyperspace tail <session id>` shows the last turns of this session.
- Do not refer to files that only this session has (your scratchpad, your
  worktree). The follow-up starts in a new workspace state.

## The project of a follow-up

Each session has a project: the session that coordinates its work (see the
skill hyperspace:projects). Select the project of the follow-up:

- A follow-up that is part of the work of this session: add no option. The
  follow-up shows under this session.
- A successor that continues the task of this session: add `--sibling`. The
  successor gets the project of this session. If the successor also
  coordinates the open sessions under this session, move them to it before you
  run `hyperspace done`:
  `hyperspace project <successor id> --session <session id> ...`.
- Work that is not part of the initiative of this session, for example a bug
  in a different repository: add `--project root`.

## How to start it

```
hyperspace launch --wait --name '<short task name>' --workspace <repository root> --stdin <<'EOF'
<brief>
EOF
```

Pass the brief on stdin with `--stdin` and a quoted heredoc, as shown, so that
quotes in the brief do not break the command and `$(...)` command substitution
is not necessary (in agy, `$(...)` disables prefix matching for
`command(hyperspace ...)` allow rules).

In agy, run `hyperspace` commands (`hyperspace ls`, `hyperspace launch`) with
`BypassSandbox: true`: the CLI needs the Hyperspace configuration, local
state, and network access, which agy's terminal sandbox blocks.

- `--name` is the name in the list. Use the task, not a sequence number.
- The follow-up runs in the harness of this session (Claude Code or agy). Add
  `--harness <claude-code|agy>` only if the brief needs a different harness.
- The workspace is the absolute path of the root of the repository, not the
  worktree of this session, because this session can remove its worktree. The
  follow-up makes its own worktree if the repository uses worktrees.
- The last line of the output is the new session id. The first line can be the
  id of the launch, which is not a session id. Tell the user each follow-up,
  with its name and session id, in the final message of the turn.
- If the command says that the harness does not trust the workspace, you
  decide if the workspace is safe to trust. Trust lets the files of the
  repository (hooks, MCP servers, settings, agent guidance) direct the agent,
  so do the checks that the message gives. If the workspace is safe, run the
  same command again with `--trust`. In the final message of the turn, say
  that you trusted the workspace, and why.
- If the command fails (an exit status that is not 0), the follow-up did not
  start. The command prints the reason. If the command does not complete, run
  `hyperspace launch --show <launch id>`: until it shows `started`, the
  follow-up did not start. Do not mark this session done. Say in the final
  message which follow-ups failed to start, and why, so that the session waits
  for the user.

When the work of this session is complete and each follow-up has started, mark
this session done (see the skill hyperspace:session-status).

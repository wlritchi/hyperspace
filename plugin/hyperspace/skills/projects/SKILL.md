---
name: projects
description:
  Use when this session is the root session or the project of open sessions
  (the session brief says so), before you change, report on, or mark done that
  work; when the user asks to move a session to a different project; or when
  you hand off the root session. Tells you what a project is, when to move a
  session, how to keep the sessions under a project in order, and what happens
  at `done`.
---

# Projects

The user reads the list of open Hyperspace sessions as a backlog of tasks.
Each session has a _project_: the session that coordinates its work. The
projects make a tree, and `hyperspace attach` and
`hyperspace ls --open --tree` show it. One _root session_ coordinates all work
that has no other project.

- A session that you start with `hyperspace launch` has this session as its
  project. You do not have to do anything for this.
- A session with open sessions under it is responsible for them: it knows
  their state, and it tells the user which of them are important.
- A move changes only where a session shows. It does not change the status,
  the lease or the transcript of the session, and it does not wake it.

## Look at the sessions under this session

```
hyperspace ls --open --tree
hyperspace project
```

`ls --open --tree` shows each open session under its shown project, with the
root session first. `hyperspace project` shows the project of this session,
the path up to the top level, and the open sessions under it. For a session
whose note does not say enough, read its last turns:

```
hyperspace tail <session id> -n 3
```

## Keep the work in order

- Use the note of the status of this session to tell the user the priorities
  of the sessions under it, for example
  `hyperspace status waiting --wake message --note '2 of 5 parts merged; next: the API'`.
- If an open session belongs to the work of this session but shows somewhere
  else, move it here:

  ```
  hyperspace adopt <session id> ... --note '<why>'
  ```

- Change nothing else in a session under this session on your own. To tell it
  something, send it a message (with the subspace message tools), if you have
  them.

## When to move a session

Move a session only in these cases:

- The user asks for it.
- The session is part of a different initiative. Move it to the session that
  coordinates that initiative, or to `root` if no session does.
- The work of a session ends, and its open sessions need a specific project
  session (see "Before you mark this session done").

```
hyperspace project <project id or root> --session <session id> --note '<why>'
```

The project can be a session id, the start of the id of an open session, or
`root`. The server refuses a move that makes a cycle, and a move of the root
session.

## Before you mark this session done

When this session becomes `done`, its open sessions show under the next open
session on the path up (its project, or the project of that project), or at
the top level. `hyperspace done` tells you where they show now. A session that
you reopen gets its sessions back.

- If a successor session continues this work and must coordinate them, move
  them to the successor first:
  `hyperspace project <successor id> --session <id> ...`.
- Else, you do not have to do anything.

## Hand off the root session

The root session is one session for each account. To hand it off, for example
to change the harness or to start with a new context:

1. Start the next root session with `hyperspace launch` and a brief that tells
   it that it is the next root session (see the skill hyperspace:followups).
2. Set the root: `hyperspace root <new session id>`. The server puts the old
   root session under the new one.
3. Mark the old root session done. The sessions under it then show under the
   new root session.

`hyperspace root` with no argument shows the root session. `root` is also a
session id for `hyperspace show`, `tail` and `attach`.

In agy, run `hyperspace` commands with `BypassSandbox: true`: the CLI needs
the Hyperspace configuration, local state, and network access, which agy's
terminal sandbox blocks.

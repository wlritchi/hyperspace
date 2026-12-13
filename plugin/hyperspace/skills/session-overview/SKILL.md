---
name: session-overview
description:
  Use when the user asks for an overview of their open sessions or outstanding
  agent work, what a session was waiting for, or help to prioritize work
  across sessions and hosts. Reads session status from Hyperspace.
---

# Overview of open sessions

1. List the open sessions (every session with the status `working`, `waiting`
   or `ready`) as a tree, each session under its shown project (the session
   that coordinates its work), with the root session first:

   ```
   hyperspace ls --open --tree --status working,waiting,ready
   ```

   For the details of each session, add `--json`. If the server does not
   support projects, the command says so. Then use
   `hyperspace ls --status working,waiting,ready --json --limit 200`.

   Each entry has `state.status` (status, reason or wake kind, note, source),
   `state.liveness` (whether a process runs, and where), `state.last_append`,
   `metadata` (title, workspace, and `links.origin` for a follow-up) and
   `excerpt` (the start of the agent's last message). The list does not
   include sessions that have no status, usually old sessions from before
   session status. If the user asks for them, use `--status none`. The list
   also does not include child sessions, for example the sessions of security
   reviews, which tools start for the work of another session. It includes
   follow-up sessions: a session with `links.origin` in its metadata is a task
   of its own, which the origin session started. With projects, each entry
   also has `state.shown_under` (the session that it shows under, or null for
   the top level) and `state.via` (a `done` project between them).

2. For sessions where the note and the excerpt do not say enough, read the
   last turns:

   ```
   hyperspace tail <session id> -n 3
   ```

3. Report to the user, grouped by what each session needs:
   - `ready`: the session waits for the user. Say what it asked or proposed.
   - interrupted (`working` with liveness `stopped`), or stalled: the work
     stopped. Say where.
   - `working` and `waiting`: no action needed now. Say what they wait for.

   Propose priorities, with the reasons. Group the sessions by the tree of
   projects: a project session and the sessions under it are one initiative.
   The note of a project session often tells the priorities of its sessions.
   Without projects, group each follow-up with its origin. The origin is often
   `done`, so it is not in the list. To get its title, use
   `hyperspace show <origin id>`.

4. Change nothing on your own. When the user approves, mark sessions done with
   `hyperspace done <session id> ... --by-user --note '<why>'`, or reopen one
   with `hyperspace reopen <session id>`.

In agy, run `hyperspace` commands with `BypassSandbox: true`: the CLI needs
the Hyperspace configuration, local state, and network access, which agy's
terminal sandbox blocks.

# Hyperspace: mark done and move from the attach list

Status: accepted. Date: 2026-12-22. This spec uses the terms of the
[attach spec](2026-11-29-attach.md), the
[projects spec](2026-12-12-projects.md) and the
[status spec](2026-10-15-session-status.md).

## Problem

The attach list is where the user reads the backlog of sessions. To mark a
session `done`, or to move it to a different project, the user must leave the
list and run `hyperspace done <sid>` or
`hyperspace project <PROJECT> --session <sid>`, with ids that the list shows
only as short ids.

## Goals

- A key in the list marks the selected session `done`. A wrong key press is
  easy to undo.
- A key in the tree of projects picks up the selected session. The user moves
  it with the arrow keys to a different project, and sees where it will show.
  Enter puts it there, and Esc cancels.

## Non-goals

- A note for the `done` mark. `hyperspace done --note` stays the way to give
  one.
- A move of more than one session at a time.
- The close of the session after `done` (observed sessions spec, "Close after
  done"). The list writes only the status. The driver closes the session at
  its tick, as for a `done` from a different writer. Thus an undo soon after
  the mark finds the session as it was.

## Mark done

`d` on an open row marks its session `done`, after a delay of 5 seconds
(`DONE_DELAY`):

- During the delay, the row stays in its place. Its status shows `done in Ns`,
  in grey, and the status line shows `<short> is done in Ns · u undo`. The
  other keys work as usual, and `d` on other rows adds more marks.
- When the delay ends, the list writes the status: an explicit `done` from the
  user, with the base `seq` of a fresh read of the session's state, as
  `hyperspace done <sid> --by-user` does. The row then goes to the recently
  done rows. A failed write shows its error in the status line.
- An action that leaves the list (Enter, `n`, `t`, `T`, `v`) and the end of
  the command write all marks that wait, first. A write that fails at the end
  of the command prints its error after the list closes, and the exit status
  is 1.
- `d` on a row that is `done` or that has a mark that waits does nothing, and
  the status line tells why.

`u` undoes the last mark or move (see "Move") of this run of the command. Each
`u` undoes one more, the newest first:

- A mark that waits: the list removes it, and writes nothing.
- A mark that the list wrote: the list reopens the session as
  `hyperspace reopen --by-user` does (`ready`, reason `idle`), with the `seq`
  of the `done` event as the base. If the status changed after the mark, the
  server refuses the write, and the status line says so.

Why a delay and not a confirmation: a confirmation costs a key press for each
mark, also when the user marks many sessions. Why a delay and not an undo
after the write: a `done` write has effects outside the list. The agent gets a
notice of the mark at its next hook (status spec, A3), the launcher stops an
idle `done` process (status spec, "Idle stop"), and a reopen writes `ready`
and not the status before the mark. During the delay, the list has written
nothing, so the undo has no effects. After the delay, `u` still reopens the
session.

## Move

With a server that has `projects`, `m` picks up the session of the selected
row. The root row, the recently done rows, and a row with a mark that waits
cannot move: `m` on them only shows why in the status line. A mark that waits
would make the session `done` during the move. `m` removes the filter, so that
the user can find a session with `/` and then pick it up.

While a session is picked up:

- The cursor is on the _target_: the row of the project under which the
  session will show. At the start, the target is the row of the session's
  shown project, or the root row if the session shows under the root session
  or at the top level.
- The list has no recently done rows and no search results.
- The picked-up row shows under the target, in the place where it will show
  after the move. Under an expanded row, that is its place among the sessions
  under the target, in the order of the tree. Under a collapsed row, it is the
  only row under the target. Under the root row, it is its place at the top
  level. The row starts with `»`, and its own sessions stay under it,
  collapsed: they move with it.
- The other rows keep the order that they had before the pick-up. Thus a row
  does not jump when the cursor comes to it.
- ↑ and ↓ (and `k` and `j`), Page Up and Page Down, and Home and End move the
  target over the other rows. → and ← (and `l` and `h`) expand and collapse as
  in the tree, so that the user can get to a session deep in the tree. The
  sessions under the picked-up session cannot be targets, because a move under
  them makes a cycle.
- If the account has no root session, the first line is `top level`. With this
  target, the session shows at the top level.
- Enter writes the move: a project event with the target as the project, and
  `root` for the root row and for `top level`. The source is the user, and the
  base `seq` comes from a fresh read of the session's state, as
  `hyperspace project` does. If the target is already the stored project of
  the session, the list writes nothing. After the move, the target expands,
  and the cursor is on the moved session.
- Esc or `q` cancels, with no write. The cursor goes back to the session.
- A refused move (`409 cycle`, `409 stale_project`, or no read access) shows
  its error in the status line. The list stays in the tree, and the session
  stays where it was.
- If a read of the list no longer has the session as an open row, the list
  cancels the pick-up and says so in the status line.

`u` undoes a move of this run: it moves the session back to its stored project
before the move. This is a new project event, not a removal of the event of
the move.

## Footer

The footer of the list gets `d done · u undo`, and in the tree also `m move`.
While a session is picked up, the footer is
`↑↓ choose project · → ← expand · enter put here · esc cancel`.

## Changes to other documents

- Attach spec, "The list": the keys `d` and `u`, with a reference to this
  spec.
- Projects spec, "The attach list": the key `m`, with a reference to this
  spec.

## Decisions

Recorded on 2026-12-22:

- A `done` mark from the list waits 5 seconds before the write, so that an
  undo in that time has no effects. A confirmation for each mark costs a key
  press each time.
- The list does not close a session after `done`. The tick of the driver
  closes it, so the undo of a mark finds the session as it was.
- A picked-up session shows under the target in the place where the move puts
  it, but the other rows keep the order from before the pick-up, so that the
  rows under the cursor do not move.

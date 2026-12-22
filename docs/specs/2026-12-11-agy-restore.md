# Hyperspace: restore, teleport and fork of agy sessions

Status: accepted. Date: 2026-12-11. This spec is part 2 of "Later parts" in
the [agy sessions spec](2026-12-11-agy-sessions.md) (part 1). It uses the
terms of the [main spec](2026-10-12-hyperspace.md), the
[launcher options spec](2026-12-02-launcher-options.md) and part 1.

## Problem

Part 1 backs up only `transcript_full.jsonl` of an agy conversation. agy does
not resume a conversation from that log: it loads `conversations/<id>.db`, a
SQLite database that it changes in place. Thus Hyperspace cannot restore an
agy session, teleport it to a different host, or fork it. A runner whose agy
data directory does not persist loses its agy conversations when the pod
restarts, and `--resume-held` cannot bring them back.

The user needs the restore of held agy sessions on runners first. Teleport and
fork come after it.

## Goals

- Back up the state that agy needs to resume a conversation, continuously and
  incrementally, as logs and blobs. The server does not change and does not
  parse the content.
- `hyperspace restore <sid>` for an agy session, with the rules of the main
  spec (leases, conflicts, rollback, the pending marker).
- `restore --held` and `launcher --resume-held` for agy sessions on a runner.
- `hyperspace teleport <sid>` (the send side) for an agy session.
- `hyperspace fork <sid>` for an agy session.

## Non-goals

- Backup of `brain/<id>/scratch/`. It is a work directory of the agent, and it
  can hold a clone of a repository or build output. The main spec does not
  back up the working tree either.
- The teleport notice for agy. It needs the agy plugin (part 1, "Later parts",
  item 1).
- A restore with an agy version that is older than the version that wrote the
  conversation.

## Spike results

Measured with agy 1.5.22 on 2026-12-11. Each probe ran with `HOME` set to an
empty probe directory that had only the agy OAuth token and the onboarding
state. A second empty `HOME` stood for a different host. `<data>` is
`$HOME/.gemini/antigravity-cli`. These facts add to G-1 to G-11 of part 1.

- **R-1. The db is sufficient to resume.** A new `<data>` with only
  `conversations/<id>.db` resumes the conversation with all its context
  (`agy --conversation <id>`). agy does not need `brain/<id>/`,
  `conversation_metadata.json`, `conversation_summaries.db`, `annotations/` or
  other files of the old host. It makes them again.
- **R-2. The log must come with the db.** Without
  `brain/<id>/.system_generated/logs/transcript_full.jsonl`, agy makes a new
  log that starts at the next step. With a copy of the log, agy appends to it:
  the file keeps its inode and all its earlier bytes. agy does not make the
  log from the chunk files (`logs/chunks/transcript_full/`); the chunks and
  `transcript.jsonl` start again at the next step. Nothing in Hyperspace reads
  them.
- **R-3. The db layout.** WAL mode, pages of 32 KiB, incremental auto-vacuum,
  `user_version` 1. The tables are `trajectory_meta`, `steps`, `gen_metadata`,
  `executor_metadata`, `parent_references`, `trajectory_metadata_blob` and
  `battle_mode_infos`. Each table has a primary key of one column. The values
  are protobuf blobs. A short conversation is 480 KiB, the largest
  conversation on the workstation is 1.7 MiB after 76 steps.
- **R-4. The db changes in place.** In one turn, 9 of 15 pages changed, and
  the WAL grew to 3.6 MiB. At a clean exit, agy checkpoints the WAL and
  removes it. Rows change too: a turn adds `steps` rows and changes an earlier
  `gen_metadata` row. `/rewind` deletes `steps`, `gen_metadata` and
  `executor_metadata` rows, and replaces the `trajectory_meta` row.
- **R-5. A db from rows resumes.** A new db with the same schema SQL, the same
  pragmas, the same rows and the same `user_version` resumes with all its
  context. Without `user_version` 1, agy says "trajectory db is not
  initialized" and starts a new conversation.
- **R-6. An unknown id starts a new conversation.** If agy cannot load the
  conversation of `--conversation <id>`, it logs "not found, ignoring
  --conversation flag" and starts a new conversation with a new id. It gives
  no error.
- **R-7. The workspace is in the db.** `trajectory_metadata_blob` holds a
  protobuf with the conversation id (field 6), the workspace URI (field 7, and
  field 1 field 1) and the project id (field 18). agy runs the commands of a
  resumed conversation in that workspace, not in the directory where agy
  starts. If the db has no workspace, agy uses its start directory. When the
  probe changed fields 1 and 7 to a new `file://` URI, agy ran the commands in
  the new directory.
- **R-8. Trust and project.** The trust prompt (G-7) checks the start
  directory of agy. A `trustedWorkspaces` entry in `settings.json` that the
  probe wrote before the start removed the prompt. Each conversation names a
  project (`default-cli-project`), and agy reads its file from
  `~/.gemini/config/projects/<project>.json`, which is outside `<data>`.
  Without that file, agy shows "Invalid Project … Use /fork" but continues the
  turn.
- **R-9. Cost.** zstd compresses a db to 5–12% of its size (25–210 KiB for the
  conversations on the workstation). The rows alone compress to the same size.
  A whole db for each change costs the square of the conversation length, and
  a db larger than 8 MiB cannot be a blob.
- **R-10. Read access.** A read-only SQLite connection reads a db that agy
  writes. One read transaction gives one consistent state, also with a WAL. An
  open of a db with no WAL leaves an empty `-wal` file and a `-shm` file. agy
  accepts them.
- **R-11. Side files.** `brain/<id>/.system_generated/` has
  `steps/<n>/output.txt` (full tool outputs; the `steps` rows hold their
  absolute paths), `messages/*.json` (messages to the agent, and `read.json`),
  `subagents/<child>.json` and `tasks/*.log`. `brain/<id>/` also has
  `scratch/` and `.user_uploaded/`. On the workstation, `steps/` is at most
  360 KiB for one conversation.
- **R-12. Subagents.** A subagent is a separate conversation, with its own
  `.db` and `brain/<child>/`. The links:
  `brain/<parent>/.system_generated/subagents/<child>.json` (with
  `conversationId` and `spawnStepIndex`), fields 5 (parent id) and 6 (root id)
  of the child's `trajectory_metadata_blob`, and `parent_conversation_id` in
  `conversation_summaries.db`. After a restore of a parent without its child,
  a message to the child fails with `recipient … not found`.
- **R-13. Fork.** `/fork` copies the db under a new id. In the copy,
  `trajectory_meta` has a new `trajectory_id` and the new id, field 6 of
  `trajectory_metadata_blob` is the new id, and a new `parent_references` row
  names the source (field 6) and the step of the fork (field 2). The `steps`
  rows do not change, and they still contain the source id. The fork's
  `transcript_full.jsonl` starts at the fork; agy does not copy the source
  log. `/rewind` also adds a `parent_references` row, to its own conversation.
  A second probe (phase 4) gave the details. `/fork` also writes a new time (a
  timestamp message) in field 2 and a new UUID in field 3 of
  `trajectory_metadata_blob`; agy's index has that UUID too. A turn does not
  change fields 2 and 3. A `parent_references` row has, in order: field 1, the
  `trajectory_id` of the source (for a rewind, the replaced trajectory); field
  2, the index of the last step that the copy keeps; fields 3, 4 and 5, the
  varints 4, 15 and 2 in each row of a fork and of a rewind (their meaning is
  not known); field 6, the conversation id. A fork keeps the rows of its
  source, so the rows of a fork of a fork name the first source, then the
  second.
- **R-14. Log after a rewind.** `/rewind` does not change
  `transcript_full.jsonl`. agy appends the new steps with step indexes that
  the log already has. G-2 thus holds also for rewinds.
- **Not measured.** `agy conversations compact` (no probe conversation was
  large enough). The changelog says that it rewrites the db and keeps a backup
  of the original. The row log (below) covers each change of rows.

## The row log

The adapter backs up a db as a log of its rows, not as a copy of its file.

- **File.** Each agy session gets one more log, `db.jsonl`. The adapter writes
  it in the client state directory,
  `$XDG_STATE_HOME/hyperspace/agy/<source>/<id>/db.jsonl`, never in `<data>`.
  The sync engine backs it up as any other log, with the usual cursors,
  generations and leases. Its records have no activity.
- **Records.** One JSON object for each line:
  - `{"op": "schema", "user_version": 1, "page_size": 32768, "auto_vacuum": 2, "sql": [...]}`:
    the `sql` of each table and index of `sqlite_master`, in order. It is the
    first record, and it comes again when the schema or a pragma changes.
  - `{"op": "put", "table": "steps", "key": 4, "row": {...}}`: a new or
    changed row. The columns are by name. A blob value is
    `{"b64": "<base64>"}`.
  - `{"op": "del", "table": "steps", "key": 4}`: a row that is gone.

  The key is the primary key of the table, or the `rowid` for a table without
  one. The adapter knows only that the file is SQLite, not the meaning of the
  tables.

- **Update.** At each sync of the session, before the adapter gives the file
  list, it opens the db read-only, reads all tables in one read transaction,
  and compares each row with the hash that it recorded for that key. It
  appends a `put` for each new or changed row and a `del` for each key that is
  gone, then records the new hashes in a file next to `db.jsonl`. If the
  hashes are lost, it reads them again from the local `db.jsonl`. It reads the
  db only when the db or its WAL changed size or mtime since the last read.
- **Order.** The file list gives `transcript_full.jsonl` first and `db.jsonl`
  after it. Thus the backup of the db is as new as the backup of the log, or
  newer. A restore can then give a log that lacks the last steps of the db.
  agy appends after the restored log, so the gap stays in the backup of the
  log. The db, which agy resumes, has the steps.
- **Compaction.** When `db.jsonl` is larger than 1 MiB and larger than four
  times a snapshot of the current rows, the adapter writes a new local file
  with a `schema` record and one `put` for each row, and puts it in place of
  the old file. The sync engine sees a rewrite and makes a `rewrite`
  generation, as for any rewritten log. The server keeps the old generation.
- **Cost.** About the compressed size of the rows (R-9), plus one copy of each
  changed row. A turn adds its new steps and a few changed metadata rows.

## Files of an agy session

| Server path                                    | Kind | Local file                                                |
| ---------------------------------------------- | ---- | --------------------------------------------------------- |
| `transcript_full.jsonl`                        | log  | `brain/<id>/.system_generated/logs/transcript_full.jsonl` |
| `db.jsonl`                                     | log  | `$XDG_STATE_HOME/hyperspace/agy/<source>/<id>/db.jsonl`   |
| `brain/.system_generated/steps/<n>/output.txt` | blob | the same path under `brain/<id>/` (tool results)          |
| `brain/.system_generated/messages/<name>`      | blob | the same path under `brain/<id>/`                         |
| `brain/.system_generated/subagents/<name>`     | blob | the same path under `brain/<id>/`                         |
| `brain/.system_generated/tasks/<name>`         | blob | the same path under `brain/<id>/`                         |
| `brain/.user_uploaded/<name>`                  | blob | the same path under `brain/<id>/`                         |

The adapter does not back up `scratch/`, `logs/chunks/` or `transcript.jsonl`
(R-2), or files outside `brain/<id>/` and `conversations/<id>.db`. A blob that
grows past the body limit becomes a log, as the main spec says.

## Subagents

Part 1 makes each agy subagent a child session (`links.parent`). The child
sessions of an agy session move with it:

- After a restore of an agy session, the client restores each child session
  that has no local copy (the `parent=` filter of the session list), with the
  same options and in the same target workspace, and then the children of that
  child. Each child is a separate restore, with its own lease request. A child
  that fails (for example, it is conflicted, or a different host holds its
  lease) does not stop the other children, and does not undo the restore of
  the parent. The restore names the children that it restored and those that
  failed.
- A teleport (send) of an agy session surrenders the leases of its children
  too.
- A child session can also be restored alone.
- `restore --held` brings the children of each session that it restores. A
  held child that has no local copy, and whose parent the host does not
  restore, is restored alone.

## Restore

`hyperspace restore <sid>` for an agy session follows "Restore" in the main
spec. The steps that are specific to agy:

1. **Resumable local copy.** `<data>/conversations/<id>.db` exists. If it
   exists and its rows are the same as the rows of the active branch of
   `db.jsonl`, nothing changes in the db, and the restore writes only the
   files that are missing. Else the restore stops, and `--force` moves the old
   copy aside (see "Move aside").
2. **Download.** All selected files of the session and of its children, before
   any local change.
3. **The db.** The adapter replays `db.jsonl` into a temporary file in
   `<data>/conversations/`: it sets the pragmas, runs the schema SQL, inserts
   the last `put` of each key that has no later `del`, and sets
   `user_version`. Then it renames the file to `<id>.db`.
4. **The workspace.** If the target workspace is not the workspace of the db
   (R-7), the adapter writes the target `file://` URI into fields 7 and 1 of
   `trajectory_metadata_blob`, in the new db only. It first checks that field
   6 is the session id. If the check fails (a different agy format), the
   restore stops and says that it can restore the session only in its recorded
   workspace. A db that records no workspace does not change: agy then uses
   its start directory. The server bytes do not change; this is the same rule
   as the use of the start directory by Claude Code.
5. **The other files.** The log and the blobs, with the server bytes, into
   `brain/<id>/`. The local `db.jsonl` with its cursor, and the row hashes.
6. **Project.** If `~/.gemini/config/projects/default-cli-project.json` does
   not exist and the db names that project, the adapter writes it with the
   content that agy writes at its first start (R-8). For a different project,
   it prints a warning.
7. **Lease, cursors, arrival** as in the main spec. The rollback removes the
   new db, the new files and the new local `db.jsonl`.
8. **Resume.** The restore prints `agy --conversation <id>`. With `--resume`,
   it runs that command in the target workspace.

The restore does not change `trustedWorkspaces` (see "Decisions").

`--no-tool-results` skips `steps/<n>/output.txt`. The `steps` rows hold the
absolute paths of these files (R-11). The paths change when `HOME` changes.

## Restore of held sessions on a runner

The `agy` driver of part 1 gets the `--resume-held` behaviors of the launcher
options spec:

- At the start, the launcher runs `restore --held` for the harness `agy`: each
  root agy session whose lease this host holds and that has no local db, with
  its children. A restore that fails is tried again with the backoff of today.
- At each tick, the driver resumes the held agy sessions that are `working`,
  or `waiting` with wake `local`, as part 1 resumes a session for a wake: in
  tmux, with the status message as the first prompt.
- A held session with a pending restore marker is not resumed (main spec).
- If the workspace is not trusted, the resume fails with the trust reason of
  part 1.

The runner needs `<data>` and `~/.gemini/config/` only for its login and
settings. The conversations come back from the server.

## Teleport (send)

`hyperspace teleport <sid> [--to HOST]` for an agy session:

1. The session, and each child, must not run on this host: no process holds
   its presence lock (G-4). The children are the child sessions that the
   server has (the `parent=` filter) and those that agy's index names, and
   their children.
2. Sync the session and its children, with a new read of each db. Stop if the
   server does not have each byte, also of `db.jsonl`. A child whose lease a
   different host holds, or that is not held, is skipped: the teleport does
   not sync it, move it or surrender it, and names it.
3. Move aside the local copy of the session and surrender its lease. Then do
   the same for each child. A child whose surrender fails keeps its local
   copy, and the teleport names it. It does not undo the teleport of the
   parent; the user can teleport the child alone.

**Move aside.** The adapter renames `conversations/<id>.db` (and a `-wal` or
`-shm` file, if one exists) to `<id>.db.hyperspace-surrendered-<time>`, and
`brain/<id>/` to `brain/<id>.hyperspace-surrendered-<time>/`. It also renames
the directory of the local `db.jsonl` (with its row hashes), with the same
suffix. Then agy cannot load the conversation. Discovery skips the directory.
The adapter refuses the move while a process has the conversation open (G-4),
and also if it cannot read the locks (see "Changes to the restorer" in the
harness plugins spec). A later restore on this host starts with no old row
log. A later `agy --conversation <id>` on this host starts a new conversation
(R-6); the driver of part 1 sees the different id and reports a failure. The
loss of a lease uses the same move.

## Fork

`hyperspace fork <sid>` for an agy session makes the fork on the client, with
no agy process, as agy's `/fork` does (R-13):

1. The server gives the new id.
2. The adapter replays the branch of `db.jsonl` into a new db. It changes the
   `trajectory_meta` row (a new random `trajectory_id`, and the new id),
   fields 2 (the time of the fork), 3 (a new UUID) and 6 (the new id) of
   `trajectory_metadata_blob`, and adds a `parent_references` row with the
   layout of R-13 that names the source. It does not change the `steps` rows,
   as agy does not. The fork's db is thus the db that `/fork` makes, and the
   detection below gives the correct link also for a fork of a conversation
   that agy forked (see "Decisions"). The server records `forked_from` too.
3. It writes a new `db.jsonl` from the new db (a snapshot), and copies
   `transcript_full.jsonl` without change: its records do not contain the
   conversation id. Unlike agy's `/fork`, the fork's log thus has the history.
4. It copies the blobs, uploads all files as the new session, and restores it
   as the main spec says. The fork gets the title and the agy version of the
   source from the server metadata: agy keeps them outside the files of the
   conversation.

**The branch of `db.jsonl`.** `--branch G` names a generation of
`transcript_full.jsonl`. If the session is not conflicted and G is active, the
fork uses the active generation of `db.jsonl`. Else it uses the generation of
`db.jsonl` to which the host of the last append to G appended last: in a
conflict, each host appends to its own branch of each log, and the server
selects the active generation of each log separately. The manifest gives the
host of the last append to each generation as `last_host`. With an older
server, the client uses the host that made the generation.

A fork does not copy the children. The fork's agent cannot message the
subagents of the source.

## Detection of agy's own forks

A fork that the user makes with `/fork` is a new conversation, and part 1
backs it up as a new session. The adapter sets `forked_from` to the
conversation of the last `parent_references` row whose field 6 is a different
conversation id (R-13). A rewind adds a row with the conversation's own id,
and does not make a link. The earlier rows, which a fork copies from its
source, name the ancestors of the source.

## Implementation phases

Each phase is a separate PR, after part 1 is merged:

1. The row log and the side files (backup only). Unit tests with a fixture db
   made by the test.
2. Restore, `restore --held`, `--resume-held` for agy, with the children. This
   is the priority of the user.
3. Teleport (send), move aside, and the loss of a lease.
4. Fork, and the detection of agy's forks.

The client code of restore, teleport and fork calls `ClaudeCode` directly
today, also for methods that are not in the `Adapter` protocol (for example
`is_running`, `find_transcripts`, `project_dir`, `local_path`,
`fork_records`). Phase 2 moves these into the protocol, and selects the
adapter from the harness of the session.

## Security

- The row log has the same content as the db, which has the same content as
  the transcript. The server stores it as it stores transcripts, and does not
  parse it.
- The restore writes only in `<data>/conversations/`, `<data>/brain/<id>/`,
  the client state directory and the default project file. It does not write
  `settings.json`.
- The schema records come from the server, so the client does not trust them.
  The replay runs only `CREATE TABLE` and `CREATE INDEX` statements, and a
  SQLite authorizer refuses each other action: `ATTACH` (which can write a
  file anywhere), triggers, views, functions, other pragmas, and each database
  other than `main`. Values go in as parameters.

## Tests

- Unit: the row log on a fixture db (put, change, delete, schema change,
  compaction, lost hashes); the replay and its pragmas; the workspace edit of
  a fixture protobuf, and its refusal when field 6 differs; the file list.
- End to end: back up a fixture db with a fake `agy`, restore it in a second
  temporary `HOME`, and compare the rows; restore with children; `--held`;
  teleport and move aside; fork.
- A manual check with a real agy, as in the spike: restore on a second `HOME`
  and ask the agent for a fact from before the restore.

## Decisions

The user made these decisions on 2026-12-11:

- **Trust.** A runner resumes a restored session with no person at the
  terminal. Its setup trusts its workspace in `trustedWorkspaces`: trust is
  host configuration, as the agy login is. Hyperspace never writes
  `settings.json`. A resume in a workspace that is not trusted fails with the
  trust reason of part 1.
- **Subagents.** agy subagents stay child sessions, as part 1 makes them, with
  a lease for each conversation. Restore and teleport act on the root session
  and bring its children. The main spec says that Claude Code subagents are
  not child sessions; agy subagents are separate conversations of the harness,
  so the two models differ.
- **The project file.** The restore writes the default project file when it is
  missing (step 6 of "Restore").
- **The row of a fork.** `hyperspace fork` adds a `parent_references` row as
  agy's `/fork` does, with the constant fields 3 to 5 of R-13. Without it, the
  fork keeps only the rows of its source, and the detection gives the source
  of the source as `forked_from` for a fork of a conversation that agy forked.
  The risk: the meaning of fields 3 to 5 is not known.
- **Children in a teleport.** The teleport surrenders the root first, then
  each child. If a child fails, the teleport keeps the surrender of the root,
  as a restore does (step 3 of "Teleport (send)").
- **The row log in a move aside.** The move aside also renames the directory
  of the local `db.jsonl`. The server has each byte of it, so no data is lost.
  A restore on this host then does not use an old row log.

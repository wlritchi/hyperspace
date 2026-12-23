# Hyperspace: transcript search

Status: accepted. Date: 2026-12-21. This spec uses the terms of the
[main spec](2026-10-12-hyperspace.md), the
[status spec](2026-10-15-session-status.md), the
[attach spec](2026-11-29-attach.md) and the
[harness plugins spec](2026-12-14-harness-plugins.md).

## Problem

The filter of `hyperspace attach` (`/`) finds a session only by a
case-insensitive substring of its title, its note and some other cells. It
finds only the sessions that the client loaded: the open sessions and the last
`attach_recent_done` done sessions. A session that was done long ago never
matches. The user cannot find a session by what was said in it.

## Goals

- The filter also finds sessions by the text of their transcripts: the prompts
  of the user, the replies of the agent and the tool calls.
- The filter finds all sessions that the credential can read, also the
  sessions that the client did not load.
- Matches on the title and the note come before matches in the transcript.
- Semantic search: the filter also finds sessions whose transcript has the
  meaning of the query, without the same words. It runs automatically after a
  longer pause in the typing.
- `hyperspace search QUERY` gives the same results on the command line.
- The server stays a store that does not parse transcripts. The harness
  plugins extract the text.
- A reader that has no plugin for the harness of a session (for example a
  mobile app and a harness of a third party) can show the passages of the
  session as its text.
- The embedding model and the vector store are behind small interfaces. A
  later change can add a remote Ollama server, an embedding API of a third
  party, or a vector database, as a setting of the server.

## Non-goals

- Answers to questions about transcripts (retrieval for an LLM).
- Search inside one session (`hyperspace tail` and the harness do that). A
  reader can get the passages of a range of a log (see "Passage read"), but
  the server does not search them.
- Search of tool results, files and blobs. They are large, and most of their
  text is output of programs.
- A server that makes the text of old sessions itself. Only clients run
  harness code (see "Backfill").
- A remote embedding provider or a vector database in this version.

## Facts

- In the Claude Code transcripts of one workstation (241 sessions), the logs
  had 3.2 GB of JSONL and 5.2 MB of text in the text blocks of the user and
  the agent. The text to index is approximately 1/600 of the log bytes. Thus
  the server indexes extracted text, not log bytes.
- `ibm-granite/granite-embedding-small-english-r2` (Apache 2.0, 47M
  parameters, 384 dimensions, 8192 input tokens, trained also for code and
  conversations) embedded 20,000 characters each second on one 2026
  workstation CPU, through `fastembed` (ONNX Runtime). One query took 17 ms.
  The 5.2 MB above take approximately 4 minutes. `nomic-embed-text-v1.5`
  (quantized) was half as fast, with 768 dimensions. `Qwen3-Embedding-0.6B` is
  larger and slower again.
- SQLite FTS5 with the `trigram` tokenizer finds substrings without regard to
  case, as the filter does today. A query needs at least 3 characters to use
  the index.

## Model

### Passages

A _passage_ is a part of the text of one log of a session: one prompt of the
user, one text block of the agent, or one tool call. It has these fields:

- `start` and `end`: the byte range in the log of the record that has the
  text. A record can give more than one passage (for example two tool calls).
  The passages of one upload are in the order of `start`.
- `role`: `user`, `agent` or `tool`.
- `text`: the text for search. A plugin makes a tool call into one short line
  (the tool name and its short arguments, as `hyperspace tail` shows it).
  `text` has at most `MAX_PASSAGE` (16 KiB) of UTF-8. The plugin cuts longer
  text.

The harness plugin decides which logs and which records give passages. For
Claude Code, only the main transcript (`transcript.jsonl`) gives passages,
from prompts (`is_prompt`), text blocks of the agent that are not in a side
chain, and tool calls. Meta records, compaction summaries, tool results and
thinking blocks give no passages.

### Coverage

The passages of a session belong to the generations of its logs. The
_coverage_ of a generation is the byte offset up to which a client extracted
its text, and the _extractor_ that did it: a string from the plugin, for
example `claude-code/1`. A plugin changes its extractor string when its
extraction changes, so that a backfill can extract the text again.

- A generation that has no coverage is covered up to its `fork_offset` (0 for
  a root generation). The bytes before the fork offset belong to the parent,
  and the parent's passages cover them.
- An upload covers a range `[start, end)` that begins at the current coverage
  end. It moves the coverage end to `end`, also when the range has no passages
  (for example only tool results).
- An upload with a different extractor must start at the fork offset. It
  replaces all passages of the generation.
- Coverage ends at a record boundary, because the client extracts complete
  records (`commit_boundary`).

Search covers all generations of a session, also the branches that are not
active. A session matches if any of its text ever matched. This is correct for
search: the user looks for a session, not for a branch.

### Embeddings

The server embeds the passages of the roles `user` and `agent`. Tool calls are
in the text index only: their words are names and paths, which the text index
finds better.

A passage longer than `EMBED_WINDOW` (2000 characters) gives more than one
_chunk_: windows of 2000 characters with 200 characters of overlap. Each chunk
has one vector. A vector records the model that made it. When the configured
model changes, the vectors of the old model are not used, and the embed worker
makes new ones.

## Server

### Storage

The server keeps the search data in a second SQLite file,
`$HYPERSPACE_DATA_DIR/search.sqlite3`, not in `index.sqlite3`:

- The data is derived. An operator can delete the file; then clients must
  backfill again (see "Backfill"). A backup can include it or not.
- The index warmer reads all of `index.sqlite3` again and again. The search
  data must not make that work larger.
- A later vector database replaces only the vector part of this file.

Tables (the file has its own schema version and migrations):

```
coverage(generation TEXT PRIMARY KEY, account, harness, session_id,
         extractor, end)
passages(id INTEGER PRIMARY KEY, generation, account, harness, session_id,
         start, end, role, text)
passages_fts  FTS5(text, content='passages', content_rowid='id',
                   tokenize='trigram')
vectors(chunk INTEGER PRIMARY KEY, passage, model, vector BLOB)
meta(key PRIMARY KEY, value)       -- e.g. the deletion counter
```

The store writes `passages` and `passages_fts` in the same transaction; there
are no triggers. A vector is float32, little endian, normalized to length 1.

### Purges

The generation ids are unique in the index. The search file keys its rows by
generation id, and the index is the source of truth:

- `purge_session` and `purge_generation` delete the search rows of the purged
  generations after the index transaction commits. `scripts/purge.py` does the
  same, because it uses the same store code.
- At start, the server deletes the search rows of generations that are not in
  the index. This removes rows that a stop between the two commits left. The
  sweep reads the generation of each passage, so it runs in a background
  thread and does not delay the listen. Search results go through the index
  (see the next rule), so a purged text does not show before the sweep ends.
- Each search result goes through the index: the server maps the generation of
  each hit to its session in the index, and drops a hit whose generation is
  not there. Thus a purged text never shows, also before the clean-up.
- A deletion increments a counter in `meta`. The vector cache of the server
  loads again when the counter changes (see "Vector index").

### Embedding provider

`lib/embedding.py` defines the interface:

```python
class Embedder(Protocol):
    model: str          # stable id, recorded with each vector
    def embed_documents(self, texts: Sequence[str]) -> Vectors: ...
    def embed_query(self, text: str) -> Vectors: ...  # one row
```

`make_embedder(spec, model_dir, threads, local_dir)` makes one from the
setting `HYPERSPACE_EMBEDDER`:

- `fastembed:<model>`: a local ONNX model through `fastembed`. The server
  downloads the model on first use into `HYPERSPACE_MODEL_DIR` (default
  `$HYPERSPACE_DATA_DIR/models`). The default value of the setting is
  `fastembed:ibm-granite/granite-embedding-small-english-r2`. If `HF_HOME` is
  not set, the server sets it to `<model dir>/huggingface` at startup: the
  download also writes logs and staging files there, and the container of the
  chart has a read-only root file system.

  If `HYPERSPACE_LOCAL_MODEL_DIR` is set, the server never downloads the
  model, and it does not use `HYPERSPACE_MODEL_DIR`. It loads the model files
  from that directory, which has the layout of the Hugging Face repository of
  the ONNX files (for example `tokenizer.json` and `onnx/model.onnx`). The
  server keeps the SHA-256 of each file that `fastembed` reads, for a fixed
  revision of the repository (`PINNED_MODELS` in `lib/embedding.py`). Before
  the first use, it checks each file. If a file is missing or has a different
  hash, the embed worker logs the names of the bad files and tries again later
  (see "Embed worker"); the server does not load the model. A model that has
  no pinned files does not start the server. The server also sets
  `HF_HUB_OFFLINE=1`, and it writes nothing in the directory.

- `hash[:<dimensions>]`: a deterministic bag-of-words vector, for tests. It
  needs no model.
- `none`: no embeddings; no semantic search.

The module imports `fastembed` only when the setting names it. A later
provider (`ollama:<url>#<model>`, an API of a third party) is one more class
and one more prefix. The vector of a remote provider can have a different
number of dimensions; the vectors record their model, so the dimensions of one
model are always the same.

`HYPERSPACE_EMBED_THREADS` (default 2) limits the threads of the local model,
so that the embed worker does not slow the requests.

### Embed worker

A daemon thread, like the index warmer. When the embedder is not `none`, it
loops:

1. Find up to 64 passages of the roles `user` and `agent` that have no vector
   of the current model, the oldest first.
2. Make their chunks, embed them, and write the vectors in one transaction.
3. If it found passages, continue at once; else sleep 5 seconds. After an
   error (for example the model download fails), log it and sleep 60 seconds.

The server starts and answers requests before the model is ready. Until then,
a semantic search gives the text results only (see "Search").

### Vector index

`lib/vectors.py` defines the interface:

```python
class VectorIndex(Protocol):
    def search(self, account: str, query: Vectors, limit: int)
        -> list[tuple[int, float]]: ...  # (passage id, similarity), best first
```

The first implementation keeps the vectors of the current model in
`search.sqlite3`, and in memory as one numpy matrix for each account. A search
is a product of the matrix and the query: at 100,000 chunks of 384 dimensions
this takes a few milliseconds. The server loads the matrix on the first search
of an account, adds the rows that the worker wrote since then at each search,
and loads again when the deletion counter changes. A later vector database
implements the same interface.

### HTTP API

| Method and path                                                           | Scope            | Purpose                                                      |
| ------------------------------------------------------------------------- | ---------------- | ------------------------------------------------------------ |
| `GET /sessions/{harness}/{sid}/text`                                      | `read`           | The coverage of each generation of the session               |
| `PUT /sessions/{harness}/{sid}/generations/{gen}/text`                    | `append`, `read` | Add the passages of a range of a generation (see below)      |
| `GET /sessions/{harness}/{sid}/generations/{gen}/text?start=&end=&limit=` | `read`           | The passages of a range of a generation (see "Passage read") |
| `GET /search?q=&mode=&limit=&harness=`                                    | `read`           | Search (see "Search")                                        |

The capability is `search`. A server without it gives no search, and the
client keeps the filter of today.

`GET .../text` gives
`{"generations": {"<gen>": {"path", "length", "fork_offset", "extractor", "end"}}}`
for each generation of each log of the session. A generation without coverage
has the extractor `""` and the end `fork_offset`. The backfill needs nothing
more: it does not read the manifest.

`PUT .../text` takes
`{"extractor": "…", "start": S, "end": E, "passages": […]}`:

- The credential needs `append`, and the session must be readable by it. The
  upload does not need the lease: a backfill on one host adds text to sessions
  of other hosts.
- The body is JSON, and can be zstd-compressed as for an append.
- `E` must not be more than the length of the generation. Each passage must be
  in `[S, E)`, in the order of `start`, with a valid role and text. An upload
  has at most `MAX_PASSAGES` (20,000) passages.
- If the generation's coverage has the same extractor: `S` must be the
  coverage end. If `E` is not more than the coverage end, the upload is a
  repeat, and the server answers 200 with no change. Otherwise, if `S` is not
  the coverage end, the server answers `409 text_gap` with the coverage end.
- If the extractor is different (or there is no coverage), `S` must be the
  fork offset; the upload replaces the passages of the generation.
- The answer gives the new coverage.
- The text counts in the byte quota of the credential.

The server cannot check that the text is the text of the log. A credential
that can append to a session can put any text in its search data. This is the
same trust as for the log itself.

### Passage read

The capability is `passages`. A server with it gives the passages of a range
of a generation to a reader:
`GET /sessions/{harness}/{sid}/generations/{gen}/text?start=S&end=E&limit=N`.

- `S` and `E` are byte offsets in the generation, as for
  `GET .../generations/{gen}`. The defaults are 0 and the length of the
  generation. The server makes `E` the length if it is more. If `S` is more
  than `E`, the server answers `400 bad_range`.
- A passage is in the range if its `start` is in `[S, E)`. Its `end` can be
  after `E`: the reader can ask for a range that does not end at a record
  boundary.
- The range includes the bytes that the generation inherits. The passages of
  the bytes before the fork offset come from the parent generation (and from
  its parents), as the bytes do. A passage of a parent is in the range only if
  it ends at or before the fork offset. Thus a record across the fork offset
  has no passage there.
- `N` is the most passages, default 500, at most `MAX_PASSAGE_READ` (2000).
  The text of the passages is also at most 8 MiB of UTF-8. If the range has
  more, the server gives the passages nearest to `E` and moves `start` of the
  answer to the `start` of the first passage that it gives. It does not
  separate the passages of one record (the same `start`), and it always gives
  the passages of at least one record. The server cuts at the start of the
  range because a reader usually shows the last turns first. To show more, the
  reader asks for the range `[S, start)`.

The answer:

```
{"generation": "<gen>", "length": L, "fork_offset": F,
 "start": S, "end": E,
 "covered": [{"start": A, "end": B, "extractor": "…"}],
 "passages": [{"start", "end", "role", "text"}]}
```

- `passages` are in the order of `start`.
- `covered` gives the parts of `[start, end)` that have passages, in the order
  of `start`: for each generation of the range, the part before its coverage
  end. All passages that start in a covered part are in the answer. A part of
  the range that is not covered has no text on the server yet (the client did
  not send it, or the generation has no coverage). The reader uses its own
  fallback for that part, for example its best guess from the log. The
  `extractor` of a part tells which plugin made its text.
- A generation without coverage, and a log that the plugin does not index,
  give no `covered` parts and no `passages`. This is not an error.

Access and audit:

- The credential needs `read`, and the session must be readable by it, as for
  a log read. A generation of another session gives `404`, the same answer as
  a generation that does not exist.
- The server writes one read audit row, `what = "text:<gen>"`, as it writes
  `log:<gen>` for a log read.
- The server checks access and finds the generation and its parents in one
  read snapshot of the index, then reads the passages from the search data and
  queues the audit row (see "Audit" in the main spec). A purge deletes the
  generation from the index before it deletes the search rows. A read that
  starts after the purge commits does not find the generation in the index.
  Generation ids are unique, so the rows that a stopped purge left (see
  "Purges") belong to no generation that the server can find.

### Search

`GET /search` takes:

- `q`: the query, 1 to 500 characters.
- `mode`: `text` (default) or `hybrid`.
- `limit`: sessions, default 50, at most 200.
- `harness`: optional.

It finds sessions in the account of the credential that the credential can
read. It gives `{"results": [...], "semantic": bool}`. Each result has the
`session` (a `SessionSummary`, as in the session list), the `match` (`title`,
`note`, `text` or `semantic`) and up to 3 `snippets` (`{"role", "text"}`).
`semantic` is true if vectors ranked the results.

The order:

1. Sessions whose title or note has `q` as a substring, without regard to
   case. The title matches come first, and then the newest first. This is the
   search of the session list (see "Session list filter").
2. Sessions with passages that have `q` as a substring (FTS5, at least 3
   characters), by the best BM25 rank of their passages.
3. In `hybrid` mode, the 2nd group is ranked again with the semantic results:
   the server takes the best 200 passages by text and the best 200 passages by
   vector, makes each a ranked list of sessions, and joins the two lists with
   reciprocal rank fusion (k = 60). A session from the vectors only has the
   match `semantic`. At most 10 sessions come from the vectors only, and a
   vector hit counts only if its similarity is more than `min_similarity`
   (default 0), so that a query with no good match does not fill the results
   with noise. If the embedder is `none` or has no vectors yet, `hybrid` gives
   the `text` results with `semantic: false`.

A snippet of a text match is a window of the passage around the first match
(40 characters before it, 160 after it), with the match between the characters
U+0002 and U+0003. A snippet of a semantic match is the start of the chunk.
The client removes the two characters or shows the match in bold.

The server queues one read audit row (`what = "search"`) for each session of
the results that has snippets (see "Audit" in the main spec).

### Session list filter

The `title` filter of `GET /sessions` stays. A new filter `text` matches a
substring of the title or of the note of the latest status, without regard to
case. The search endpoint uses it for its first group. It is a filter in
Python on the rows that SQL returns, like `title`.

## Client

### The search part

Interface version 9 adds an optional part `search` to `Harness`:

```python
class Search(Protocol):
    # The extractor string, for example "claude-code/1".
    extractor: str
    def indexed(self, rel_path: str) -> bool: ...
    def passages(self, data: bytes) -> list[Passage]: ...
```

`passages` takes complete records (`data` starts at a record boundary) and
gives the passages with offsets in `data`. It ignores a line that is not a
complete record. The Claude Code, agy and Codex plugins give it.

### Sync

After `sync_log` appends a log that the search part indexes, and the server
has the capability `search`, the client sends the text of the new records:

1. The client keeps the extractor and the coverage end of each generation in
   its state (key `search_text:<harness>:<sid>:<gen>`). If it has none, or its
   extractor is different, it reads the coverage of the session from the
   server.
2. It reads the local file from the coverage end to the end of the appended
   bytes, cut at the last record boundary, in parts of at most 2 MiB. A record
   longer than a part is read whole.
3. It sends the passages of each part. A `409 text_gap` gives the coverage end
   of the server; the client continues from it.

The text step does not stop the sync of the session. An error is logged, and
the next sync, or a backfill, sends the text. A `429` (the byte quota) stops a
sweep, as it does for an append.

### Backfill

`hyperspace backfill-search [--harness H] [--since AGE] [--dry-run]` sends the
text of sessions that have none, or whose extractor is old. It reads the
session list (all statuses), and for each session whose harness has a `search`
part, `GET .../text`. For each indexed log and each generation whose coverage
is less than its length or has an old extractor, it reads the log bytes from
the server (as `hyperspace tail` does), extracts and sends them. It shows its
progress, and it can stop and start again: the coverage on the server is the
progress. With `--dry-run` it only counts the log bytes.

The backfill reads each log through the server, so the server writes a read
audit row for each one. A backfill of all sessions reads all main logs once.

### `hyperspace search`

`hyperspace search QUERY [--text] [--harness H] [--limit N] [--json]` gives
the results of `GET /search` in `hybrid` mode (with `--text`, `text` mode):
one line for each session, as `hyperspace ls`, and its snippets under it.

### The attach list

The filter (`/`) is a live edit: the list filters the loaded rows at each key,
as the filter of today does on Enter. ↑ and ↓ move the selection, Enter ends
the edit and keeps the filter, and Esc clears it. In addition, when the server
has the capability `search`:

- 300 ms after the last key, and if the filter text has at least 3 characters,
  the list sends `GET /search?mode=text` in a thread.
- 1500 ms after the last key, it sends `mode=hybrid`. Its results replace the
  results of `text`. The searches continue after the edit ends.
- Only one search runs at a time. The list shows only the answer for the
  current text, and ignores the answers for older texts.
- A failed search shows `the search failed` on the status line, and does not
  run again for the same text and mode.
- Below the rows that the filter shows today, a group "Search" shows the
  results whose session is not one of those rows, in the order of the server.
  A row of this group shows the first snippet in the note column. A session
  that the client loaded uses its loaded row, so its local state and its
  action are the same as in its usual group.
- While a query runs, the status line shows `searching…`.
- A done session in the group attaches as a recently done session does.

## Compatibility

- A client without search support ignores the new capability.
- A reader asks for passages only from a server with the capability
  `passages`. An older server answers `405` for the route.
- A new client with an old server: no capability, no search requests, no text
  uploads.
- A plugin of interface version 8 does not load in a client of version 9. The
  Codex plugin changes with the client, as before.
- The server image adds `fastembed`, `onnxruntime` and `numpy`. With
  `HYPERSPACE_EMBEDDER=none`, the server does not import them.

## Phases

1. Session list filter `text`, the search endpoint with the title and note
   group, and `hyperspace search` and the attach group for it.
2. Passages: the search part of the three plugins, the text endpoints, the
   FTS5 index, the sync step, the backfill, and the text group of the search.
3. Embeddings: the embedder and vector index interfaces, the local provider,
   the embed worker, and `hybrid` mode.
4. Passage read: the read route for the passages of a range, and the
   capability `passages`.

## Decisions

- The harness plugins extract the text on the clients; the server indexes text
  that it does not parse.
- The search data is in a separate SQLite file, and the index is the source of
  truth for what exists.
- The server makes the embeddings, with a local model by default, behind an
  interface that a remote provider can implement later.
- The first vector index is a brute-force search in memory, behind an
  interface that a vector database can implement later.
- Semantic search runs without a key press, after a pause in the typing.
- The default model is `granite-embedding-small-english-r2`: open license,
  small, fast on a CPU, a long input, and trained for code and conversations.

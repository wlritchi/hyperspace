# Plan: the origin link of follow-up sessions

Spec: [2026-11-30-followups](../specs/2026-11-30-followups.md), section
"Origin and parent". The other sections of that spec ("Agent guidance" and
"Idle stop") have plans of their own.

## Steps

1. Protocol: `CAP_SESSION_ORIGIN = "session-origin"` in `CAPABILITIES`. The
   optional field `origin` in `LaunchRequest` and `Launch`, and
   `validate_launch_request` checks it as it checks `parent`. The comment on
   `SessionMetadata.links` names `origin`.
2. Store: a migration adds the column `origin`, fills it from `links.origin`
   of the copied metadata with the same rules as `parent`, and adds the index
   `sessions_origin` on `(account, origin, activity)`. `_FILL_COPIES` fills
   `origin` for metadata events of an older server. `add_metadata` writes
   `origin`. `top_level` does not change. `list_sessions_page` takes `origin`.
   `launch` refuses an `origin` that is not a session in the account, as it
   refuses such a `parent`.
3. Server: `GET /sessions` takes `origin=`, and the launch log line has the
   origin.
4. Client, launch: `cmd_launch` sends `origin` to a server with
   `session-origin`, else `parent`. `_direct_launch` sets `origin`.
   `launch_argv` puts `HYPERSPACE_LAUNCH_ORIGIN` in the marker.
   `ClaudeCode.launch_marker` gives the launch id, the parent and the origin.
   `save_launch_links` takes `origin`. `child_env` removes the new variable.
   When the server refuses the session link with `409`, the sync removes
   `origin` with `launch` and `parent`.
5. Client, restore and fork: `restore` keeps `links.origin` of the server
   metadata. `fork` copies `links.origin` of the source into the metadata of
   the new session. Today a fork does not keep `links.parent`, and this plan
   does not change that.
6. Client, show: `hyperspace show <id>` prints `origin`, and lists the
   sessions with `origin=<id>` under "started sessions" if the server has
   `session-origin`.
7. Tests: the migration fills `origin` and keeps `top_level`; a metadata event
   of an older server gets its `origin` copy; the `origin` filter; the launch
   check of `origin`; an old client that sends `parent`; a new client with a
   server without `session-origin`; the marker and the hook; a direct launch;
   `ls --open` and `attach` show the follow-up; restore and fork keep the
   origin; `show` prints the origin and the started sessions.
8. Docs: the main spec ("Child sessions", the capability list, the session row
   copies), the launch spec ("Request", "Start", "Parent", "Client", "Later"),
   the direct launch spec, and the attach spec.

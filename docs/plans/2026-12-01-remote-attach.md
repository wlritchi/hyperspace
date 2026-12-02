# Plan: remote attach

Spec: [2026-12-01-remote-attach](../specs/2026-12-01-remote-attach.md).

## Steps

1. Protocol: `HostInfo` gets `client: NotRequired[str]` and
   `reach: NotRequired[list[dict[str, str | int]]]`.
2. Server: `put_host` keeps `client` and `reach` within the limits of the spec
   (at most 8 entries, only string and integer values, strings of at most 4096
   characters). It drops a value that is out of the limits, as it does for
   `home` and `os`. It does not check the syntax.
3. Client, `hyperspace_client/reach.py`:
   - `Way`: one checked entry (`via`, `dest`, `port`, `namespace`, `pod`,
     `container`, `context`).
   - `parse(entry, trusted)`: a `Way`, or None for a bad entry. With `trusted`
     (local configuration), `pod` can be `<resource>/<name>` and the entry can
     have `context`.
   - `detect(env)`: the `reach` of this host when `config.toml` has none (pod,
     else SSH to the system hostname).
   - `client_path()`: the absolute path of the `hyperspace` executable.
   - `ways(record, override, via)`: the usable ways to reach a host, in the
     sequence of the spec. `which` decides if a program is on the `PATH`.
   - `argv(way, client, sid, kube_context)`: the command of the spec.
4. Config: `reach` (None when absent: detect), and `[attach]` with `via`,
   `kube_context` and `hosts.<host>` (`reach`, `client`). Bad local values are
   a `ConfigError`.
5. Registration: `sync.register_host` sends `client` and `reach`. The stamp
   contains them, so a new pod name registers again.
6. `attach.py`:
   - `load_rows` also reads `GET /hosts`, and gives each row of the group
     "Other hosts" its ways.
   - `Actions` gets the attach configuration. Enter on a `REMOTE` row with a
     way runs the command of the first way, with a confirmation before the
     first remote attach to each host in the run. With no way, or with
     `--no-remote`, it shows the teleport steps as before.
   - `Picker`: `T` shows the steps; `v` selects a way for the row's host for
     this run; the row shows `via <kind>`.
7. CLI: `hyperspace attach --no-remote`. With a session id, no confirmation.
8. Tests: unit tests of `reach.py` (checks, hostile values, sequence,
   detection, argv); a server test of the limits; end-to-end tests of
   `Actions` for remote attach, the confirmation, `--no-remote`, and `T`; a
   test that registration sends the fields.
9. Check by hand: SSH to this host (`ssh localhost`) in tmux with a probe
   session, and Ctrl+Z back to the list.

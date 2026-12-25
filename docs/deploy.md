# Deploying Hyperspace

This guide installs the server with the Helm chart, gives each host a
credential, and sets up the client and the Claude Code plugin on a
workstation. For container runners, see [runners.md](runners.md).

## 1. Install the server

The release workflow pushes the image to `<registry>/<owner>/hyperspace` and
the chart to `oci://<registry>/<owner>/charts/hyperspace`, with the same
version. You can also install the chart from a checkout (`charts/hyperspace`).

```yaml
# values.yaml
image:
  repository: registry.example.com/wlritchi/hyperspace
  # tag: defaults to the chart's appVersion
persistence:
  size: 20Gi
ingress:
  enabled: true
  className: nginx
  annotations:
    nginx.ingress.kubernetes.io/proxy-body-size: "9m"
  host: hyperspace.example.com
  tls:
    secretName: hyperspace-tls
server:
  # The ingress controller's addresses, so that rate limits see the real
  # client addresses.
  trustedProxies:
    - 10.0.0.0/8
```

```sh
helm install hyperspace oci://registry.example.com/wlritchi/charts/hyperspace \
  --version X.Y.Z -n hyperspace --create-namespace -f values.yaml
```

The chart runs one replica (the server has one writer), keeps the data PVC
when you uninstall, and makes no credentials. Clients must reach the server
over HTTPS: the client refuses plain HTTP except to a loopback address.

Set the ingress request body limit above 8 MiB, with room for compression
frame overhead. The nginx example uses 9 MiB; nginx's default 1 MiB rejects
some supported uploads. Other ingress controllers need their equivalent
setting.

About 2,000 sessions take about 500 MB on the server. The data directory only
grows, so file-level backups of the PVC (for example with restic) are
incremental.

The SQLite page caches of the server use at most 128 MiB for the writer plus
`server.readConnections` times `server.readCacheBytes` for the reads (256 MiB
in total with the defaults). Keep this total well under the memory limit of
the pod, with room for the request bodies. A request that takes longer than
`server.slowRequestSeconds` (default 1) goes to the log at INFO, with its
time, its waits for the database connections, and the names of its query
parameters.

The server reads its index files every `server.indexWarmSeconds` (default 30)
to keep them in the page cache of the pod. Without these reads, a node that
needs memory can reclaim that cache, and on network storage a list then takes
seconds (see the [latency plan](plans/2026-12-14-server-latency.md)). The
reads use about one index size of memory in the page cache. The index must
still fit: give the pod a memory request that covers the page caches above and
the index. For the lowest latency, put the PVC on storage with a low read
latency.

Before it listens, the server opens its databases and checks the generation
files on the PVC. It logs each step with its time and the bytes that it read
from storage, for example
`startup: recover the generation files: 1.204s, read 1310720 bytes from storage`,
and a last line `startup: all steps before listen`. On network storage with a
cold page cache (a new pod or a new node), these bytes set the start time: at
160 KB/s, 1 MB takes about 6 seconds. The startup probe of the chart lets the
server start for 5 minutes. To change it, set the value `startupProbe` (also
`readinessProbe` and `livenessProbe`); Helm merges your value into the
default. At a graceful stop, the server empties its SQLite WAL files, so that
the next start does not read them back.

Before the server migrates a database, it logs
`migrating the index from version N to M` or
`migrating the search data from version N to M`. After the migration, it logs
the time. A migration can read all rows of a large table. The first start
after an upgrade from 0.44 or older has two such migrations: the index fills a
new column from all segments, and the search data builds an index on all
passages. On one deployment with about 350,000 passages, this start read 445
MB and took 8 minutes, so the default startup probe was too short. For such an
upgrade, set a longer startup probe first, for example
`startupProbe: {periodSeconds: 20}` (20 minutes), and a Helm timeout that is
longer than it. Remove it after the start.

Transcript search (see the
[transcript search spec](specs/2026-12-21-transcript-search.md)) keeps its
data in `search.sqlite3` on the PVC. For semantic search, the server downloads
the model of `server.embedder` from Hugging Face into `models/` on the PVC on
first use, so the pod needs egress to it. The Hugging Face libraries keep
their other files in `models/huggingface`, unless `extraEnv` sets `HF_HOME`.
Set `server.embedder` to `none` to use text search only.

If the pod cannot reach Hugging Face, or must not use it, give the model files
to the server and set `server.localModelDir` to their directory. The server
then never downloads. It keeps the SHA-256 of each file of the default model,
checks the files before it loads them, and logs each missing or changed file.
On a machine with network access, get the files of the pinned revision:

```sh
uvx --from huggingface_hub hf download \
  onnx-community/granite-embedding-small-english-r2-ONNX \
  --revision 1dc7835ba0cb9c76a3618d0bf0c427c97671b3c8 \
  --include '*.json' --include onnx/model.onnx --include onnx/model.onnx_data \
  --local-dir granite-embedding-small-english-r2
```

Copy the directory to the PVC (for example to `/data/model-files`), or into a
volume that `extraVolumes` and `extraVolumeMounts` mount, and set
`server.localModelDir` to its path in the container. Other files in the
directory (such as the `.cache` folder of `hf download`) do not matter. Only a
model that the server pins can load from a directory; for another model, the
server does not start.

The model uses a few hundred MiB of memory, and the vectors about 1.6 KiB for
each chunk of 2000 characters. `server.embedThreads` (default 2) limits the
CPU of the model. After an upgrade to a server with search, run
`hyperspace backfill-search` once on a workstation to send the text of the
sessions that the server has already.

### Metrics

The server can serve Prometheus metrics on a separate port. The Service has
the port and the Ingress does not route it. The endpoint has no
authentication, so let only Prometheus reach it. With the Prometheus Operator:

```yaml
metrics:
  enabled: true
  port: 9139
  serviceMonitor:
    enabled: true
    # The labels that the serviceMonitorSelector of your Prometheus needs.
    labels:
      release: kube-prometheus-stack
  prometheusRule:
    enabled: true
    labels:
      release: kube-prometheus-stack
    p99Seconds: 2 # alert when the p99 of a route stays above this
    minRequests: 20 # in 15 minutes; quieter routes do not alert
    for: 15m
```

If a NetworkPolicy limits the ingress of the pod, add a rule that lets the
Prometheus pods reach the metrics port, for example:

```yaml
- from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: monitoring
      podSelector:
        matchLabels:
          app.kubernetes.io/name: prometheus
  ports:
    - port: 9139
      protocol: TCP
```

The p99 and the p50 of each route over 5 minutes:

```promql
histogram_quantile(0.99, sum by (route, le)
  (rate(hyperspace_http_request_duration_seconds_bucket[5m])))
histogram_quantile(0.5, sum by (route, le)
  (rate(hyperspace_http_request_duration_seconds_bucket[5m])))
```

The PrometheusRule records the same over 15 minutes as
`hyperspace:http_request_duration_seconds:p99_15m` and `:p50_15m`, and alerts
with `HyperspaceSlowRequests`. To find the cause of a slow p99:

- `hyperspace_store_wait_seconds{connection="writer"}`: requests that waited
  for a write by another request.
- `hyperspace_store_writer_hold_seconds`: long write transactions; a long
  commit shows slow storage writes.
- `hyperspace_index_warm_duration_seconds`: a long pass read the index from
  storage, so the kernel had reclaimed its pages.
- The container metrics of the pod (cAdvisor), for example
  `rate(container_pressure_io_stalled_seconds_total[5m])` and
  `rate(container_fs_reads_total[5m])`: time stalled on storage, and reads
  that the page cache did not serve.

## 2. Create credentials

Each host gets its own credential, bound to its host name. Create them inside
the pod; the script prints each token once.

```sh
kubectl -n hyperspace exec deploy/hyperspace -- \
  python /app/hyperspace/scripts/new-credential.py \
  --host laptop --scopes append,read,grant --read all
```

A usual choice for each host:

| Host        | Scopes                    | Read      |
| ----------- | ------------------------- | --------- |
| Workstation | `append`, `read`, `grant` | `all`     |
| Runner      | `append`, `read`, `grant` | `granted` |

The server does not know which hosts are workstations and which are runners;
the scopes of each credential and the options of its launcher decide what the
host can do. A runner with `--read granted` can read only its own sessions and
the sessions granted to it. Add `launch` to the scopes of a credential whose
host may start sessions on the other hosts of the account (see "The `launch`
scope" below). Revoke a credential with
`scripts/revoke-credential.py <credential id>`; it stops working at once.

### A credential for subspace

Subspace wakes a stopped session through `POST /v1/wake/{harness}` (see the
[wake spec](specs/2026-10-28-wake.md)). Give it a credential with the `wake`
scope and no other scope. Its host name is only a name for logs:

```sh
kubectl -n hyperspace exec deploy/hyperspace -- \
  python /app/hyperspace/scripts/new-credential.py \
  --host subspace --scopes wake,reopen
```

Put the token and the URL `https://hyperspace.example.com/v1/wake/claude-code`
in the wake configuration of subspace. A `wake` credential can call only the
wake endpoint, so a leak of it exposes no transcript. With `reopen`, its
senders can also reopen a `done` session on purpose; leave `reopen` out to
refuse that. A scheduled wake of subspace always asks to reopen its session,
so without `reopen` such a wake gets `403` and never wakes the session.

### The `launch` scope

A credential with `launch` can start a new session on a host of its account,
with a prompt of its choice, through `POST /v1/launch/{harness}` (see the
[launch spec](specs/2026-11-10-launch.md)). The launcher of that host starts
the session, and the session runs with the host's credentials (for example a
forge token). Thus give `launch` only to the hosts that may start such
sessions. For example, a fleet whose agents start sessions on each other's
runners gives it to workstations and to runners:

```sh
kubectl -n hyperspace exec deploy/hyperspace -- \
  python /app/hyperspace/scripts/new-credential.py \
  --host laptop --scopes append,read,grant,launch --read all
```

A credential with `launch` can also read and cancel the launches of its
account. A `launch` credential cannot also have `wake`. A host whose
credentials must stay apart gets no `launch` credential in its account, or its
launcher turns off `launches`.

A host does not need `launch` to start a session on itself.
`hyperspace launch` with no `--host` and a credential without `launch` makes a
direct launch: the command starts `claude --bg` itself, and the new session
records its origin, but the server keeps no launch record (see the
[direct launch spec](specs/2026-11-30-direct-launch.md)). `launches = false`
also stops a direct launch.

### Credentials from a provisioner

A provisioner (for example, OpenTofu) can make credentials with no step in the
pod. It makes each token itself, gives the token to the host (for example, in
a Secret for a runner), and gives the server an accounts file with the sha256
of each secret:

- Token: `hsp_<id>_<secret>`. The id is 12 characters from `a`-`z` and
  `2`-`7`. The secret is at least 40 characters from `A`-`Z`, `a`-`z`,
  `0`-`9`, `-` and `_`; use at least 256 random bits.
- Accounts file: the format in `lib/accounts.py`, with `secret_sha256` = the
  hex sha256 of the secret (the part after the id).

```toml
[[accounts.default.credentials]]
id = "abcdefghijkl"
secret_sha256 = "<hex sha256 of the secret>"
host = "agent-1"
scopes = ["append", "read", "grant"]
read = "granted"
```

Put the file in a Secret, under a key that ends in `.toml`, and name the
Secret in the chart:

```yaml
accountsSecrets:
  - hyperspace-runner-accounts
```

Use the account id of your other credentials, so that sessions can teleport
between the hosts. To revoke a credential, remove it at the provisioner. See
"Accounts files" in the spec for how the server merges the files.

### Several accounts

An account is the security boundary. A credential sees only the sessions,
hosts and wakes of its account. A credential of account A gets the same answer
for an id of account B as for an id that does not exist, and B's launchers
never act on A's sessions, also when the two accounts use the same host names
and the same session ids.

The hosts of one account trust each other: a token can take the lease of any
session that it can read in its account, with `--steal` also one that another
host holds. Thus a role that must stay apart from your own sessions, for
example a reviewer agent, needs its own account, not only its own host. To run
several accounts:

- Give each runner pod one credential, of one account.
- Put the credentials of each account in their own file in `accounts.d` (the
  chart's `accountsSecrets`), so that a provisioner can add and remove an
  account with one Secret.
- Give subspace a separate `wake` credential for each account. A `wake`
  credential wakes only the sessions of its account.

## 3. Set up a workstation

Install the client:

```sh
uv tool install 'hyperspace-client @ git+https://github.com/wlritchi/hyperspace@client-vX.Y.Z#subdirectory=client'
```

For the OpenAI Codex CLI, install the client with the extra `codex`. It
installs the Codex harness plugin of the same release. Then install the
Hyperspace plugin into Codex:

```sh
uv tool install 'hyperspace-client[codex] @ git+https://github.com/wlritchi/hyperspace@client-vX.Y.Z#subdirectory=client'
hyperspace harness install codex
```

Write the client configuration, then store the token in the system keyring.
`hyperspace login` checks the token with the server first.

```sh
install -d -m 700 ~/.config/hyperspace
cat > ~/.config/hyperspace/config.toml <<'EOF'
url = "https://hyperspace.example.com"
# host = "laptop"           # default: the system hostname
# exclude_cwd = ["/tmp/**"] # workspaces never to upload
# brief = false             # no session brief for the agent
EOF
hyperspace login
hyperspace whoami
```

The client uses your default `keyring` backend. If your `keyringrc.cfg` names
a backend from another package, install that package with the client:
`uv tool install --force --with <package> ...`, where `<package>` is the
package name or a local path. On Linux, the client also keeps the token in a
cache in kernel memory, so that hooks do not read the keyring during a turn.
If the keyring asks for a passphrase, it asks when a session starts or
resumes, at most once for many sessions (see "Credentials" in the spec).

A token file also works, with no keyring:
`token_file = "~/.config/hyperspace/token"` (mode 0600).

Install the plugin, so that the hooks back up sessions as they run. This
repository is its marketplace:

```sh
claude plugin marketplace add wlritchi/hyperspace
claude plugin install hyperspace@hyperspace
```

The plugin only forwards each hook to `hyperspace hook`, so it needs the
client on PATH (or `HYPERSPACE_CLI` set to a command line that runs it).
Without the client, the hooks do nothing. Upgrade the client with
`uv tool upgrade hyperspace-client`; the plugin does not change with it.

At each session start, the plugin also gives the agent a short brief: the list
of open sessions is a backlog of tasks, follow-up work starts as a new
session, and a session marks itself `done` when its work is complete. The
brief names the plugin skills that give the details. To turn it off, set
`brief = false`. A session in a workspace that `exclude_cwd` excludes gets no
brief.

No file in the repository has a plugin version: Claude Code uses the commit,
so each new commit on the branch that the marketplace follows is an update. To
stay on a release, add the marketplace at its tag
(`claude plugin marketplace add wlritchi/hyperspace#X.Y.Z`).

Then back up the sessions that are already on the workstation. The first run
uploads everything (about 20 minutes for 2,000 sessions); later runs take
seconds. The plugin also runs this sweep at most once an hour.

```sh
hyperspace sync --all
```

### The launcher

`hyperspace launcher` sends the host's heartbeat each minute, so that
`hyperspace ls` shows which sessions run. It also closes the background jobs
of `done` sessions: after the job's process stops, it backs up the session and
runs `claude rm <job>`, which removes the job from `claude agents` and deletes
the job's worktree. If `claude rm` refuses, for example because the worktree
has commits that are not pushed, the job stays, and `hyperspace ls` shows
`done, not closed: <reason>`. The launcher never forces the removal. A job
whose session the launcher cannot find from the job's state also stays, with a
reason that ends in `close it yourself`. Close such a job with
`claude rm <short>`.

The launcher also stops the process of an idle background job, so that a
backlog of open sessions does not keep a Claude Code process for each session.
The job stays in `claude agents` and in `hyperspace ls`, and
`hyperspace attach` starts it again with nothing lost. The idle time starts
when the turn of the job ends:

- A `done` session stops after 2 minutes.
- A `ready` session stops after `idle_stop_minutes` (default 65, more than the
  one hour of the Claude Code prompt cache).
- A session that waits for a message (`waiting`, wake `message`) stops after
  `idle_stop_minutes`, but only if the launcher has `--stay`, so that a
  launcher is there to act on the wake that starts it again.
- A session that is `working`, or that waits for an event in its own process
  (wake `local`), never stops.

The launcher does not stop a foreground session, a job while a background task
or a Monitor runs in it, a job with a `claude attach` client (also from
`hyperspace attach`), or a session with a cron (CronCreate) or a scheduled
wakeup (ScheduleWakeup). The launcher cannot see an attach from the list of
`claude agents`. If it stops such a job, the attached view goes back to the
list. Set `idle_stop_minutes = 0` in `config.toml` to turn off the stops of
`ready` and `waiting` sessions. The idle stop works only on Linux, because the
client reads the process table to find the end of a turn and an attached
client.

The SessionStart hook starts the launcher if it does not run. It stops after
10 minutes with no live session. To run it all the time instead, use a service
manager with `--stay`. If the hook started a launcher and the service then
starts, the first launcher stops at its next tick. The service's launcher then
runs, and the sessions continue. Under systemd:

```ini
# ~/.config/systemd/user/hyperspace-launcher.service
[Unit]
Description=Hyperspace launcher

[Service]
ExecStart=%h/.local/bin/hyperspace --quiet launcher --stay
# With no token in the cache yet, the launcher fails; try again later.
Restart=always
RestartSec=60

[Install]
WantedBy=default.target
```

The launcher does not read the keyring, so that it never asks for a
passphrase. It gets the token from the token cache, which any `hyperspace`
command fills. While the cache is empty, the launcher fails with `no token`,
and `journalctl --user -u hyperspace-launcher` shows the error. On a host
where nobody logs in to unlock the keyring, for example a host that you use
only over SSH, set `token_file` (mode 0600) instead.

```sh
systemctl --user enable --now hyperspace-launcher.service
```

Under launchd, on macOS:

```xml
<!-- ~/Library/LaunchAgents/hyperspace-launcher.plist -->
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>hyperspace-launcher</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/you/.local/bin/hyperspace</string>
    <string>--quiet</string>
    <string>launcher</string>
    <string>--stay</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
</dict>
</plist>
```

```sh
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/hyperspace-launcher.plist
```

Each launcher acts on wakes while it runs: when a message arrives for a
stopped session that this host holds, it resumes the session as a background
job (see the [wake spec](specs/2026-10-28-wake.md)). The hook's launcher runs
only while sessions run, and 10 minutes after; with `--stay`, a launcher is
always there to act on a wake. The resumed session gets its messages only if
the channel that relays subspace messages loads, so put the Claude Code
options for a resume in `config.toml`:

```toml
launcher_claude_args = [
  "--dangerously-load-development-channels", "plugin:subspace@subspace",
]
```

Do not put `--model` in this list: the resume takes the model from the
session's transcript, and `--model` replaces it.

If the relay needs values, for example its server URL and its token, put them
in the configuration of the relay plugin.

A launcher with `--stay` also runs Antigravity CLI (`agy`) sessions, if `agy`
and `tmux` are on the `PATH` (see the
[agy sessions spec](specs/2026-12-11-agy-sessions.md)). It backs up each agy
conversation, resumes an agy session for a wake, and starts the launches of
`hyperspace launch --harness agy`. Each agy process runs as a TUI in the tmux
server `tmux -L hyperspace`, which never reads `~/.tmux.conf`. Its
configuration is `$XDG_CONFIG_HOME/hyperspace/tmux.conf` if that file exists,
else a file with Ctrl+Z bound to detach. `hyperspace attach` connects to these
sessions. The agy options for each start go in `launcher_agy_args` (or
`HYPERSPACE_LAUNCHER_AGY_ARGS`, a JSON list):

```toml
launcher_agy_args = ["--model", "gemini-4-neon-high"]
```

A launch or a resume for a wake starts agy only in a directory that agy trusts
(its `trustedWorkspaces`): with a first prompt, agy runs the turn before the
user answers its trust prompt. Run `hyperspace trust <directory>` to trust it
(see "Workspace trust"). The model provider login of agy is host
configuration, as the Claude Code login is. To keep the launcher away from
agy, set `harnesses = ["claude-code"]` in `config.toml`;
`hyperspace launcher --harness <name>` limits one launcher. The launcher that
the SessionStart hook starts runs only Claude Code sessions.

agy's terminal sandbox hides `~/.config/hyperspace` and
`~/.local/state/hyperspace` and blocks network access, so agy agents run
`hyperspace` commands with `BypassSandbox: true`. To avoid repeated approval
prompts, add `command(hyperspace)` (or subcommand rules such as
`command(hyperspace status)`, `command(hyperspace done)`,
`command(hyperspace ls)`, `command(hyperspace show)`,
`command(hyperspace tail)`, and `command(hyperspace launch)`) to
`permissions.allow` in `~/.gemini/antigravity-cli/settings.json` (on business
and enterprise accounts, use `unsandboxed(...)` rules instead).

The backup of an agy session also holds its conversation database, as a log of
its rows (`db.jsonl`, kept in the client state directory), and its side files.
Thus `hyperspace restore <sid>` restores an agy session on a different host or
in a different workspace, with its subagents' conversations, and prints the
`agy --conversation <sid>` command that resumes it (see the
[agy restore spec](specs/2026-12-11-agy-restore.md)). An agy session that a
client older than this backed up has no database in its backup, and its
restore stops until a newer client on its host syncs it.

If `config.toml` has `host_kind`, delete it: the client has no host kind (see
the [launcher options spec](specs/2026-12-02-launcher-options.md)), and the
launcher logs a warning at its start. If `config.toml` has `launcher_env` or
`launcher_secret_env` (settings of clients before 0.11.0), delete them. The
launcher ignores their values and logs a warning at its start (see "The
environment of a resume" in the [spec](specs/2026-10-12-hyperspace.md)). A
value that an older client stored with `hyperspace secret set` stays in the
system keyring, with the service `hyperspace` and the user name `env:<NAME>`.
To remove it, use one of these commands:

```sh
secret-tool clear service hyperspace username env:RELAY_TOKEN  # Secret Service
uvx keyring del hyperspace env:RELAY_TOKEN
```

The launcher does not resume while `launcher_max_sessions` (default 10) Claude
Code processes run on the host, and your own sessions count. Set a higher
value if you often run more sessions than that. A local `hyperspace launch`
uses the limit of the launcher that runs on the host. So a limit in the
environment of the service also applies to a local launch.

The launcher refuses some options in this list, and the last option must not
take a list of values; see "At boot: the launcher" in
[runners.md](runners.md). If no launcher runs when a wake comes, the wake
request stays pending until you resume the session, or until a launcher
starts, for example at the next session start on the host.

After an upgrade of the client, or a change of its environment (for example a
harness plugin that you install with the same client version), a launcher that
runs replaces its process with the new installation within two heartbeat
intervals. You do not have to restart the service. The restart does not stop
sessions, and it does not lose launches or wakes.

Only one launcher runs for each host and harness config directory, so a
launcher from a hook and one from a service manager do not conflict.
`HYPERSPACE_LAUNCHER=off` turns off the launcher and the heartbeats; set it
for tests on a real `~/.claude`. The settings `heartbeat_interval` (default
60), `launcher_idle_exit` (default 600), `idle_stop_minutes` (default 65), and
`claude_bin` (or `HYPERSPACE_CLAUDE`, default `claude`) go in `config.toml`.
The client works on Linux and macOS.

### Upgrade order

Upgrade the server before the client. The new server accepts old clients while
advertising `workspace-utf8` and `restore-precondition` capabilities. The new
client requires restore preconditions before it changes local files or takes a
lease. Unicode workspace uploads require encoded-header support. A subsequent
release will remove the legacy request forms.

### Rollback

The server's index migrations keep every table and column that an older server
uses, and an older server ignores the migrations that it does not know. Thus a
rollback to an older server image works with the same data directory. An older
server does not update the copies of the latest status and metadata in the
session rows, which the session list uses. When the newer server starts again,
it finds the events that the older server wrote, fills the copies of these
sessions again, and logs `new copies for N sessions`. No admin step is
necessary.

One exception: from the version that keys teleports by session, two sessions
can have the same teleport id. An older server looks a teleport id up in the
whole index, so after a rollback it can refuse a retry of a teleport whose id
another session also has. A normal client never does that: it makes its
teleport ids at random.

## 4. Teleport a session

On the host that has the session (the lease holder), stop the session, then:

```sh
hyperspace teleport <session id> --to agent-1
```

On the target host, in the directory where the session must continue:

```sh
hyperspace restore <session id> --resume
```

The resumed session starts with a notice that says where it was before. Use
`hyperspace ls` and `hyperspace show <session id>` to see sessions, their
leases, and their branches. `hyperspace ls --open` lists the sessions that are
not done, with their status, and `hyperspace done <session id>` marks a
session done. If a host is gone and cannot surrender its lease,
`hyperspace restore --steal` takes it.

`hyperspace attach` shows the open sessions in a list: those of this host
first, then those that you can bring here, then those of other hosts. Select a
session with the arrow keys and press Enter. The command connects the terminal
to the session with `claude attach`, and resumes or restores the session first
if necessary. In Claude Code, Ctrl+Z (or ← and then Esc) goes back to the
list, and the session continues in the background.
`hyperspace attach <session id>` does the same for one session with no list.
Below the open sessions, the list shows the 10 most recent `done` sessions,
for example to read a last message again. Set `recent_done` in `[attach]` to
change this number, or to 0 to show none. `hyperspace attach <session id>`
with the full id also attaches to an older `done` session. An attach does not
reopen a `done` session: only a new prompt in it does.

For a session of another host, the command connects to that host with `ssh` or
`kubectl exec` and runs `hyperspace attach` there. Each host tells the server
how to reach it when it registers. With no configuration, a host in a
Kubernetes pod offers `kubectl exec` into its pod, and any other host offers
`ssh` to its system hostname. The first remote attach to a host shows the full
command and asks you to confirm it. The client asks again only if the host
sends a different way. A way from `[attach.hosts]` needs no confirmation. `T`
shows the teleport command to run there, or lets you steal the lease if that
host is gone. `v` selects a different way to reach the host.

To change what a host offers, set `reach` in its `config.toml`:

```toml
[[reach]]
via = "ssh"
dest = "laptop.example.ts.net"  # or "user@name"; `port` is optional

# reach = []                    # offer no remote attach
```

To change how this client connects, use `[attach]`. The settings of
`[attach.hosts.<host>]` replace what that host sends:

```toml
[attach]
via = ["ssh", "kubectl"]  # the kinds to use, in this sequence
kube_context = "home"     # default: the current context of kubectl
ssh = "ssh"               # the program that runs ssh, or a list: program, arguments
recent_done = 10          # the done sessions below the open sessions; 0: none

[attach.hosts.laptop]
ssh = ["/usr/local/bin/ssh-wrap", "--agents"]  # for this host only

[attach.hosts.agent-1]
reach = [{ via = "kubectl", namespace = "agents", pod = "deploy/agent-1" }]
client = "/usr/local/bin/hyperspace"
```

Use `ssh` for an SSH wrapper, for example one that forwards your agents to the
remote host. The client runs
`<ssh> -t -o ConnectTimeout=10 [-p PORT] -- <dest> '<remote command>'`, so the
wrapper must accept these options of `ssh` and keep the exit status of `ssh`.
If the program is not on the `PATH` of each process that runs
`hyperspace attach`, give an absolute path.

The remote host needs a client with remote attach, and your own SSH keys or
Kubernetes access (`pods/exec`) give the access. See the
[remote attach spec](specs/2026-12-01-remote-attach.md).

### Start a session

Press `n` in the list or run `hyperspace attach --new`. Both open a blank
editor. Type the first message immediately. The heading shows where it will
run. By default the session starts on this host in the current directory, with
the last harness you selected if available. In the project tree, the selected
session is the default project. You can set the initial values with `--host`,
`--workspace`, `--harness` and `--project`.

Type `@` at the start of a word to see choices. Use ↑ and ↓, then Tab or
Enter. Space accepts a unique exact name. The selected value moves to the
heading and the word leaves the message. Esc closes the menu and keeps the
text. For example, type `@astra @~/work Review the tests` to send
`Review the tests` to Codex in `~/work` with model `gpt-6.3-astra`.

- Select a harness such as `@codex` to use its default model. The installed
  plugins supply harness aliases and model names.
- Use `@agy`, `@gemini` or `@antigravity` for Antigravity CLI. To select a
  model at the same time, use `@neon`, `@helium` or `@hydrogen` for High, or
  `@carbon` for Medium. Add `-low`, `-medium`, `-high` or `-xhigh` to choose a
  setting, for example `@neon-xhigh`. Carbon has no XHigh setting. The
  orchestrators are `@orchestrator-neon` and `@orchestrator-carbon`.
- Select a host such as `@laptop` before its workspace. A change of host
  clears the old path. Use `@work` for a known workspace called `work` or a
  local directory `~/work`. Use `@~/work` or `@/srv/work` for an explicit
  path. A remote `~` needs the home directory from that host. Type
  `@/srv/my\ repo` for a path with a space.
- Select a project by title or short id, or use `@root`.

Use the arrow keys, Home, End, Ctrl+A, Ctrl+E and Ctrl+W to edit. For a new
line, use Shift+Enter if your terminal sends it separately, Ctrl+J, or a
backslash then Enter. Enter sends the message once and attaches to the
session. With an empty editor and no model selection, Enter opens the harness
to let you write the first message there.

The most recent draft sits just above the editor. From an empty prompt, press
↑ once to preview the newest draft, twice for the second newest, and so on.
From anywhere in the editor, Ctrl+R saves the current text and opens the list
at **New prompt** at the bottom. Use ↑ and ↓ to preview a draft, then Enter to
resume it. Press Enter on **New prompt** to start another.

Esc saves a nonempty draft and leaves the editor. Ctrl+C cancels unsaved
edits. Press Ctrl+D twice to delete a draft. The client stores drafts as plain
text in its local state database, scoped to the server and credential. It
removes a draft when the session starts. If a remote start loses its
connection before confirmation, check the list before you send the draft
again.

A start with a message uses the checks of a direct launch on the selected
host. The harness must trust the workspace. For a remote message, both hosts
need a client with the [prompt editor](specs/2026-12-24-attach-prompt.md).

### Backfill the status

Sessions from before the session status have no status. To ask each one to set
its own status, run the backfill on each host that has the sessions:

```sh
hyperspace backfill-status --since 30d --dry-run   # list the sessions
hyperspace backfill-status --since 30d --rate 30   # message them
```

The backfill resumes each session for one headless turn, so each session costs
a full context load. It records each session that it messaged, and a second
run skips them unless you give `--retry`.

## 5. Admin work

Admin scripts run inside the pod, on the data directory, and are safe while
the server runs:

```sh
kubectl -n hyperspace exec deploy/hyperspace -- python /app/hyperspace/scripts/stats.py
kubectl -n hyperspace exec deploy/hyperspace -- python /app/hyperspace/scripts/purge.py \
  --reason "token in a transcript" session claude-code <session id>
```

`purge.py` shows what it would remove, and removes it only with `--yes`. A
host that still has the session uploads it again at its next sync, so remove
the local copies too.

## Launch requests

Launchers with `--stay` (on runners, `--stay --resume-held`) act on launch
requests by default. The launcher that the SessionStart hook starts does not.
The `launch` scope lets a caller start sessions with the host's credentials,
so choose `launches` in `config.toml` for each host:

- `launches = true` (the default): the host starts launches from all hosts of
  its account.
- `launches = "own"`: the host starts only its own launches, for example
  `hyperspace launch` without `--host`. The launcher fails the launches of
  other hosts. For example, use this on a workstation where agents on other
  hosts of the account must not start sessions.
- `launches = false`: the host starts no launches, also not its own.

A launcher with `"own"` or `false` does not advertise launch support in its
heartbeat.

Use `hyperspace launch --host runner-1 --wait "Review the changes"` to start a
session. To read the prompt from a local UTF-8 file, use
`hyperspace launch --host runner-1 --wait --brief-file brief.md`. The client
sends the text to the destination. Only the caller needs the file. You can
also pass `--stdin` to read the prompt from stdin, for example with a quoted
heredoc. Give the prompt in only one of these ways.

Use `--workspace` for an absolute directory on the destination, and `--model`,
`--effort`, or `--name` to set the job options. `--json` gives the launch
record. `hyperspace launch --show l_ID` prints a launch: its state, host,
caller, and session or reason. `hyperspace launch --cancel l_ID` cancels a
pending request. The caller of a launch can read the session that it starts,
also with `read: granted`. Without `--host`, the command uses this host. If
the request is queued here, the command runs one launcher pass for only that
request, unless launches are off. Host `launcher_claude_args` can set model
and effort defaults. A launch request that sets either option replaces that
default.

## Workspace trust

Claude Code, agy and Codex start a session only in a directory that the user
trusts, because a trusted repository can direct the agent with its own hooks,
MCP servers, settings and guidance. A launch on this host checks the trust of
the workspace first. If the harness does not trust it, the launch starts
nothing, and the message tells the caller what to check.

`hyperspace trust [<directory>]` trusts a directory in each installed harness,
with no interactive session. `--check` only reports, and `--harness <name>`
selects one harness. `hyperspace launch --trust` trusts the workspace, then
starts the session. Thus a session that cloned a new repository can check it
and start a follow-up there. The user decided that this check is the work of
the calling agent, not an approval of the user. A linked git worktree is
trusted when its main checkout is trusted. The trust is a setting of the host:
`--trust` needs a launch on this host, and a launcher fails a launch from a
different host into a directory that it does not trust.

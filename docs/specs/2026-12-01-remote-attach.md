# Hyperspace: attach to a session on a different host

Status: accepted. Date: 2026-12-01. This spec uses the terms of the
[main spec](2026-10-12-hyperspace.md) and the
[attach spec](2026-11-29-attach.md). It changes the attach spec.

## Problem

`hyperspace attach` connects the terminal only to sessions of this host. For a
session whose lease a different host holds, it shows a teleport command and a
steal. A teleport moves the session, but often the user only wants to look at
the session, or to give it a message, where it runs.

The user can reach most hosts already: workstations with SSH (for example on a
private network), and container runners with `kubectl exec`. Hyperspace does
not know how to reach a host, so the user must find the host and the job by
hand.

## Facts

Measured with Claude Code 2.1.301 on 2026-11-30:

- **R-1.** `claude attach` connects only to the daemon of its own config
  directory, through a Unix socket under `/tmp/cc-daemon-<uid>/`. It has no
  option for a host, a socket or a URL.
- **R-2.** After the handshake, `claude attach` copies raw terminal bytes in
  both directions. The job draws the screen. `claude attach` reads the detach
  keys (attach spec, A-2) from the raw input itself.
- **R-3.** Thus `claude attach` in the terminal of `ssh -t` or
  `kubectl exec -it` works as it does locally, and the detach keys go through.

## Goals

- Enter on a session of a different host connects the terminal to the session
  on that host, with no configuration in most cases.
- The session stays where it runs. Remote attach does not move the lease.
- When the user leaves Claude Code, the list shows again, as for a session of
  this host.
- Hyperspace adds no trust path of its own. SSH and Kubernetes give the
  access, with the user's own keys and permissions.

## Non-goals

- A connection that the Hyperspace server relays. The server never carries
  terminal data.
- Transports other than SSH and `kubectl`. The list of ways (see "Reach") can
  get more kinds later.
- Remote attach with no `hyperspace` client on the remote host.

## How it works

The local client runs the same command on the remote host, in a terminal:

```
<ssh> -t -o ConnectTimeout=10 [-p <port>] -- <dest> 'exec "${SHELL:-/bin/sh}" -l -c "<client> attach --no-remote <sid>"'
kubectl [--context <ctx>] -n <namespace> exec -it <pod> [-c <container>] -- <client> attach --no-remote <sid>
```

`<ssh>` is `ssh`, or the program and arguments of the `ssh` setting (see
"Configuration on the client that attaches").

The command of an SSH session with no terminal login gets a short `PATH`
(measured on 2026-12-02: `/usr/local/sbin:/usr/local/bin:/usr/bin`, with no
`claude` and no `hyperspace`). Thus the command runs in a login shell of the
user on the remote host. `kubectl exec` gets the environment of the container.

`<sid>` is the full session id. `<client>` is the path of the `hyperspace`
executable on the remote host (see "Reach"). To start a new session there, the
remote command is `<client> attach --no-remote --new --workspace=<W>` (see the
[attach new session spec](2026-12-03-attach-new-session.md)).

On the remote host, `hyperspace attach --no-remote <sid>` does the action of
the session (attach spec, "Actions"), with the credential of that host. It
attaches to a job that runs, wakes a stopped job, or resumes the session and
then attaches. When the user leaves Claude Code, `claude attach` ends, then
the remote `hyperspace attach`, then `ssh` or `kubectl`. The local list then
shows again. `--no-remote` stops a second hop: if a different host holds the
lease when the command runs, the remote command shows the teleport steps and
does not connect to a third host.

## Reach

Each host tells the server how other hosts can reach it. This is an
advertisement only. It does not permit or prevent a connection; SSH and
Kubernetes do that. `hyperspace attach` uses it to select what to try.

### What a host sends

`PUT /hosts/self` gets two optional fields:

```json
{
  "client": "/home/user/.local/bin/hyperspace",
  "reach": [
    { "via": "ssh", "dest": "laptop.example.ts.net" },
    {
      "via": "kubectl",
      "namespace": "agents",
      "pod": "agent-1-7c9f8",
      "container": "agent"
    }
  ]
}
```

- `client`: the absolute path of the `hyperspace` executable on this host. A
  command that SSH runs often does not have the user's full `PATH`.
- `reach`: the ways to reach this host, in the sequence of preference. An
  empty list tells other hosts not to offer remote attach to this host. If the
  field is absent, the host did not say.
- `harnesses`: the harnesses that `attach --new` can start on this host (see
  the [attach new harness spec](2026-12-11-attach-new-harness.md)).

The entries:

| `via`     | Fields                                          | Meaning                                     |
| --------- | ----------------------------------------------- | ------------------------------------------- |
| `ssh`     | `dest` (required), `port`                       | `ssh` to `dest`. `dest` can be `user@name`. |
| `kubectl` | `namespace`, `pod` (both required), `container` | `kubectl exec` into the pod.                |

The client registers again when the value changes. A pod gets a new name at
each restart, so the runner registers its new name at boot.

### Configuration on the host

```toml
# config.toml of the host
[[reach]]
via = "ssh"
dest = "laptop.example.ts.net"

# or: reach = []   (offer no remote attach)
```

If `config.toml` has no `reach`, the client finds the value:

- In a Kubernetes pod (`KUBERNETES_SERVICE_HOST` is set): one `kubectl` entry.
  The namespace comes from `POD_NAMESPACE`, else from the service account file
  `/var/run/secrets/kubernetes.io/serviceaccount/namespace`. The pod comes
  from `POD_NAME`, else from the system hostname. The container comes from
  `HYPERSPACE_K8S_CONTAINER`, if it is set. If the client cannot find the
  namespace, it sends no entry.
- Else: one `ssh` entry, with the system hostname as `dest`. On a network with
  names for each machine (for example Tailscale with MagicDNS), this name
  usually works.

### Configuration on the client that attaches

```toml
[attach]
via = ["ssh", "kubectl"]  # the kinds that this client uses, in this sequence
kube_context = "home"     # default: the current context of kubectl
ssh = "ssh"               # the program that runs ssh, or a list: program, arguments

[attach.hosts.laptop]
reach = [{ via = "ssh", dest = "luc@laptop.example.ts.net" }]
ssh = ["/usr/local/bin/ssh-wrap", "--agents"]

[attach.hosts.agent-1]
reach = [{ via = "kubectl", namespace = "agents", pod = "deploy/agent-1" }]
client = "/usr/local/bin/hyperspace"
```

- `[attach.hosts.<host>]` replaces what the host sends, field by field. With a
  local `reach`, the client path also comes only from the local configuration
  (or is `hyperspace`), because a local way gets no confirmation. In a
  `kubectl` entry here, `pod` can name a workload (`deploy/<name>`), so that
  the name does not change when the pod restarts, and the entry can have
  `context`. The client trusts these values, because the user wrote them.
- `via` removes the kinds that are not in it, and sorts the remaining entries
  by kind in the sequence of `via`. Entries of the same kind keep the sequence
  of the host. The default is `["ssh", "kubectl"]`.
- If `client` is absent everywhere, the command uses `hyperspace` and the
  `PATH` of the remote host.
- `ssh` is the program that an `ssh` entry runs, in place of `ssh`: a name on
  the `PATH` or an absolute path. A list gives the program and its first
  arguments. The command adds the arguments of "How it works" after them. The
  default is `"ssh"`. `ssh` of `[attach.hosts.<host>]` replaces `ssh` of
  `[attach]` for that host. This includes the entries that the host sends.
  With this setting, the user can use an SSH wrapper, for example one that
  forwards agents to the remote host. The wrapper must accept the options of
  `ssh` in the command. It must give the remote command to the remote host as
  `ssh` does. It must keep the exit status of `ssh` (255 for a failed
  connection).

### Selection

The command uses the first entry that it can use: its kind is in `via`, and
its program (the program of `ssh`, or `kubectl`) is on the `PATH`. The command
does not try a different entry after the program starts, because a failure of
the program and a failure of the remote command can have the same exit status.
The row then shows the error, and a key lets the user select a different entry
(see "The list").

If no entry is usable, the row shows the teleport steps, as the attach spec
does now.

## The list

The changes to the list of the attach spec:

- A row of the group "Other hosts" shows its host as a tag. The tag is grey if
  the client has no way to reach the host; Enter then shows the teleport
  steps.
- Enter on that row attaches remotely, after the confirmation (see
  "Confirmation").
- `T` on the row shows the teleport steps and the steal (attach spec,
  "Sessions of other hosts").
- `v` on the row shows the usable entries, and the user selects one for this
  run of the command.
- A session whose host is not `live` and has an expired heartbeat stays in the
  group, with its liveness. Enter tries the connection; the program gives the
  error.

With a session id as the argument, `hyperspace attach <sid>` on a session of a
different host attaches remotely, after the same confirmation. `--no-remote`
shows the teleport steps in place of the attach.

## Confirmation

Before a remote attach with a way that the host sent, the command shows the
full command, and the user confirms it. The client keeps the confirmed value
for each host in its local state: the way without the pod name (a pod gets a
new name at each restart), and the client path. The next attach to that host
with the same value needs no confirmation, also in a later run of the command.
When the value changes, the user confirms again, and the command tells the
user that the host sent a different value before.

A way from `[attach.hosts.<host>]` needs no confirmation, because the user
wrote it.

## Security

The `reach` and `client` values come from a credential of the other host. A
prompt-injected agent on that host can change them (main spec, "Threats", item
3). Thus the client treats them as untrusted:

- It checks each value before it uses it, and ignores an entry with a bad
  value:
  - `dest`: an optional user name (`[a-z_][a-z0-9_.-]{0,31}@`), then a host
    name (letters, digits, `-` and `.`, at most 253 characters, not starting
    with `-` or `.`).
  - `port`: an integer from 1 to 65535.
  - `namespace`, `container`: DNS labels. `pod`: a DNS subdomain.
  - `client`: an absolute path of letters, digits and `._+-/`, at most 4096
    characters, of a file with the name `hyperspace`. Thus the host cannot
    make the client run a different program. A path in `[attach.hosts]` can
    have a different name.
  - `via`: a kind that the client knows. The client never runs a program that
    the value names.
- It gives no option to `ssh` or `kubectl` from the values. Only the fields
  above go into the command, and `--` comes before the remote command and the
  SSH destination.
- The user confirms each new or changed way of a host (see "Confirmation"), so
  that the user sees a changed destination. A host can change only the pod
  name in its namespace with no new confirmation.
- The local configuration has priority over the values of the host.
- The program that runs ssh (`ssh` of `[attach]` and `[attach.hosts.<host>]`)
  comes only from the local configuration. A host cannot send it. The
  confirmation shows the full command with this program and its arguments. The
  pin of a host does not contain the program, because only the user sets it.

An attacker who changes `dest` can send the user to a different machine. SSH
host key checks protect a host that the user connected to before. A host that
is not in `known_hosts` gets the normal SSH prompt.

The server stores the fields with limits: at most 8 entries, only string and
integer values, each string at most 4096 characters. It does not check the
syntax; the client does.

## Compatibility

- An old server drops the new fields of `PUT /hosts/self`. `GET /hosts` then
  has no `reach`, and remote attach uses only the local configuration.
- An old client sends no `reach`. Other hosts then use their local
  configuration for that host, or show the teleport steps.
- No new capability is necessary: an absent field means "not said".

## Changes to other documents

- Attach spec: remove the non-goal "A connection to a process on a different
  host"; refer to this spec in "Sessions of other hosts".
- Main spec: `client` and `reach` in `PUT /hosts/self` and `GET /hosts`; the
  `reach` and `[attach]` keys in "Configuration".
- `docs/deploy.md` and `docs/runners.md`: the `reach` setting, the environment
  for runners (`POD_NAME`, `POD_NAMESPACE`, and the container), and the RBAC
  that `kubectl exec` needs.

## Decisions

Recorded on 2026-12-01:

- Remote attach runs `hyperspace attach <sid>` on the other host through SSH
  or `kubectl exec`. It does not relay through the server, and it does not
  forward the socket of the Claude Code daemon.
- Each host advertises a list of ways to reach it (`reach`). The list does not
  depend on a host kind.
- The client checks every value of the list, and the local configuration has
  priority.
- Over SSH, a workstation can have a cold token cache. The remote
  `hyperspace attach` then reads the keyring as any command that the user runs
  does (main spec, "Credentials"), and the keyring can ask for its passphrase
  in the SSH terminal.

Recorded on 2026-12-03:

- The user can set the program that runs ssh, for all hosts and for each host,
  so that remote attach can use an SSH wrapper. A string is the program, and a
  list is the program and its first arguments. The value replaces only `ssh`
  in the command. The command adds its own arguments after it. `port` stays a
  field of a `reach` entry, because it belongs to the destination.

## Open questions

- Do runners always have a service account file? If not, the runner image must
  set `POD_NAMESPACE` with the downward API.

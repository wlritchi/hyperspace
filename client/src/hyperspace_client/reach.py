"""The ways to reach a host for a remote attach (see the remote attach spec).

A host sends its ways to the server when it registers. The client that
attaches does not trust these values: it checks each value before it puts the
value into a command."""

from __future__ import annotations

import json
import os
import re
import shlex
import socket
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from hyperspace_protocol import MAX_REACH_ENTRIES, validate_project_target

SSH = "ssh"
KUBECTL = "kubectl"
VIAS = (SSH, KUBECTL)
DEFAULT_VIA = [SSH, KUBECTL]
# The command that runs ssh when the local configuration has no `ssh`.
DEFAULT_SSH = (SSH,)
# The client on the remote host when no value names its path.
DEFAULT_CLIENT = "hyperspace"
SERVICE_ACCOUNT_NAMESPACE = Path(
    "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
)

_HOST = r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?"
_DEST = re.compile(rf"(?:[a-z_][a-z0-9_.-]{{0,31}}@)?{_HOST}")
_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_SUBDOMAIN = re.compile(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?")
# A workload in the local configuration, for example `deploy/agent-1`.
_WORKLOAD = re.compile(r"[a-z][a-z0-9.]{0,62}/[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?")
_CLIENT = re.compile(r"/[A-Za-z0-9._+/-]{0,4095}")
_SESSION = re.compile(r"[A-Za-z0-9-]{1,128}")
_HARNESS = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
# A workspace for `attach --new` on a different host: an absolute path with
# no control characters.
_WORKSPACE = re.compile(r"/[^\x00-\x1f\x7f-\x9f]{0,4095}")


def _label(value: object) -> str | None:
    if isinstance(value, str) and _LABEL.fullmatch(value):
        return value
    return None


@dataclass(frozen=True)
class Way:
    """One checked way to reach a host."""

    via: str
    dest: str = ""
    port: int | None = None
    namespace: str = ""
    pod: str = ""
    container: str | None = None
    # Only from the local configuration.
    context: str | None = None

    def label(self) -> str:
        if self.via == SSH:
            port = f" port {self.port}" if self.port is not None else ""
            return f"ssh {self.dest}{port}"
        return f"kubectl {self.namespace}/{self.pod}"

    def entry(self) -> dict[str, str | int]:
        """The entry that the host sends to the server."""
        out: dict[str, str | int] = {"via": self.via}
        if self.via == SSH:
            out["dest"] = self.dest
            if self.port is not None:
                out["port"] = self.port
        else:
            out["namespace"] = self.namespace
            out["pod"] = self.pod
            if self.container is not None:
                out["container"] = self.container
        return out


def parse(entry: object, trusted: bool) -> Way | None:
    """The way of one entry, or None if a value is bad. `trusted` is for the
    local configuration: there, `pod` can name a workload, and the entry can
    have `context`. Unknown keys are ignored, for later fields."""
    if not isinstance(entry, Mapping):
        return None
    e: Mapping[str, Any] = entry  # pyright: ignore[reportUnknownVariableType]
    via = e.get("via")
    context: str | None = None
    if trusted and "context" in e:
        context = e["context"]
        if not isinstance(context, str) or not context.isprintable() or not context:
            return None
    if via == SSH:
        dest = e.get("dest")
        if not isinstance(dest, str) or not _DEST.fullmatch(dest):
            return None
        port = e.get("port")
        if port is not None and (
            not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536
        ):
            return None
        return Way(SSH, dest=dest, port=port)
    if via == KUBECTL:
        namespace = _label(e.get("namespace"))
        pod = e.get("pod")
        container = e.get("container")
        if namespace is None or not isinstance(pod, str):
            return None
        if not _SUBDOMAIN.fullmatch(pod) and not (trusted and _WORKLOAD.fullmatch(pod)):
            return None
        if container is not None and _label(container) is None:
            return None
        return Way(
            KUBECTL, namespace=namespace, pod=pod, container=container, context=context
        )
    return None


def parse_client(value: object, trusted: bool = False) -> str | None:
    """The path of the remote client, or None if it is bad. A path that a host
    sends must name a file `hyperspace`, so that the host cannot make the
    client run a different program there."""
    if not isinstance(value, str) or not _CLIENT.fullmatch(value):
        return None
    if not trusted and Path(value).name != DEFAULT_CLIENT:
        return None
    return value


def detect(env: Mapping[str, str], hostname: str | None = None) -> list[Way]:
    """The ways to reach this host when `config.toml` has no `reach`."""
    if env.get("KUBERNETES_SERVICE_HOST"):
        namespace = env.get("POD_NAMESPACE")
        if not namespace:
            try:
                namespace = SERVICE_ACCOUNT_NAMESPACE.read_text().strip()
            except OSError:
                return []
        entry: dict[str, str] = {
            "via": KUBECTL,
            "namespace": namespace,
            "pod": env.get("POD_NAME") or hostname or socket.gethostname(),
        }
        if env.get("HYPERSPACE_K8S_CONTAINER"):
            entry["container"] = env["HYPERSPACE_K8S_CONTAINER"]
        way = parse(entry, trusted=False)
    else:
        way = parse({"via": SSH, "dest": hostname or socket.gethostname()}, False)
    return [way] if way is not None else []


def client_path(executable: str | None = None) -> str | None:
    """The path of the `hyperspace` executable of this client. The installer
    puts it next to the interpreter, so the path is the same for each process
    of the client, also for one that the hooks start with `python -m`."""
    path = Path(executable or sys.executable).parent / DEFAULT_CLIENT
    if not path.is_file() or not os.access(path, os.X_OK):
        return None
    return parse_client(str(path))


def advertised(
    configured: Sequence[Way] | None, env: Mapping[str, str] | None = None
) -> tuple[str | None, list[Way]]:
    """The path of the client and the ways to reach this host, for its
    registration. `configured` is `reach` of `config.toml`."""
    if configured is not None:
        ways = list(configured)
    else:
        ways = detect(os.environ if env is None else env)
    return client_path(), ways


@dataclass(frozen=True)
class HostOverride:
    """`[attach.hosts.<host>]`: replaces what the host sends, field by
    field."""

    reach: tuple[Way, ...] | None = None
    client: str | None = None
    ssh: tuple[str, ...] | None = None


def parse_ssh(value: object) -> tuple[str, ...] | None:
    """The command that runs ssh, from `ssh` of `[attach]` or
    `[attach.hosts.<host>]`, or None if it is not valid. A string is a
    program, and a list is a program and its first arguments. A program that
    starts with `-` is not valid. Only the local configuration sets it."""
    items: list[object] = [value] if isinstance(value, str) else []
    if isinstance(value, list):
        items = cast(list[object], value)
    if not items or not all(isinstance(i, str) and i and "\0" not in i for i in items):
        return None
    out = tuple(str(i) for i in items)
    return None if out[0].startswith("-") else out


@dataclass(frozen=True)
class Remote:
    """How to attach to the sessions of one host."""

    ways: tuple[Way, ...]
    client: str
    # True if the ways come from the local configuration. Ways that a host
    # sends need a confirmation (see `pin`).
    local: bool = False
    # The command that runs ssh, from the local configuration.
    ssh: tuple[str, ...] = DEFAULT_SSH
    # The harnesses that `attach --new` can start on the host, from its
    # record. None: the record has no value (an older client or server).
    harnesses: tuple[str, ...] | None = None
    home: str | None = None


def pin(way: Way, client: str) -> str:
    """The value that the user confirms for a host. A changed value needs a
    new confirmation. It has no pod name, because a pod gets a new name at
    each restart."""
    entry = way.entry()
    if way.via == KUBECTL:
        del entry["pod"]
    return json.dumps({"way": entry, "client": client}, sort_keys=True)


def remote(
    record: Mapping[str, Any] | None,
    override: HostOverride | None,
    via: Sequence[str],
    which: Callable[[str], str | None],
    ssh: tuple[str, ...] = DEFAULT_SSH,
) -> Remote | None:
    """The usable ways to reach a host, in the sequence of the spec, or None
    if there is no usable way. `record` is the host's entry of `GET /hosts`,
    and `ssh` is `ssh` of `[attach]`."""
    local = override is not None and override.reach is not None
    if override is not None and override.reach is not None:
        found = list(override.reach)
    else:
        sent = record.get("reach") if record is not None else None
        entries: list[object] = (
            sent[:MAX_REACH_ENTRIES] if isinstance(sent, list) else []
        )  # pyright: ignore[reportUnknownVariableType]
        found = [w for w in (parse(e, trusted=False) for e in entries) if w is not None]
    if override is not None and override.ssh is not None:
        ssh = override.ssh
    programs = {SSH: ssh[0], KUBECTL: KUBECTL}
    usable = [w for w in found if w.via in via and which(programs[w.via]) is not None]
    usable.sort(key=lambda w: list(via).index(w.via))
    if not usable:
        return None
    client = override.client if override is not None else None
    # A local way gets no confirmation, so the host must not choose its client.
    if client is None and record is not None and not local:
        client = parse_client(record.get("client"))
    harnesses = parse_harnesses(record.get("harnesses")) if record else None
    home = record.get("home") if record else None
    if not isinstance(home, str) or not workspace_ok(home):
        home = None
    return Remote(tuple(usable), client or DEFAULT_CLIENT, local, ssh, harnesses, home)


def parse_harnesses(value: object) -> tuple[str, ...] | None:
    """The harnesses of a host record, or None if the record has no valid
    value."""
    if not isinstance(value, list):
        return None
    names = cast(list[object], value)
    if not all(isinstance(n, str) and _HARNESS.fullmatch(n) for n in names):
        return None
    return tuple(cast(list[str], names))


def remotes(
    records: Sequence[Mapping[str, Any]],
    overrides: Mapping[str, HostOverride],
    via: Sequence[str],
    host: str,
    which: Callable[[str], str | None],
    ssh: tuple[str, ...] = DEFAULT_SSH,
) -> dict[str, Remote]:
    """The usable ways to reach each other host. `records` is `GET /hosts`,
    and `host` the name of this host."""
    by_name = {str(r.get("name")): r for r in records}
    out: dict[str, Remote] = {}
    for name in by_name.keys() | overrides.keys():
        if name == host:
            continue
        found = remote(by_name.get(name), overrides.get(name), via, which, ssh)
        if found is not None:
            out[name] = found
    return out


def argv(
    way: Way,
    client: str,
    session_id: str,
    kube_context: str | None,
    ssh: Sequence[str] = DEFAULT_SSH,
) -> list[str]:
    """The command that attaches to the session on the remote host. The
    values went through `parse`, so none of them can be an option."""
    if not _SESSION.fullmatch(session_id):
        raise ValueError(f"not a session id: {session_id!r}")
    command = [client, "attach", "--no-remote", session_id]
    return _remote(way, command, kube_context, ssh)


def workspace_ok(path: str) -> bool:
    return _WORKSPACE.fullmatch(path) is not None


def new_argv(
    way: Way,
    client: str,
    workspace: str,
    kube_context: str | None,
    ssh: Sequence[str] = DEFAULT_SSH,
    harness: str | None = None,
    project: str | None = None,
    model: str = "",
    prompted: bool = False,
) -> list[str]:
    """The command that starts a new session in `workspace` on the remote
    host, and attaches to it (see the attach new session spec). With no
    `harness`, the command has no `--harness`, for an older client. With no
    `project`, the command has no `--project`."""
    if not workspace_ok(workspace):
        raise ValueError(f"not an absolute path: {workspace!r}")
    command = [client, "attach", "--no-remote", "--new"]
    if prompted:
        command.append("--read-prompt")
        if model:
            command.append(f"--model={model}")
    if harness is not None:
        if not _HARNESS.fullmatch(harness):
            raise ValueError(f"not a harness: {harness!r}")
        command.append(f"--harness={harness}")
    command.append(f"--workspace={workspace}")
    if project is not None:
        command.append(f"--project={validate_project_target(project)}")
    return _remote(way, command, kube_context, ssh)


def _remote(
    way: Way, command: list[str], kube_context: str | None, ssh: Sequence[str]
) -> list[str]:
    """`command` must hold only checked values: `argv` and `new_argv`
    check them. `ssh` comes only from the local configuration."""
    if way.via == SSH:
        out = [*ssh, "-t", "-o", "ConnectTimeout=10"]
        if way.port is not None:
            out += ["-p", str(way.port)]
        # ssh gives the remote shell one line of text. The command of an ssh
        # session with no terminal login has a short PATH, often with no
        # harness program, so the command runs in a login shell of the user.
        remote = f'exec "${{SHELL:-/bin/sh}}" -l -c {shlex.quote(shlex.join(command))}'
        return [*out, "--", way.dest, remote]
    out = ["kubectl"]
    context = way.context or kube_context
    if context:
        out.append(f"--context={context}")
    out += [f"--namespace={way.namespace}", "exec", "-it", way.pod]
    if way.container is not None:
        out.append(f"--container={way.container}")
    return [*out, "--", *command]

# vim: filetype=python
"""The ways to reach a host for a remote attach: the checks of the values
that a host sends, the selection, the commands, and the configuration (see the
remote attach spec)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hyperspace_client import reach
from hyperspace_client.config import ConfigError, load
from hyperspace_client.reach import KUBECTL, SSH, HostOverride, Way, parse

SID = "0b7c6a52-9d43-4f0e-8a47-3c1d2e5f6a7b"


def present(name: str) -> str | None:
    return f"/usr/bin/{name}"


@pytest.mark.parametrize(
    "entry",
    [
        {"via": "ssh", "dest": "laptop"},
        {"via": "ssh", "dest": "user@laptop.example.ts.net"},
        {"via": "ssh", "dest": "10.0.0.2", "port": 2222},
        {"via": "ssh", "dest": "laptop", "later": "a field of a later client"},
        {"via": "kubectl", "namespace": "agents", "pod": "agent-1-7c9f8"},
        {"via": "kubectl", "namespace": "a", "pod": "p.q", "container": "agent"},
    ],
)
def test_good_entries_are_accepted(entry: dict[str, Any]) -> None:
    assert parse(entry, trusted=False) is not None


@pytest.mark.parametrize(
    "entry",
    [
        {"via": "ssh", "dest": "-oProxyCommand=touch /tmp/x"},
        {"via": "ssh", "dest": "laptop -oProxyCommand=x"},
        {"via": "ssh", "dest": "laptop;rm -rf ~"},
        {"via": "ssh", "dest": ".laptop"},
        {"via": "ssh", "dest": "Root@laptop"},
        {"via": "ssh", "dest": "a" * 254},
        {"via": "ssh", "dest": "laptop", "port": 0},
        {"via": "ssh", "dest": "laptop", "port": 65536},
        {"via": "ssh", "dest": "laptop", "port": True},
        {"via": "ssh", "dest": "laptop", "port": "22"},
        {"via": "ssh"},
        {"via": "sh", "dest": "laptop"},
        {"via": "/bin/sh", "dest": "laptop"},
        {"via": "kubectl", "namespace": "-n", "pod": "p"},
        {"via": "kubectl", "namespace": "agents", "pod": "--as=admin"},
        {"via": "kubectl", "namespace": "agents", "pod": "deploy/agent-1"},
        {"via": "kubectl", "namespace": "agents", "pod": "p", "container": "A"},
        {"via": "kubectl", "pod": "p"},
        "ssh laptop",
    ],
)
def test_bad_entries_from_a_host_are_refused(entry: object) -> None:
    assert parse(entry, trusted=False) is None


def test_only_the_local_configuration_can_name_a_workload_or_a_context() -> None:
    entry = {
        "via": "kubectl",
        "namespace": "agents",
        "pod": "deploy/agent-1",
        "context": "home",
    }
    assert parse(entry, trusted=False) is None
    way = parse(entry, trusted=True)
    assert way is not None and (way.pod, way.context) == ("deploy/agent-1", "home")
    untrusted = parse({**entry, "pod": "agent-1"}, trusted=False)
    assert untrusted is not None and untrusted.context is None


def test_a_pod_finds_its_namespace_name_and_container() -> None:
    env = {
        "KUBERNETES_SERVICE_HOST": "10.0.0.1",
        "POD_NAMESPACE": "agents",
        "POD_NAME": "agent-1-7c9f8",
        "HYPERSPACE_K8S_CONTAINER": "agent",
    }
    assert reach.detect(env, "ignored") == [
        Way(KUBECTL, namespace="agents", pod="agent-1-7c9f8", container="agent")
    ]
    del env["POD_NAME"]
    assert reach.detect(env, "agent-1-xyz")[0].pod == "agent-1-xyz"


def test_a_pod_with_no_namespace_offers_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(reach, "SERVICE_ACCOUNT_NAMESPACE", tmp_path / "none")
    assert reach.detect({"KUBERNETES_SERVICE_HOST": "10.0.0.1"}, "pod") == []
    (tmp_path / "namespace").write_text("agents\n")
    monkeypatch.setattr(reach, "SERVICE_ACCOUNT_NAMESPACE", tmp_path / "namespace")
    found = reach.detect({"KUBERNETES_SERVICE_HOST": "10.0.0.1"}, "pod")
    assert found == [Way(KUBECTL, namespace="agents", pod="pod")]


def test_other_hosts_offer_ssh_to_their_hostname() -> None:
    assert reach.detect({}, "laptop") == [Way(SSH, dest="laptop")]
    assert reach.detect({}, "-bad") == []


def test_the_client_path_is_next_to_the_interpreter(tmp_path: Path) -> None:
    python = tmp_path / "bin" / "python"
    python.parent.mkdir()
    python.touch()
    assert reach.client_path(str(python)) is None
    client = tmp_path / "bin" / "hyperspace"
    client.touch(mode=0o755)
    assert reach.client_path(str(python)) == str(client)


def record(
    *entries: object, client: object = None, harnesses: object = None
) -> dict[str, Any]:
    out: dict[str, Any] = {"name": "h", "kind": "workstation", "reach": list(entries)}
    if client is not None:
        out["client"] = client
    if harnesses is not None:
        out["harnesses"] = harnesses
    return out


KUBE = {"via": "kubectl", "namespace": "agents", "pod": "agent-1"}
LAPTOP = {"via": "ssh", "dest": "laptop"}


def test_the_ways_follow_the_sequence_of_via() -> None:
    found = reach.remote(record(KUBE, LAPTOP), None, ["ssh", "kubectl"], present)
    assert found is not None
    assert [w.via for w in found.ways] == ["ssh", "kubectl"]
    found = reach.remote(record(KUBE, LAPTOP), None, ["kubectl"], present)
    assert found is not None and [w.via for w in found.ways] == ["kubectl"]


def test_a_way_needs_its_program() -> None:
    def no_kubectl(name: str) -> str | None:
        return None if name == "kubectl" else present(name)

    assert reach.remote(record(KUBE), None, ["ssh", "kubectl"], no_kubectl) is None


def test_bad_entries_and_a_bad_client_are_ignored() -> None:
    hostile = {"via": "ssh", "dest": "-oProxyCommand=x"}
    found = reach.remote(
        record(hostile, LAPTOP, client="x; rm -rf ~"), None, ["ssh"], present
    )
    assert found is not None
    assert found.ways == (Way(SSH, dest="laptop"),)
    assert found.client == "hyperspace"
    assert reach.remote(record(hostile), None, ["ssh"], present) is None
    assert reach.remote(None, None, ["ssh"], present) is None


def test_the_harnesses_come_from_the_record() -> None:
    def harnesses(value: object) -> tuple[str, ...] | None:
        found = reach.remote(record(LAPTOP, harnesses=value), None, ["ssh"], present)
        assert found is not None
        return found.harnesses

    assert harnesses(["claude-code", "agy"]) == ("claude-code", "agy")
    assert harnesses([]) == ()
    # No value, or a bad one: the host did not say.
    for bad in (None, "agy", ["agy", 1], ["-x"], ["agy; rm"]):
        assert harnesses(bad) is None
    override = HostOverride(reach=(Way(SSH, dest="laptop"),))
    found = reach.remote(record(LAPTOP, harnesses=["agy"]), override, ["ssh"], present)
    assert found is not None and found.harnesses == ("agy",)


def test_the_local_configuration_replaces_each_field() -> None:
    override = HostOverride(reach=(Way(SSH, dest="luc@laptop.ts.net"),))
    found = reach.remote(
        record(LAPTOP, client="/opt/hs/hyperspace"),
        override,
        ["ssh", "kubectl"],
        present,
    )
    assert found is not None
    assert found.ways == (Way(SSH, dest="luc@laptop.ts.net"),)
    assert found.client == "hyperspace" and found.local
    found = reach.remote(
        record(LAPTOP, client="/opt/hs/hyperspace"),
        HostOverride(client="/usr/local/bin/hyperspace"),
        ["ssh"],
        present,
    )
    assert found is not None
    assert found.ways == (Way(SSH, dest="laptop"),)
    assert found.client == "/usr/local/bin/hyperspace" and not found.local


def test_the_ssh_program_comes_from_attach_or_the_host_override() -> None:
    wrap = ("ssh-wrap", "--agents")
    found = reach.remote(record(LAPTOP), None, ["ssh"], present, wrap)
    assert found is not None and found.ssh == wrap
    own = HostOverride(ssh=("/opt/bin/other",))
    found = reach.remote(record(LAPTOP), own, ["ssh"], present, wrap)
    assert found is not None and found.ssh == ("/opt/bin/other",)
    found = reach.remote(record(LAPTOP), None, ["ssh"], present)
    assert found is not None and found.ssh == ("ssh",)


def test_an_ssh_way_needs_the_configured_program() -> None:
    def only_ssh(name: str) -> str | None:
        return present(name) if name == "ssh" else None

    assert reach.remote(record(LAPTOP), None, ["ssh"], only_ssh) is not None
    assert reach.remote(record(LAPTOP), None, ["ssh"], only_ssh, ("ssh-wrap",)) is None


def test_a_host_can_name_only_a_client_called_hyperspace() -> None:
    assert reach.parse_client("/opt/hs/bin/hyperspace") == "/opt/hs/bin/hyperspace"
    assert reach.parse_client("/usr/bin/python3") is None
    assert reach.parse_client("/bin/sh") is None
    assert reach.parse_client("/usr/bin/python3", trusted=True) == "/usr/bin/python3"
    assert reach.parse_client("hyperspace", trusted=True) is None


def test_the_pin_ignores_only_the_pod_name() -> None:
    a = Way(KUBECTL, namespace="agents", pod="agent-1-aaaaa")
    b = Way(KUBECTL, namespace="agents", pod="agent-1-bbbbb")
    other = Way(KUBECTL, namespace="kube-system", pod="agent-1-aaaaa")
    assert reach.pin(a, "hyperspace") == reach.pin(b, "hyperspace")
    assert reach.pin(a, "hyperspace") != reach.pin(other, "hyperspace")
    assert reach.pin(a, "hyperspace") != reach.pin(a, "/opt/hyperspace")
    ssh = Way(SSH, dest="laptop")
    assert reach.pin(ssh, "hyperspace") != reach.pin(
        Way(SSH, dest="evil"), "hyperspace"
    )


def test_the_commands_of_ssh_and_kubectl() -> None:
    assert reach.argv(Way(SSH, dest="laptop", port=2222), "/opt/hs", SID, "k") == [
        "ssh",
        "-t",
        "-o",
        "ConnectTimeout=10",
        "-p",
        "2222",
        "--",
        "laptop",
        f"exec \"${{SHELL:-/bin/sh}}\" -l -c '/opt/hs attach --no-remote {SID}'",
    ]
    way = Way(KUBECTL, namespace="agents", pod="agent-1", container="agent")
    assert reach.argv(way, "hyperspace", SID, "home") == [
        "kubectl",
        "--context=home",
        "--namespace=agents",
        "exec",
        "-it",
        "agent-1",
        "--container=agent",
        "--",
        "hyperspace",
        "attach",
        "--no-remote",
        SID,
    ]
    own = Way(KUBECTL, namespace="agents", pod="deploy/a", context="lab")
    assert reach.argv(own, "hyperspace", SID, "home")[1] == "--context=lab"
    plain = Way(KUBECTL, namespace="agents", pod="agent-1")
    command = reach.argv(plain, "hyperspace", SID, None)
    assert not any(a.startswith("--context") for a in command)
    with pytest.raises(ValueError):
        reach.argv(Way(SSH, dest="laptop"), "hyperspace", "x; reboot", None)


def test_the_ssh_program_replaces_only_ssh() -> None:
    wrap = ("ssh-wrap", "--agents")
    way = Way(SSH, dest="laptop", port=2222)
    plain = reach.argv(way, "hyperspace", SID, None)
    assert reach.argv(way, "hyperspace", SID, None, wrap) == [*wrap, *plain[1:]]
    plain = reach.new_argv(way, "hyperspace", "/srv/a", None)
    assert reach.new_argv(way, "hyperspace", "/srv/a", None, wrap)[2:] == plain[1:]
    kube = Way(KUBECTL, namespace="agents", pod="agent-1")
    assert reach.argv(kube, "hyperspace", SID, None, wrap)[0] == "kubectl"


def test_the_command_of_a_new_session_has_the_workspace_as_one_argument() -> None:
    way = Way(KUBECTL, namespace="agents", pod="agent-1")
    assert reach.new_argv(way, "hyperspace", "/srv/a b; c", None)[-5:] == [
        "hyperspace",
        "attach",
        "--no-remote",
        "--new",
        "--workspace=/srv/a b; c",
    ]
    ssh = reach.new_argv(Way(SSH, dest="laptop"), "hyperspace", "/srv/$(x)", None)
    assert ssh[-1].endswith("""'--workspace=/srv/$(x)'"'"''""")


def test_the_command_of_a_new_session_can_name_the_harness() -> None:
    way = Way(KUBECTL, namespace="agents", pod="agent-1")
    command = reach.new_argv(way, "hyperspace", "/srv/a", None, harness="agy")
    assert command[-3:] == ["--new", "--harness=agy", "--workspace=/srv/a"]
    for bad in ("-x", "agy x", "Agy", ""):
        with pytest.raises(ValueError):
            reach.new_argv(way, "hyperspace", "/srv/a", None, harness=bad)


@pytest.mark.parametrize(
    "path", ["", "relative", "-rf", "/a\nb", "/a\x1bb", "/" * 4097]
)
def test_a_workspace_of_a_new_session_must_be_absolute_with_no_controls(
    path: str,
) -> None:
    assert not reach.workspace_ok(path)
    with pytest.raises(ValueError):
        reach.new_argv(Way(SSH, dest="laptop"), "hyperspace", path, None)


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def test_the_configuration_of_reach_and_attach(tmp_path: Path) -> None:
    cfg = load(
        {},
        write(
            tmp_path,
            """
[[reach]]
via = "ssh"
dest = "laptop.example.ts.net"

[attach]
via = ["kubectl"]
kube_context = "home"

[attach.hosts.agent-1]
reach = [{ via = "kubectl", namespace = "agents", pod = "deploy/agent-1" }]
client = "/usr/local/bin/hyperspace"
""",
        ),
    )
    assert cfg.reach == [Way(SSH, dest="laptop.example.ts.net")]
    assert cfg.attach_via == ["kubectl"]
    assert cfg.attach_kube_context == "home"
    assert cfg.attach_hosts["agent-1"] == HostOverride(
        (Way(KUBECTL, namespace="agents", pod="deploy/agent-1"),),
        "/usr/local/bin/hyperspace",
    )
    empty = load({}, write(tmp_path, "reach = []\n"))
    assert empty.reach == [] and empty.attach_via == ["ssh", "kubectl"]
    assert empty.attach_ssh == ("ssh",)
    assert empty.attach_recent_done == 10
    assert load({}, write(tmp_path, "")).reach is None


def test_the_configuration_of_the_ssh_program(tmp_path: Path) -> None:
    cfg = load(
        {},
        write(
            tmp_path,
            """
[attach]
ssh = "ssh-wrap"

[attach.hosts.laptop]
ssh = ["/opt/bin/ssh-wrap", "--agents"]

[attach.hosts.agent-1]
client = "/usr/local/bin/hyperspace"
""",
        ),
    )
    assert cfg.attach_ssh == ("ssh-wrap",)
    assert cfg.attach_hosts["laptop"] == HostOverride(
        ssh=("/opt/bin/ssh-wrap", "--agents")
    )
    assert cfg.attach_hosts["agent-1"].ssh is None


@pytest.mark.parametrize(
    "text",
    [
        'reach = [{ via = "ssh", dest = "-oProxyCommand=x" }]',
        'reach = [{ via = "kubectl", namespace = "a", pod = "deploy/x" }]',
        'reach = { via = "ssh" }',
        'attach = { via = ["telnet"] }',
        'attach = { kube_context = "" }',
        'attach.hosts.h = { client = "hyperspace" }',
        'attach.hosts.h = { reach = [{ via = "ssh" }] }',
        'attach = { ssh = "" }',
        "attach = { ssh = [] }",
        'attach = { ssh = ["ssh-wrap", ""] }',
        'attach = { ssh = ["ssh-wrap", 1] }',
        'attach = { ssh = "-oProxyCommand=x" }',
        'attach = { ssh = "ssh\\u0000x" }',
        "attach.hosts.h = { ssh = 1 }",
        "attach = { recent_done = -1 }",
        "attach = { recent_done = true }",
        'attach = { recent_done = "5" }',
    ],
)
def test_bad_configuration_is_an_error(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError):
        load({}, write(tmp_path, text + "\n"))

"""A k3s node without Docker lists its containers through crictl (CFOP-857).

``sudo -n docker ps`` on such a host answers "a password is required": sudo
finds no docker binary for its rule to match. Investigations read that as
missing sudo rights, and ``ssh_list_services`` reported 0 containers.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from tools.ssh import SSHTools

PASSWORD = "sudo: a password is required\n"
DAEMON_OFF = "Warning: Permanently added '10.0.0.1' (ED25519) to the list of known hosts.\nfailed to connect to the docker API at unix:///var/run/docker.sock\n"
UNITS = "k3s-agent.service loaded active running Lightweight Kubernetes\n"
CRICTL = json.dumps({"containers": [{
    "id": "edcafa90bb274c609dcb6c829616c973",
    "metadata": {"name": "postgres", "attempt": 0},
    "image": {"image": "sha256:08176d6c", "userSpecifiedImage": "localhost/pg:16"},
    "state": "CONTAINER_RUNNING",
    "labels": {"io.kubernetes.pod.name": "sre-pg-1", "io.kubernetes.pod.namespace": "data"},
}]})


def _host(docker=(1, "", PASSWORD), which=(1, "", ""), crictl=(0, CRICTL, "")):
    """SSHTools over a fake host; returns it with the list of commands it ran."""
    ran = []

    def run(argv, **_):
        command = argv[-1]
        ran.append(command)
        if command == "command -v docker":
            code, out, err = which
        elif "crictl" in command:
            code, out, err = crictl
        elif "docker" in command:
            code, out, err = docker
        else:
            code, out, err = 0, UNITS, ""
        return MagicMock(returncode=code, stdout=out, stderr=err)

    tools = SSHTools({"box": {"address": "10.0.0.1", "ssh": {"user": "cfop-forensics"}}})
    return tools, ran, patch("tools.ssh.subprocess.run", side_effect=run)


def test_no_docker_lists_through_crictl():
    tools, ran, ssh = _host()
    with ssh:
        out = tools.list_docker_containers("box")
    assert out["success"] is True
    assert (out["runtime"], out["count"]) == ("crictl", 1)
    assert out["docker"] == "not installed on box"
    assert out["containers"] == [{
        "id": "edcafa90bb27", "name": "postgres", "status": "running",
        "image": "localhost/pg:16", "pod": "sre-pg-1", "namespace": "data"}]
    assert "sudo -n crictl ps -a -o json" in ran
    assert "password" not in json.dumps(out)


def test_services_count_the_crictl_containers():
    tools, ran, ssh = _host()
    with ssh:
        out = tools.list_services("box")
    assert (out["containers"], out["container_runtime"], out["systemd"]) == (1, "crictl", 1)
    assert {s["name"] for s in out["services"]} == {"postgres", "k3s-agent"}
    assert "sudo -n crictl ps -o json" in ran, "running services only, so no -a"


def test_a_broken_docker_is_reported_beside_the_crictl_list():
    tools, _, ssh = _host(docker=(1, "", DAEMON_OFF), which=(0, "/usr/bin/docker\n", ""))
    with ssh:
        listed, services = tools.list_docker_containers("box"), tools.list_services("box")
    for out in (listed, services):
        assert "docker ps failed: failed to connect to the docker API" in out["docker"]


def test_docker_answering_costs_one_call():
    tools, ran, ssh = _host(docker=(0, "abc|web|Up 2 days|nginx:1\n", ""))
    with ssh:
        out = tools.list_docker_containers("box")
    assert out["runtime"] == "docker" and "docker" not in out
    assert out["containers"] == [{"id": "abc", "name": "web", "status": "Up 2 days", "image": "nginx:1"}]
    assert len(ran) == 1


@pytest.mark.parametrize("crictl", [(1, "", "crictl: no such runtime"), (0, "not json", ""), (0, "[]", "")])
def test_no_runtime_gives_an_error_and_no_count(crictl):
    tools, _, ssh = _host(crictl=crictl)
    with ssh:
        listed, services = tools.list_docker_containers("box"), tools.list_services("box")
    assert listed["success"] is False
    assert "not installed on box" in listed["error"]
    assert "containers" not in services, "0 would claim the host runs none"
    assert services["containers_error"] == listed["error"]


def test_an_unreachable_host_is_not_called_dockerless():
    tools, ran, ssh = _host(docker=(255, "", "ssh: connect to host 10.0.0.1 port 22: No route to host\n"))
    with ssh:
        out = tools.list_docker_containers("box")
    assert out["success"] is False and "No route to host" in out["stderr"]
    assert len(ran) == 1


@pytest.mark.parametrize("docker", [(1, "", PASSWORD), (0, PASSWORD, "")])
def test_ssh_execute_explains_the_password_refusal(docker):
    tools, _, ssh = _host(docker=docker)
    with ssh:
        out = tools.execute("box", "docker ps 2>&1 | head")
    assert "not installed on box" in out["hint"] and "crictl" in out["hint"]


@pytest.mark.parametrize("which", [(0, "/usr/bin/docker\n", ""), (255, "", "ssh: timeout")])
def test_no_hint_unless_docker_is_known_to_be_absent(which):
    # Installed and refused is a real sudoers refusal (docker rm, say).
    tools, _, ssh = _host(which=which)
    with ssh:
        out = tools.execute("box", "docker rm web")
    assert "hint" not in out

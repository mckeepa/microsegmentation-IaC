"""RDP configuration and tunnel behavior."""

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from lab import access
from lab.config import ConfigError, RDPConfig, Size, VMDef, load_config
from lab.host import ProvisionError
from lab.run import CommandError


def desktop(name: str, port: int) -> VMDef:
    return VMDef(
        name=name,
        blueprint="rocky-desktop",
        size=Size(vcpus=4, memory_gib=6, disk_gib=30),
        segment="desktop",
        ports=(22,),
        run=False,
        rdp=RDPConfig(local_port=port, user="desktop"),
    )


def test_all_reports_stopped_and_continues(monkeypatch: pytest.MonkeyPatch) -> None:
    running, second, stopped = (
        desktop("running", 13389),
        desktop("second", 13390),
        desktop("stopped", 13391),
    )
    cluster = Mock()
    monkeypatch.setattr(
        access,
        "_rdp_vmi_addresses",
        lambda _: {("desktop", "running"): "10.0.0.1", ("desktop", "second"): "10.0.0.2"},
    )
    tunnel = Mock()
    monkeypatch.setattr(access, "open_rdp_tunnel", tunnel)
    assert access.open_rdp_tunnels(cluster, (running, second, stopped)) == 1
    assert tunnel.call_count == 2
    tunnel.assert_any_call(cluster, running, "10.0.0.1")
    tunnel.assert_any_call(cluster, second, "10.0.0.2")


def test_tunnel_uses_guest_loopback_and_requested_local_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    cluster = Mock()
    cluster.ip = "192.0.2.1"
    cluster.vm.name = "outer"
    cluster.vm.user = "labadmin"
    execute = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(access, "run", execute)
    access.open_rdp_tunnel(cluster, desktop("desk", 13389), "10.0.0.1")
    argv = execute.call_args.args[0]
    assert "127.0.0.1:13389:127.0.0.1:3389" in argv
    assert "-f" in argv
    assert "ExitOnForwardFailure=yes" in argv


def test_rdp_waits_for_ssh_then_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    execute = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 255, "", "Connection closed by UNKNOWN port 65535"),
            subprocess.CompletedProcess([], 1, "", "Connection refused"),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
    )
    monkeypatch.setattr(access, "run", execute)
    monkeypatch.setattr(access.time, "sleep", Mock())
    access._wait_for_rdp(["ssh", "labadmin@10.0.0.1"], "desk")
    assert execute.call_count == 3
    probe = execute.call_args.args[0]
    assert "BatchMode=yes" in probe
    assert probe[-1] == "timeout 2 bash -c '</dev/tcp/127.0.0.1/3389'"


def test_rdp_readiness_timeout_does_not_open_tunnel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    now = 0.0

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(access.time, "monotonic", lambda: now)
    monkeypatch.setattr(access.time, "sleep", sleep)
    execute = Mock(return_value=subprocess.CompletedProcess([], 255, "", "Connection refused"))
    monkeypatch.setattr(access, "run", execute)
    cluster = Mock()
    cluster.ip = "192.0.2.1"
    cluster.vm.name = "outer"
    cluster.vm.user = "labadmin"
    with pytest.raises(ProvisionError, match="desktop not ready after 30s.*Connection refused"):
        access.open_rdp_tunnel(cluster, desktop("desk", 13389), "10.0.0.1")
    assert now == 30
    assert all("-L" not in call.args[0] for call in execute.call_args_list)
    assert all(0 < call.kwargs["timeout"] <= 30 for call in execute.call_args_list)


def test_rdp_tunnel_failure_preserves_ssh_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    cluster = Mock()
    cluster.ip = "192.0.2.1"
    cluster.vm.name = "outer"
    cluster.vm.user = "labadmin"
    execute = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, "", ""),
            CommandError("open RDP tunnel failed (exit 255): bind: Address already in use"),
        ]
    )
    monkeypatch.setattr(access, "run", execute)
    with pytest.raises(CommandError, match="Address already in use"):
        access.open_rdp_tunnel(cluster, desktop("desk", 13389), "10.0.0.1")
    assert execute.call_args.kwargs["capture"] is False
    assert execute.call_args.kwargs["stderr_file"] is not None


def test_existing_control_socket_failure_is_not_treated_as_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    cluster = Mock()
    cluster.ip = "192.0.2.1"
    cluster.vm.name = "outer"
    cluster.vm.user = "labadmin"
    path = tmp_path / "secrets"
    path.mkdir()
    import hashlib

    digest = hashlib.sha256(b"desktop/desk/10.0.0.1/13389").hexdigest()[:16]
    (path / f"rdp-{digest}").symlink_to(tmp_path / "other")
    with pytest.raises(ProvisionError, match="symlink"):
        access.open_rdp_tunnel(cluster, desktop("desk", 13389), "10.0.0.1")


def test_noninteractive_password_stdin_does_not_include_secret_in_argv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    cluster = Mock()
    cluster.ip = "192.0.2.1"
    cluster.vm.name = "outer"
    cluster.vm.user = "labadmin"
    monkeypatch.setattr(
        access,
        "_guest_address",
        lambda *_args, **_kwargs: ("10.0.0.10", "labadmin"),
    )
    execute = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(access, "run", execute)

    assert (
        access.set_desktop_password_noninteractive(
            cluster, desktop("desk", 13389), "strong-password"
        )
        == 0
    )
    argv = execute.call_args.args[0]
    assert "chpasswd" in argv
    assert "strong-password" not in argv
    assert execute.call_args.kwargs["input_text"] == "desktop:strong-password\n"


def test_fix_desktop_rdp_restarts_xrdp_and_clears_stale_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    cluster = Mock()
    cluster.ip = "192.0.2.1"
    cluster.vm.name = "outer"
    cluster.vm.user = "labadmin"
    monkeypatch.setattr(
        access,
        "_guest_address",
        lambda *_args, **_kwargs: ("10.0.0.10", "labadmin"),
    )
    execute = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(access, "run", execute)

    assert access.fix_desktop_rdp(cluster, desktop("desk", 13389)) == 0
    script = execute.call_args.args[0][-1]
    assert "systemctl restart xrdp-sesman xrdp" in script
    assert "terminate-user desktop" in script


@pytest.mark.parametrize("operation", ["restart", "terminate"])
def test_rdp_admin_task_uses_guest_ssh_account(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, operation: str
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    cluster = Mock()
    cluster.ip = "192.0.2.1"
    cluster.vm.name = "outer"
    cluster.vm.user = "labadmin"
    monkeypatch.setattr(
        access,
        "_guest_address",
        lambda *_args, **_kwargs: ("10.0.0.10", "labadmin"),
    )
    execute = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(access, "run", execute)
    vm = desktop("desk", 13389)

    if operation == "restart":
        access.restart_desktop_rdp_services(cluster, vm)
    else:
        access.terminate_desktop_sessions(cluster, vm)

    argv = execute.call_args.args[0]
    assert any("labadmin@10.0.0.10" in arg for arg in argv)
    assert not any("desktop@10.0.0.10" in arg for arg in argv)


def test_install_xfce_rdp_fallback_configures_start_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    cluster = Mock()
    cluster.ip = "192.0.2.1"
    cluster.vm.name = "outer"
    cluster.vm.user = "labadmin"
    monkeypatch.setattr(
        access,
        "_guest_address",
        lambda *_args, **_kwargs: ("10.0.0.10", "labadmin"),
    )
    execute = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(access, "run", execute)
    vm = VMDef(
        name="ubuntu-desktop",
        blueprint="ubuntu-desktop",
        size=Size(vcpus=4, memory_gib=8, disk_gib=40),
        segment="mgmt",
        ports=(22,),
        run=True,
        rdp=RDPConfig(local_port=13390, user="desktop"),
    )

    assert access.install_xfce_rdp_fallback(cluster, vm) == 0
    script = execute.call_args.args[0][-1]
    assert "apt-get install" in script
    assert "xfce4" in script
    assert "startxfce4" in script
    assert "/etc/xrdp/startwm.sh" in script


@pytest.mark.parametrize(
    ("blueprint", "desktop", "expected"),
    [
        ("ubuntu-desktop", "gnome", "gnome-session --session=ubuntu"),
        ("ubuntu-desktop", "xfce", "startxfce4"),
        ("rocky-desktop", "distro-default", "startxfce4"),
    ],
)
def test_set_desktop_session_is_per_vm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    blueprint: str,
    desktop: str,
    expected: str,
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    cluster = Mock()
    cluster.ip = "192.0.2.1"
    cluster.vm.name = "outer"
    cluster.vm.user = "labadmin"
    monkeypatch.setattr(
        access,
        "_guest_address",
        lambda *_args, **_kwargs: ("10.0.0.10", "labadmin"),
    )
    execute = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(access, "run", execute)
    vm = VMDef(
        name="desktop-vm",
        blueprint=blueprint,
        size=Size(vcpus=4, memory_gib=6, disk_gib=30),
        segment="mgmt",
        ports=(22,),
        run=True,
        rdp=RDPConfig(local_port=13390, user="desktop"),
    )

    assert access.set_desktop_session(cluster, vm, desktop) == 0
    script = execute.call_args.args[0][-1]
    assert expected in script


def test_rdp_duplicate_ports_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "lab.yaml"
    path.write_text(
        "outer_vm: {name: outer, vcpus: 8, memory_gib: 32, disk_gib: 150}\n"
        "vms:\n"
        "  - {name: a, blueprint: rocky-desktop, segment: a, ports: [22], "
        "size: {vcpus: 1, memory_gib: 1, disk_gib: 10}, "
        "rdp: {local_port: 13389, user: desktop}}\n"
        "  - {name: b, blueprint: rocky-desktop, segment: b, ports: [22], "
        "size: {vcpus: 1, memory_gib: 1, disk_gib: 10}, "
        "rdp: {local_port: 13389, user: desktop}}\n"
    )
    with pytest.raises(ConfigError, match="unique"):
        load_config(path)

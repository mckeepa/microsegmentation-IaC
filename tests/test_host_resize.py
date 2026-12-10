"""Host resize safety and recovery; no real libvirt mutations."""

import subprocess
from unittest.mock import Mock

import pytest

from lab import editor, host, host_resize
from lab.config import OuterVM
from lab.host import ProvisionError
from lab.run import CommandError

VM = OuterVM("outer", "ubuntu-24.04", 8, 32, 150, "default", "labadmin")
CURRENT = {
    "name": "outer",
    "state": "shut off",
    "disk_gib": 150,
    "memory_gib": 32,
    "max_memory_gib": 32,
    "volume": "/pool/outer.qcow2",
}


@pytest.fixture
def resize_setup(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    monkeypatch.setattr(editor, "definitions", lambda: {"revision": "current"})
    monkeypatch.setattr(host_resize, "load_config", lambda: Mock(outer_vm=VM))
    monkeypatch.setattr(host_resize, "inspect", Mock(return_value=CURRENT.copy()))
    monkeypatch.setattr(
        host_resize.os,
        "sysconf",
        lambda key: 128 * host_resize.GIB if key == "SC_PHYS_PAGES" else 1,
    )

    def command(args: list[str], _description: str) -> str:
        if args[0] == "domstate":
            return "shut off (shutdown)"
        if args[0] == "snapshot-list":
            return ""
        if args[0] == "pool-info":
            return f"Available: {1000 * host_resize.GIB}\n"
        return ""

    virsh = Mock(side_effect=command)
    save = Mock()
    monkeypatch.setattr(host_resize, "_virsh", virsh)
    monkeypatch.setattr(editor, "save_outer_resources", save)
    return virsh, save


def test_offline_resize_grows_disk_and_memory(
    resize_setup: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    virsh, save = resize_setup
    monkeypatch.setattr(
        host_resize,
        "inspect",
        Mock(
            side_effect=[
                CURRENT.copy(),
                {**CURRENT, "disk_gib": 200, "memory_gib": 40, "max_memory_gib": 40},
            ]
        ),
    )
    host_resize.resize(40, 200, "current")
    commands = [call.args[0] for call in virsh.call_args_list]
    assert ["vol-resize", "/pool/outer.qcow2", str(200 * host_resize.GIB)] in commands
    assert commands.index(["setmaxmem", "outer", str(40 * 1024**2), "--config"]) < commands.index(
        ["setmem", "outer", str(40 * 1024**2), "--config"]
    )
    save.assert_called_once_with(40, 200, "current")


def test_memory_reduction_and_partial_recovery(
    resize_setup: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    virsh, save = resize_setup
    monkeypatch.setattr(
        host_resize,
        "inspect",
        Mock(
            side_effect=[
                {**CURRENT, "memory_gib": 24, "max_memory_gib": 32},
                {**CURRENT, "memory_gib": 24, "max_memory_gib": 24},
            ]
        ),
    )
    host_resize.resize(24, 150, "current")
    commands = [call.args[0] for call in virsh.call_args_list]
    assert ["setmaxmem", "outer", str(24 * 1024**2), "--config"] in commands
    assert not any(command[0] == "setmem" for command in commands)
    save.assert_called_once()


def test_resize_detects_unapplied_resources(resize_setup: tuple[Mock, Mock]) -> None:
    _, save = resize_setup
    with pytest.raises(ProvisionError, match="do not match the requested size"):
        host_resize.resize(40, 200, "current")
    save.assert_not_called()


@pytest.mark.parametrize("reason", ["running", "shrink", "snapshot", "saved", "revision"])
def test_resize_refuses_unsafe_state_before_mutation(
    resize_setup: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    virsh, save = resize_setup
    memory, disk, revision = 32, 150, "current"
    if reason == "running":
        monkeypatch.setattr(
            host_resize, "inspect", Mock(return_value={**CURRENT, "state": "running"})
        )
    if reason == "shrink":
        disk = 149
    if reason in {"snapshot", "saved"}:
        virsh.side_effect = lambda args, _desc: (
            "shut off (saved)"
            if reason == "saved" and args[0] == "domstate"
            else "snapshot1\n"
            if reason == "snapshot" and args[0] == "snapshot-list"
            else ""
        )
    if reason == "revision":
        revision = "stale"
    with pytest.raises((ProvisionError, editor.EditConflict)):
        host_resize.resize(memory, disk, revision)
    assert not any(
        call.args[0][0] in {"setmem", "setmaxmem", "vol-resize"} for call in virsh.call_args_list
    )
    save.assert_not_called()


def test_partial_disk_change_is_reported(resize_setup: tuple[Mock, Mock]) -> None:
    virsh, save = resize_setup
    original = virsh.side_effect

    def fail_memory(args: list[str], description: str) -> str:
        if args[0] == "setmaxmem":
            raise CommandError("libvirt refused memory")
        return original(args, description)

    virsh.side_effect = fail_memory
    with pytest.raises(ProvisionError, match="Some changes may already be applied"):
        host_resize.resize(40, 200, "current")
    save.assert_not_called()


def test_resize_preserves_physical_host_memory_reserve(resize_setup: tuple[Mock, Mock]) -> None:
    virsh, save = resize_setup
    with pytest.raises(ProvisionError, match="leave at least 2 GiB"):
        host_resize.resize(127, 150, "current")
    assert not any(call.args[0][0] == "setmaxmem" for call in virsh.call_args_list)
    save.assert_not_called()


@pytest.mark.parametrize("shortfall", [0, 1])
def test_disk_growth_requires_growth_plus_twenty_gib(
    resize_setup: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch, shortfall: int
) -> None:
    virsh, save = resize_setup
    original = virsh.side_effect

    def free_space(args: list[str], description: str) -> str:
        if args[0] == "pool-info":
            return f"Available: {70 * host_resize.GIB - shortfall}\n"
        return original(args, description)

    virsh.side_effect = free_space
    monkeypatch.setattr(
        host_resize, "inspect", Mock(side_effect=[CURRENT.copy(), {**CURRENT, "disk_gib": 200}])
    )
    if shortfall:
        with pytest.raises(ProvisionError, match="growth plus 20 GiB"):
            host_resize.resize(32, 200, "current")
        save.assert_not_called()
        assert not any(call.args[0][0] == "vol-resize" for call in virsh.call_args_list)
    else:
        host_resize.resize(32, 200, "current")
        save.assert_called_once()


def test_host_inspection_checks_volume_and_backing_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host, "assert_managed", Mock())
    monkeypatch.setattr(host, "domain_state", lambda _: "shut off")
    domain = """
<domain><memory unit="KiB">33554432</memory><currentMemory unit="KiB">33554432</currentMemory>
<devices><disk type="file" device="disk"><driver type="qcow2"/>
<source file="/pool/outer.qcow2"/><target dev="vda"/></disk></devices></domain>
"""
    volume = f"""
<volume><capacity unit="bytes">{150 * host_resize.GIB}</capacity>
<target><format type="qcow2"/></target></volume>
"""
    command = Mock(
        side_effect=lambda args, _: (
            domain if args[0] == "dumpxml" else "default" if args[0] == "vol-pool" else volume
        )
    )
    monkeypatch.setattr(host_resize, "_virsh", command)
    assert host_resize.inspect(VM)["disk_gib"] == 150
    volume = volume.replace("</volume>", "<backingStore><path>/base</path></backingStore></volume>")
    with pytest.raises(ProvisionError, match="backing"):
        host_resize.inspect(VM)


def test_filesystem_growth_has_layout_guards_and_valid_shell() -> None:
    import shlex

    cluster = Mock()
    host_resize.grow_filesystem(cluster)
    command = cluster.rsh.call_args.args[0]
    script = shlex.split(command)[2]
    assert script.index("findmnt -no FSTYPE /") < script.index("growpart /dev/vda 3")
    assert "ubuntu-vg" in script
    assert "pv_count,lv_count" in script
    assert "pvresize /dev/vda3" in script
    assert "lvextend -l +100%FREE -r" in script
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)

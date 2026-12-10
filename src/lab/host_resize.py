"""Guarded offline resizing of the managed outer VM."""

import os
import shlex
import xml.etree.ElementTree as ET
from typing import TypedDict

from lab import editor, host
from lab.cluster import Cluster
from lab.config import ConfigError, OuterVM, load_config
from lab.host import ProvisionError
from lab.run import CommandError, run

GIB = 1024**3


class HostResources(TypedDict):
    name: str
    state: str
    disk_gib: int
    memory_gib: int
    max_memory_gib: int
    volume: str


def _virsh(args: list[str], description: str) -> str:
    return run([*host.VIRSH, *args], description=description, timeout=60).stdout


def inspect(vm: OuterVM) -> HostResources:
    host.assert_managed(vm)
    xml = ET.fromstring(_virsh(["dumpxml", vm.name, "--inactive"], "inspect host VM definition"))
    disks = xml.findall("./devices/disk[@device='disk']")
    if len(disks) != 1 or disks[0].get("type") != "file":
        raise ProvisionError("host resizing requires exactly one file-backed disk")
    disk = disks[0]
    target = disk.find("target")
    source = disk.find("source")
    driver = disk.find("driver")
    if (
        target is None
        or target.get("dev") != "vda"
        or source is None
        or not source.get("file")
        or driver is None
        or driver.get("type") != "qcow2"
    ):
        raise ProvisionError("host resizing requires a qcow2 vda disk")
    path = str(source.get("file"))
    if _virsh(["vol-pool", path], "inspect host VM volume pool").strip() != "default":
        raise ProvisionError("host resizing requires a volume in the default storage pool")
    vol = ET.fromstring(_virsh(["vol-dumpxml", path], "inspect host VM storage volume"))
    volume_format = vol.find("./target/format")
    if (
        vol.find("./backingStore/path") is not None
        or volume_format is None
        or volume_format.get("type") != "qcow2"
    ):
        raise ProvisionError("host resizing refuses backing chains or non-qcow2 volumes")
    capacity = vol.find("capacity")
    memory = xml.find("memory")
    current = xml.find("currentMemory")
    if (
        capacity is None
        or capacity.get("unit") != "bytes"
        or not capacity.text
        or memory is None
        or memory.get("unit") != "KiB"
        or not memory.text
        or current is None
        or current.get("unit") != "KiB"
        or not current.text
    ):
        raise ProvisionError("unsupported libvirt disk or memory units")
    disk_bytes = int(capacity.text)
    max_kib, current_kib = int(memory.text), int(current.text)
    if disk_bytes % GIB or max_kib % (1024 * 1024) or current_kib % (1024 * 1024):
        raise ProvisionError("host resizing requires whole-GiB disk and memory")
    return {
        "name": vm.name,
        "state": host.domain_state(vm.name),
        "disk_gib": disk_bytes // GIB,
        "memory_gib": current_kib // (1024 * 1024),
        "max_memory_gib": max_kib // (1024 * 1024),
        "volume": path,
    }


def resize(memory_gib: int, disk_gib: int, revision: str) -> HostResources:
    with editor.LOCK:
        definitions = editor.definitions()
        if definitions["revision"] != revision:
            raise editor.EditConflict("lab definition changed; reload before resizing")
        vm = load_config().outer_vm
        current = inspect(vm)
        if current["state"] != "shut off":
            raise ProvisionError("shut down the hosting VM before resizing")
        state = _virsh(["domstate", vm.name, "--reason"], "check host VM shutdown reason")
        if "saved" in state.lower():
            raise ProvisionError("remove the managed save state before resizing")
        if _virsh(["snapshot-list", vm.name, "--name"], "check host VM snapshots").strip():
            raise ProvisionError("host resizing is not supported while snapshots exist")
        old_disk = current["disk_gib"]
        old_memory = current["memory_gib"]
        old_max = current["max_memory_gib"]
        if disk_gib < old_disk:
            raise ProvisionError("shrinking the host disk is not supported")
        host_memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        if memory_gib <= 0 or memory_gib * GIB > host_memory - 2 * GIB:
            raise ProvisionError("host memory must leave at least 2 GiB for the physical host")
        if disk_gib > old_disk:
            pool = _virsh(["pool-info", "default", "--bytes"], "check host disk free space")
            available = next(
                (
                    int(line.split(":", 1)[1].strip())
                    for line in pool.splitlines()
                    if line.startswith("Available:")
                ),
                None,
            )
            if available is None or available < (disk_gib - old_disk + 20) * GIB:
                raise ProvisionError("default storage pool needs disk growth plus 20 GiB free")
        try:
            if disk_gib > old_disk:
                _virsh(
                    ["vol-resize", current["volume"], str(disk_gib * GIB)],
                    "grow host VM virtual disk",
                )
            size = str(memory_gib * 1024 * 1024)
            if memory_gib > old_max:
                _virsh(["setmaxmem", vm.name, size, "--config"], "raise host VM maximum memory")
            if memory_gib != old_memory:
                _virsh(["setmem", vm.name, size, "--config"], "set host VM memory")
            if memory_gib < old_max:
                _virsh(["setmaxmem", vm.name, size, "--config"], "lower host VM maximum memory")
            updated = inspect(vm)
            if (
                updated["disk_gib"] != disk_gib
                or updated["memory_gib"] != memory_gib
                or updated["max_memory_gib"] != memory_gib
            ):
                raise ProvisionError("libvirt resources do not match the requested size")
            editor.save_outer_resources(memory_gib, disk_gib, revision)
            return updated
        except (CommandError, OSError, ConfigError, editor.EditConflict, ProvisionError) as error:
            raise ProvisionError(
                f"resize did not complete: {error}. Some changes may already be applied; "
                "reload host resources and retry before starting the VM."
            ) from error


def grow_filesystem(cluster: Cluster) -> None:
    """Grow the expected single-PV Ubuntu LVM root after a virtual disk increase."""
    preflight = r"""set -eu
root=$(findmnt -no SOURCE /)
test "$(findmnt -no FSTYPE /)" = ext4
test "$(readlink -f "$root")" = "$(readlink -f /dev/ubuntu-vg/ubuntu-lv)"
test "$(sudo -n pvs --noheadings -o pv_name,vg_name | awk '$2=="ubuntu-vg" {print $1}')" = /dev/vda3
test "$(sudo -n vgs --noheadings -o pv_count,lv_count ubuntu-vg | awk '{print $1 ":" $2}')" = 1:1
test "$(sudo -n lvs --noheadings -o lv_name ubuntu-vg | tr -d '[:space:]')" = ubuntu-lv
test "$(lsblk -nrpo NAME,TYPE /dev/vda | awk '$2=="part" {print $1}' | tail -n 1)" = /dev/vda3
command -v growpart >/dev/null
command -v resize2fs >/dev/null
"""
    script = r"""set -eu
if output=$(sudo -n growpart /dev/vda 3 2>&1); then
  printf '%s\n' "$output"
else
  case "$output" in
    NOCHANGE:*) printf '%s\n' "$output" ;;
    *) printf '%s\n' "$output" >&2; exit 1 ;;
  esac
fi
sudo -n pvresize /dev/vda3
free=$(sudo -n vgs --noheadings -o vg_free_count ubuntu-vg | tr -d '[:space:]')
if [ "$free" -gt 0 ]; then
  sudo -n lvextend -l +100%FREE -r /dev/ubuntu-vg/ubuntu-lv
else
  sudo -n resize2fs /dev/ubuntu-vg/ubuntu-lv
fi
"""
    cluster.rsh(
        "bash -c " + shlex.quote(preflight + script),
        "expand host VM root partition, LVM and filesystem",
        timeout=300,
    )

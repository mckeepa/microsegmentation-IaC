"""VM reconciliation tests: blueprints, manifests, and guest access commands."""

import base64
import json
import shlex
import subprocess
from unittest.mock import Mock

import pytest
import yaml

from lab import access, vms
from lab.access import guest_ssh_command
from lab.config import OuterVM, Size, VMDef
from lab.host import ProvisionError
from lab.vms import (
    blueprint_inventory_details,
    cloud_init_secret_manifest,
    load_blueprint,
    render_guest_user_data,
    vm_manifest,
)

WEB = VMDef(
    name="web-01",
    blueprint="ubuntu-server",
    size=Size(vcpus=2, memory_gib=2, disk_gib=10),
    segment="web",
    ports=(22, 8080),
    run=True,
)
OUTER = OuterVM(
    name="outer",
    os="ubuntu-24.04",
    vcpus=8,
    memory_gib=32,
    disk_gib=150,
    network="default",
    user="labadmin",
)


def test_repo_blueprints_load_with_pinned_images() -> None:
    for name in ("ubuntu-server", "rocky-server", "ubuntu-desktop"):
        blueprint = load_blueprint(name)
        assert blueprint.image_url.startswith("https://")
        assert "latest" not in blueprint.image_url
        assert len(blueprint.image_sha256) == 64


def test_unknown_blueprint_lists_available() -> None:
    with pytest.raises(ProvisionError, match="available"):
        load_blueprint("no-such-blueprint")


def test_blueprint_inventory_details_identify_distro_and_desktop() -> None:
    ubuntu = blueprint_inventory_details("ubuntu-desktop", rdp_enabled=True)
    assert ubuntu["distro"] == "Ubuntu 24.04"
    assert ubuntu["os"] == "ubuntu-24.04"
    assert ubuntu["desktop"] == "Yes (RDP)"

    rocky = blueprint_inventory_details("rocky-server", rdp_enabled=False)
    assert rocky["distro"] == "Rocky 10"
    assert rocky["desktop"] == "No"


def test_guest_user_data_injects_key_and_disables_passwords() -> None:
    blueprint = load_blueprint("ubuntu-server")
    user_data = render_guest_user_data(blueprint, "web-01", "ssh-ed25519 AAAA key")
    assert "hostname: web-01" in user_data
    assert "- ssh-ed25519 AAAA key" in user_data
    assert "ssh_pwauth: false" in user_data
    assert "lock_passwd: true" in user_data


def test_ubuntu_desktop_cloud_init_renders_and_configures_rdp() -> None:
    blueprint = load_blueprint("ubuntu-desktop")
    rendered = render_guest_user_data(blueprint, "ubuntu-desktop", "ssh-ed25519 AAAA key")
    config = yaml.safe_load(rendered)
    assert config["hostname"] == "ubuntu-desktop"
    assert config["users"][0]["ssh_authorized_keys"] == ["ssh-ed25519 AAAA key"]
    assert config["users"][1]["name"] == "desktop"
    assert config["users"][1]["lock_passwd"] is True
    assert config["ssh_pwauth"] is False
    script = config["write_files"][0]["content"]
    assert "apt-get -y install ubuntu-desktop xrdp xorgxrdp" in script
    assert "port=tcp://127.0.0.1:3389" in script
    assert "startxfce4" in script
    assert script.index("adduser xrdp ssl-cert") < script.index("systemctl restart xrdp")
    assert script.index("port=tcp://127.0.0.1:3389") < script.index("systemctl restart xrdp")
    files = {item["path"]: item["content"] for item in config["write_files"]}
    cloud_network = yaml.safe_load(
        files["/etc/cloud/cloud.cfg.d/99-microsegmentation-lab-network.cfg"]
    )
    netplan = yaml.safe_load(files["/etc/netplan/90-microsegmentation-lab.yaml"])
    nic = netplan["network"]["ethernets"]["lab-nic"]
    assert cloud_network["network"]["config"] == "disabled"
    assert nic["match"] == {"name": "en*"}
    assert nic["renderer"] == "networkd"
    assert nic["dhcp4"] is True
    assert script.index("netplan apply") < script.index("apt-get update")
    assert config["runcmd"] == [["bash", "/usr/local/sbin/configure-lab-desktop"]]
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)


def test_vm_manifest_encodes_definition() -> None:
    blueprint = load_blueprint("ubuntu-server")
    manifest = vm_manifest(WEB, blueprint, "#cloud-config")
    assert manifest["metadata"]["namespace"] == "web"
    assert manifest["spec"]["runStrategy"] == "Always"
    domain = manifest["spec"]["template"]["spec"]["domain"]
    assert domain["cpu"]["cores"] == 2
    assert domain["memory"]["guest"] == "2Gi"
    assert domain["devices"]["interfaces"][0]["ports"] == [{"port": 22}, {"port": 8080}]
    dv = manifest["spec"]["dataVolumeTemplates"][0]
    assert dv["spec"]["storage"]["resources"]["requests"]["storage"] == "10Gi"
    assert dv["spec"]["source"]["http"]["url"] == blueprint.image_url
    cloud_init = manifest["spec"]["template"]["spec"]["volumes"][1]["cloudInitNoCloud"]
    assert cloud_init == {"secretRef": {"name": "web-01-cloud-init"}}
    assert "userData" not in cloud_init


def test_cloud_init_secret_holds_rendered_userdata() -> None:
    secret = cloud_init_secret_manifest(WEB, "#cloud-config\nhostname: web-01\n")
    assert secret["metadata"] == {
        "name": "web-01-cloud-init",
        "namespace": "web",
        "labels": {
            "lab.local/managed-by": "microsegmentation-iac-v2",
            "lab.local/segment": "web",
        },
    }
    encoded = secret["data"]["userdata"]
    assert base64.b64decode(encoded).decode() == "#cloud-config\nhostname: web-01\n"


def test_halted_when_run_false() -> None:
    stopped = VMDef(
        name="db-01",
        blueprint="rocky-server",
        size=WEB.size,
        segment="db",
        ports=(22,),
        run=False,
    )
    manifest = vm_manifest(stopped, load_blueprint("rocky-server"), "#cloud-config")
    assert manifest["spec"]["runStrategy"] == "Halted"


def test_apply_waits_for_webhook_before_writing(monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = Mock()
    cluster.wait_for_kubevirt_api.side_effect = ProvisionError("webhook readiness timed out")
    keypair = Mock()
    monkeypatch.setattr(vms, "ensure_keypair", keypair)
    with pytest.raises(ProvisionError, match="webhook readiness timed out"):
        vms.apply_vms(cluster, (WEB,))
    keypair.assert_not_called()
    cluster.rsh.assert_not_called()


def test_apply_proceeds_after_webhook_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = Mock()
    monkeypatch.setattr(vms, "ensure_keypair", Mock(return_value=("key", "ssh-ed25519 AAAA")))
    vms.apply_vms(cluster, (WEB,))
    calls = [call[0] for call in cluster.mock_calls]
    assert calls.index("wait_for_kubevirt_api") < calls.index("rsh")
    manifests = list(yaml.safe_load_all(cluster.rsh.call_args.kwargs["input_text"]))
    assert [item["kind"] for item in manifests] == ["Namespace", "Secret", "VirtualMachine"]


def test_guest_ssh_jumps_via_outer_vm(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    argv = guest_ssh_command(OUTER, "192.168.122.57", "web-01", "10.42.0.10", "labadmin")
    assert argv[-1] == "labadmin@10.42.0.10"
    proxy = next(a for a in argv if a.startswith("ProxyCommand="))
    assert "labadmin@192.168.122.57" in proxy
    assert "-W %h:%p" in proxy
    assert any("web-01_ed25519" in a for a in argv)


@pytest.mark.parametrize(
    ("blueprint", "package_command", "expected_os"),
    [
        ("ubuntu-server", "apt-get", "ubuntu"),
        ("rocky-server", "dnf", "rocky"),
        ("rocky-desktop", "dnf", "rocky"),
    ],
)
def test_patch_uses_guest_package_manager_without_reboot(
    monkeypatch: pytest.MonkeyPatch, blueprint: str, package_command: str, expected_os: str
) -> None:
    vm = VMDef(
        name="guest", blueprint=blueprint, size=WEB.size, segment="web", ports=(22,), run=True
    )
    cluster = Mock()
    cluster.ip = "192.0.2.1"
    monkeypatch.setattr(
        access, "_guest_address", lambda _cluster, _name, **_kwargs: ("10.0.0.1", "labadmin")
    )
    monkeypatch.setattr(access, "guest_ssh_command", lambda *_args: ["ssh", "labadmin@10.0.0.1"])
    execute = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(access, "run", execute)
    assert access.patch_vm(cluster, vm) == 0
    args = execute.call_args.args[0]
    script = shlex.split(args[-1])[0]
    assert f'"$ID" != {expected_os}' in script
    assert script.index("cloud-init status --wait") < script.index(package_command)
    assert "reboot\n" not in script
    assert args[-5:-1] == ["sudo", "-n", "bash", "-c"]
    assert "BatchMode=yes" in args
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)


def test_patch_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = Mock()
    cluster.ip = "192.0.2.1"
    monkeypatch.setattr(
        access, "_guest_address", lambda _cluster, _name, **_kwargs: ("10.0.0.1", "labadmin")
    )
    monkeypatch.setattr(access, "guest_ssh_command", lambda *_args: ["ssh", "labadmin@10.0.0.1"])
    monkeypatch.setattr(access, "run", Mock(return_value=subprocess.CompletedProcess([], 23)))
    assert access.patch_vm(cluster, WEB) == 23


def test_patch_resolves_only_the_matching_managed_instance() -> None:
    cluster = Mock()
    instance = {
        "metadata": {
            "name": WEB.name,
            "namespace": "other",
            "labels": {"lab.local/blueprint": WEB.blueprint},
        },
        "status": {"phase": "Running", "interfaces": [{"ipAddress": "10.0.0.1"}]},
    }
    cluster.rsh.return_value.stdout = json.dumps({"items": [instance]})
    with pytest.raises(ProvisionError, match="no running managed instance"):
        access._guest_address(cluster, WEB.name, vm=WEB)
    instance["metadata"]["namespace"] = WEB.segment
    instance["metadata"]["labels"]["lab.local/blueprint"] = "rocky-server"
    cluster.rsh.return_value.stdout = json.dumps({"items": [instance]})
    with pytest.raises(ProvisionError, match="blueprint does not match"):
        access._guest_address(cluster, WEB.name, vm=WEB)
    instance["metadata"]["labels"]["lab.local/blueprint"] = WEB.blueprint
    instance["status"]["phase"] = "Pending"
    cluster.rsh.return_value.stdout = json.dumps({"items": [instance]})
    with pytest.raises(ProvisionError, match="not running"):
        access._guest_address(cluster, WEB.name, vm=WEB)

"""Safe editing and one-VM reconciliation."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from lab import editor, vms
from lab.config import ConfigError, load_config
from lab.host import ProvisionError
from labd import app as labd_app

LAB = """\
# Keep this comment.
outer_vm:
  name: host
  vcpus: 4
  memory_gib: 8
  disk_gib: 30
vms:
  - name: first
    blueprint: ubuntu
    size: {vcpus: 2, memory_gib: 2, disk_gib: 10}
    segment: web
    ports: [22]
    run: false
"""

SPEC = """\
# Pinned image
image_url: https://example.test/image.img
image_sha256: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
os: ubuntu-24.04
user: labadmin
"""
TEMPLATE = "#cloud-config\nhostname: {hostname}\nuser: {user}\nkey: {ssh_public_key}\n"


@pytest.fixture
def workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    config = tmp_path / "lab.yaml"
    config.write_text(LAB)
    blueprints = tmp_path / "blueprints"
    folder = blueprints / "ubuntu"
    folder.mkdir(parents=True)
    (folder / "blueprint.yaml").write_text(SPEC)
    (folder / "user-data.yaml").write_text(TEMPLATE)
    monkeypatch.setattr(vms, "BLUEPRINTS_DIR", blueprints)
    monkeypatch.setattr(editor, "load_labd_config", lambda: SimpleNamespace(lab_yaml=str(config)))
    return config


def new_blueprint() -> dict[str, object]:
    return {
        "name": "new-ubuntu",
        "image_url": "https://example.test/image.img",
        "image_sha256": "a" * 64,
        "os": "ubuntu-24.04",
        "user": "labadmin",
        "user_data_template": TEMPLATE,
    }


def new_vm(name: str = "second") -> dict[str, object]:
    return {
        "name": name,
        "blueprint": "ubuntu",
        "segment": "web",
        "size": {"vcpus": 2, "memory_gib": 3, "disk_gib": 12},
        "ports": [22, 443],
        "run": False,
        "rdp": None,
    }


def test_blueprint_create_edit_and_conflict(workspace: Path) -> None:
    created = editor.save_blueprint(new_blueprint(), None)
    assert vms.load_blueprint("new-ubuntu").user_data_template == TEMPLATE
    updated = new_blueprint()
    updated["os"] = "rocky-10"
    editor.save_blueprint(updated, str(created["revision"]))
    assert editor.blueprint("new-ubuntu")["os"] == "rocky-10"
    with pytest.raises(editor.EditConflict, match="changed"):
        editor.save_blueprint(updated, str(created["revision"]))
    current = editor.blueprint("ubuntu")
    current["user"] = "other"
    editor.save_blueprint(current, str(current["revision"]))
    assert "# Pinned image" in (workspace.parent / "blueprints/ubuntu/blueprint.yaml").read_text()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "../outside"),
        ("image_url", "http://example.test/image"),
        ("image_sha256", "invalid"),
        ("user", "bad user"),
        ("user_data_template", "#cloud-config\nhostname: {unknown}"),
        ("user_data_template", "#cloud-config\nhostname: ["),
    ],
)
def test_blueprint_rejects_invalid_input_without_writing(
    workspace: Path, field: str, value: str
) -> None:
    data = new_blueprint()
    data[field] = value
    with pytest.raises(ConfigError):
        editor.save_blueprint(data, None)
    assert not (workspace.parent / "blueprints/new-ubuntu").exists()


def test_blueprint_refuses_symlink(workspace: Path) -> None:
    folder = workspace.parent / "blueprints/ubuntu"
    (folder / "user-data.yaml").unlink()
    (folder / "user-data.yaml").symlink_to(workspace)
    with pytest.raises(ConfigError, match="symlink"):
        editor.blueprint("ubuntu")


def test_vm_save_preserves_comments_and_is_explicit(workspace: Path) -> None:
    revision = str(editor.definitions()["revision"])
    updated = editor.save_vm(new_vm(), revision, None)
    assert "# Keep this comment." in workspace.read_text()
    assert [vm.name for vm in load_config(workspace).vms] == ["first", "second"]
    assert updated["revision"] != revision
    with pytest.raises(editor.EditConflict, match="changed"):
        editor.save_vm(new_vm("third"), revision, None)
    assert [vm.name for vm in load_config(workspace).vms] == ["first", "second"]


def test_vm_creation_supports_empty_fleet(workspace: Path) -> None:
    workspace.write_text(LAB.split("vms:", 1)[0] + "vms:\n")
    editor.save_vm(new_vm(), str(editor.definitions()["revision"]), None)
    assert [vm.name for vm in load_config(workspace).vms] == ["second"]


def test_vm_save_rejects_duplicate_and_unknown_blueprint(workspace: Path) -> None:
    revision = str(editor.definitions()["revision"])
    with pytest.raises(editor.EditConflict, match="already exists"):
        editor.save_vm(new_vm("first"), revision, None)
    data = new_vm()
    data["blueprint"] = "missing"
    with pytest.raises(ConfigError, match="does not exist"):
        editor.save_vm(data, revision, None)
    assert workspace.read_text() == LAB


def test_apply_one_rejects_unmanaged_vm_and_disk_change(workspace: Path) -> None:
    vm = load_config(workspace).vms[0]
    namespace = {"metadata": {"labels": {vms.MANAGED_LABEL: vms.MANAGED_VALUE}}}
    desired = vms.vm_manifest(vm, vms.load_blueprint("ubuntu"), "")
    desired["metadata"]["labels"][vms.MANAGED_LABEL] = "someone-else"
    cluster = Mock()
    cluster.rsh.side_effect = [
        subprocess.CompletedProcess([], 0, json.dumps(namespace)),
        subprocess.CompletedProcess([], 0, json.dumps({"items": [desired]})),
    ]
    with pytest.raises(ProvisionError, match="outside its managed namespace"):
        vms.apply_vm(cluster, vm)
    cluster.wait_for_kubevirt_api.assert_not_called()
    desired["metadata"]["labels"][vms.MANAGED_LABEL] = vms.MANAGED_VALUE
    desired["spec"]["dataVolumeTemplates"][0]["spec"]["storage"]["resources"]["requests"][
        "storage"
    ] = "50Gi"
    cluster.rsh.side_effect = [
        subprocess.CompletedProcess([], 0, json.dumps(namespace)),
        subprocess.CompletedProcess([], 0, json.dumps({"items": [desired]})),
    ]
    with pytest.raises(ProvisionError, match="disk size"):
        vms.apply_vm(cluster, vm)
    cluster.wait_for_kubevirt_api.assert_not_called()


def test_apply_one_only_reconciles_selected_vm(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vm = load_config(workspace).vms[0]
    cluster = Mock()
    cluster.rsh.side_effect = [
        subprocess.CompletedProcess([], 0, ""),
        subprocess.CompletedProcess([], 0, '{"items": []}'),
    ]
    apply = Mock()
    monkeypatch.setattr(vms, "apply_vms", apply)
    vms.apply_vm(cluster, vm)
    apply.assert_called_once_with(cluster, (vm,))


def test_api_save_requires_auth_and_confirmation(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path / "state"))
    config = load_config(workspace)
    monkeypatch.setattr(labd_app, "cluster_and_config", lambda: (config, Mock()))
    client = TestClient(labd_app.app)
    body = {**new_vm(), "revision": editor.definitions()["revision"], "original_name": None}
    assert client.put("/api/definitions/vms/second", json=body).status_code == 401
    client.auth = ("lab", labd_app.get_password())
    assert client.put("/api/definitions/vms/second", json=body).status_code == 200
    assert (
        client.post(
            "/api/definitions/vms/first/apply",
            json={"revision": editor.definitions()["revision"], "confirmation": "yes"},
        ).status_code
        == 400
    )


def test_blueprint_api_create_and_stale_edit(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path / "state"))
    client = TestClient(labd_app.app)
    client.auth = ("lab", labd_app.get_password())
    payload = {**new_blueprint(), "revision": None}
    response = client.put("/api/blueprints/new-ubuntu", json=payload)
    assert response.status_code == 200
    revision = response.json()["revision"]
    payload["revision"] = revision
    payload["os"] = "rocky-10"
    assert client.put("/api/blueprints/new-ubuntu", json=payload).status_code == 200
    assert client.put("/api/blueprints/new-ubuntu", json=payload).status_code == 409


def test_api_host_resize_requires_exact_confirmation(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(labd_app, "load_config", lambda: load_config(workspace))
    operation = Mock(
        return_value={
            "name": "host",
            "state": "shut off",
            "disk_gib": 40,
            "memory_gib": 16,
            "max_memory_gib": 16,
            "volume": "/pool/host.qcow2",
        }
    )
    monkeypatch.setattr(labd_app.host_resize, "resize", operation)
    client = TestClient(labd_app.app)
    client.auth = ("lab", labd_app.get_password())
    payload = {
        "revision": editor.definitions()["revision"],
        "confirmation": "yes",
        "memory_gib": 16,
        "disk_gib": 40,
    }
    assert client.post("/api/host/resize", json=payload).status_code == 400
    operation.assert_not_called()
    payload["confirmation"] = "resize host"
    assert client.post("/api/host/resize", json=payload).status_code == 200
    operation.assert_called_once_with(16, 40, payload["revision"])


def test_host_shutdown_refuses_running_package_updates(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(labd_app, "load_config", lambda: load_config(workspace))
    monkeypatch.setattr(labd_app.host, "assert_managed", Mock())
    operation = Mock()
    monkeypatch.setattr(labd_app.host_resize, "_virsh", operation)
    monkeypatch.setattr(labd_app, "PATCH_JOBS", {"first": {"state": "running"}})
    client = TestClient(labd_app.app)
    response = client.post(
        "/api/host/shutdown",
        auth=("lab", labd_app.get_password()),
        json={"confirmation": "shutdown host"},
    )
    assert response.status_code == 409
    assert "package updates" in response.json()["detail"]
    operation.assert_not_called()

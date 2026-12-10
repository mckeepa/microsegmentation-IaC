"""Declarative VM lifecycle: reconcile lab.yaml onto KubeVirt (FR-2).

Each VM definition references a blueprint (blueprints/<name>/) that owns
everything OS-specific: pinned image URL, cloud-init template, default user.
Reconciliation builds Namespace + VirtualMachine manifests and applies them
through the cluster's kubectl over audit-logged SSH. VM run state is
declarative via runStrategy; deletion always requires explicit confirmation.
"""

import base64
import json
from dataclasses import dataclass
from typing import Any

import typer
import yaml

from lab.cluster import Cluster
from lab.config import REPO_ROOT, VMDef, kubectl_command
from lab.host import ProvisionError, ensure_keypair

BLUEPRINTS_DIR = REPO_ROOT / "blueprints"
MANAGED_LABEL = "lab.local/managed-by"
MANAGED_VALUE = "microsegmentation-iac-v2"
KUBECTL = kubectl_command()


@dataclass(frozen=True)
class Blueprint:
    name: str
    image_url: str
    image_sha256: str
    os: str
    user: str
    user_data_template: str


def load_blueprint(name: str) -> Blueprint:
    folder = BLUEPRINTS_DIR / name
    spec_path = folder / "blueprint.yaml"
    template_path = folder / "user-data.yaml"
    if not spec_path.is_file() or not template_path.is_file():
        available = sorted(p.name for p in BLUEPRINTS_DIR.iterdir() if p.is_dir())
        raise ProvisionError(f"unknown blueprint {name!r}; available: {available}")
    spec = yaml.safe_load(spec_path.read_text())
    return Blueprint(
        name=name,
        image_url=str(spec["image_url"]),
        image_sha256=str(spec["image_sha256"]),
        os=str(spec["os"]),
        user=str(spec["user"]),
        user_data_template=template_path.read_text(),
    )


def render_guest_user_data(blueprint: Blueprint, hostname: str, public_key: str) -> str:
    return blueprint.user_data_template.format(
        hostname=hostname, user=blueprint.user, ssh_public_key=public_key
    )


def namespace_manifest(segment: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": segment,
            "labels": {MANAGED_LABEL: MANAGED_VALUE, "lab.local/segment": segment},
        },
    }


def vm_manifest(vm: VMDef, blueprint: Blueprint, user_data: str) -> dict[str, Any]:
    labels = {
        MANAGED_LABEL: MANAGED_VALUE,
        "lab.local/blueprint": blueprint.name,
        "lab.local/segment": vm.segment,
        "kubevirt.io/vm": vm.name,
    }
    return {
        "apiVersion": "kubevirt.io/v1",
        "kind": "VirtualMachine",
        "metadata": {"name": vm.name, "namespace": vm.segment, "labels": labels},
        "spec": {
            "runStrategy": "Always" if vm.run else "Halted",
            "dataVolumeTemplates": [
                {
                    "metadata": {"name": f"{vm.name}-root"},
                    "spec": {
                        "storage": {
                            "resources": {"requests": {"storage": f"{vm.size.disk_gib}Gi"}}
                        },
                        "source": {"http": {"url": blueprint.image_url}},
                    },
                }
            ],
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "domain": {
                        "cpu": {"cores": vm.size.vcpus},
                        "memory": {"guest": f"{vm.size.memory_gib}Gi"},
                        "devices": {
                            "disks": [
                                {"name": "root", "disk": {"bus": "virtio"}},
                                {"name": "cloudinit", "disk": {"bus": "virtio"}},
                            ],
                            "interfaces": [
                                {
                                    "name": "default",
                                    "masquerade": {},
                                    "ports": [{"port": port} for port in vm.ports],
                                }
                            ],
                        },
                    },
                    "networks": [{"name": "default", "pod": {}}],
                    "volumes": [
                        {"name": "root", "dataVolume": {"name": f"{vm.name}-root"}},
                        {
                            "name": "cloudinit",
                            "cloudInitNoCloud": {
                                "secretRef": {"name": cloud_init_secret_name(vm.name)}
                            },
                        },
                    ],
                },
            },
        },
    }


def cloud_init_secret_name(vm_name: str) -> str:
    return f"{vm_name}-cloud-init"


def cloud_init_secret_manifest(vm: VMDef, user_data: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": cloud_init_secret_name(vm.name),
            "namespace": vm.segment,
            "labels": {
                MANAGED_LABEL: MANAGED_VALUE,
                "lab.local/segment": vm.segment,
            },
        },
        "type": "Opaque",
        "data": {"userdata": base64.b64encode(user_data.encode()).decode("ascii")},
    }


def _apply(cluster: Cluster, manifests: list[dict[str, Any]], description: str) -> str:
    document = yaml.safe_dump_all(manifests, sort_keys=False)
    result = cluster.rsh(f"{KUBECTL} apply -f -", description, input_text=document)
    return str(result.stdout).strip()


def apply_vms(cluster: Cluster, vms: tuple[VMDef, ...]) -> None:
    """Reconcile all lab.yaml VM definitions onto the cluster (FR-2.2)."""
    if not vms:
        typer.echo("No VMs defined in lab.yaml.")
        return
    cluster.wait_for_kubevirt_api()
    manifests = [namespace_manifest(segment) for segment in sorted({vm.segment for vm in vms})]
    for vm in vms:
        blueprint = load_blueprint(vm.blueprint)
        _, public_key = ensure_keypair(vm.name)
        user_data = render_guest_user_data(blueprint, vm.name, public_key)
        manifests.append(cloud_init_secret_manifest(vm, user_data))
        manifests.append(vm_manifest(vm, blueprint, user_data))
    output = _apply(cluster, manifests, f"apply {len(vms)} VM definitions")
    typer.echo(output)
    typer.echo(
        "Applied. First-time image imports run in the cluster for a few minutes; "
        "watch with `lab vm list`."
    )


def apply_vm(cluster: Cluster, vm: VMDef) -> None:
    """Apply one definition without taking over unrelated namespaces or VMs."""
    namespace_result = cluster.rsh(
        f"{KUBECTL} get namespace {vm.segment} --ignore-not-found -o json",
        f"inspect namespace for {vm.name}",
    )
    if namespace_result.stdout.strip():
        namespace = json.loads(namespace_result.stdout)
        if namespace.get("metadata", {}).get("labels", {}).get(MANAGED_LABEL) != MANAGED_VALUE:
            raise ProvisionError(f"namespace {vm.segment} is not managed by this project")
    result = cluster.rsh(f"{KUBECTL} get vm -A -o json", f"inspect existing VM {vm.name}")
    blueprint = load_blueprint(vm.blueprint)
    desired = vm_manifest(vm, blueprint, "")
    for existing in json.loads(result.stdout)["items"]:
        metadata = existing["metadata"]
        if metadata["name"] != vm.name:
            continue
        if (
            metadata["namespace"] != vm.segment
            or metadata.get("labels", {}).get(MANAGED_LABEL) != MANAGED_VALUE
        ):
            raise ProvisionError(f"VM {vm.name} already exists outside its managed namespace")
        if metadata.get("labels", {}).get("lab.local/blueprint") != vm.blueprint:
            raise ProvisionError("changing the blueprint of an existing VM is not supported")
        current_dv = existing["spec"].get("dataVolumeTemplates", [])
        desired_dv = desired["spec"]["dataVolumeTemplates"]
        if (
            len(current_dv) != 1
            or (current_dv[0].get("spec", {}).get("source") != desired_dv[0]["spec"]["source"])
            or (
                current_dv[0].get("spec", {}).get("storage", {}).get("resources")
                != desired_dv[0]["spec"]["storage"]["resources"]
            )
        ):
            raise ProvisionError(
                "changing an existing VM image or disk size is not supported by this apply; "
                "its disk has not been changed"
            )
    apply_vms(cluster, (vm,))


def _get_managed_json(cluster: Cluster, kind: str) -> list[dict[str, Any]]:
    result = cluster.rsh(
        f"{KUBECTL} get {kind} -A -l {MANAGED_LABEL}={MANAGED_VALUE} -o json",
        f"list managed {kind}",
        check=False,
    )
    if result.returncode != 0:
        return []
    items = json.loads(result.stdout).get("items", [])
    return list(items)


def blueprint_inventory_details(blueprint_name: str, rdp_enabled: bool) -> dict[str, str]:
    """Resolve display-only distro and desktop metadata for the switchboard."""
    try:
        blueprint = load_blueprint(blueprint_name)
        os_name = blueprint.os
    except ProvisionError:
        os_name = "Unknown"
    distro = {
        "ubuntu-24.04": "Ubuntu 24.04",
        "rocky-9": "Rocky 9",
        "rocky-10": "Rocky 10",
    }.get(os_name, os_name)
    return {
        "distro": distro,
        "os": os_name,
        "desktop": "Yes (RDP)" if rdp_enabled else "No",
    }


def vm_inventory(cluster: Cluster, configured: tuple[VMDef, ...]) -> list[dict[str, Any]]:
    """Return switchboard/CLI inventory as structured data."""
    managed = _get_managed_json(cluster, "vm")
    instances = {
        (item["metadata"]["namespace"], item["metadata"]["name"]): item
        for item in _get_managed_json(cluster, "vmi")
    }
    dv_result = cluster.rsh(
        f"{KUBECTL} get datavolume -A -o json",
        "list VM data volumes",
        check=False,
    )
    data_volumes = (
        {
            (item["metadata"]["namespace"], item["metadata"]["name"]): item
            for item in json.loads(dv_result.stdout).get("items", [])
        }
        if dv_result.returncode == 0
        else {}
    )
    rdp_config = {vm.name: vm.rdp for vm in configured if vm.rdp is not None}
    inventory: list[dict[str, Any]] = []

    for vm in managed:
        meta = vm["metadata"]
        name = str(meta["name"])
        namespace = str(meta["namespace"])
        key = (namespace, name)
        vmi = instances.get(key, {})
        dv = data_volumes.get((namespace, f"{name}-root"), {})
        interfaces = vmi.get("status", {}).get("interfaces", [])
        ip = interfaces[0].get("ipAddress", "") if interfaces else ""
        readiness = next(
            (
                str(condition["status"])
                for condition in vm.get("status", {}).get("conditions", [])
                if condition["type"] == "Ready"
            ),
            "False",
        )
        ports = vm["spec"]["template"]["spec"]["domain"]["devices"]["interfaces"][0].get(
            "ports", []
        )
        domain = vm["spec"]["template"]["spec"]["domain"]
        dv_template = vm["spec"].get("dataVolumeTemplates", [{}])[0]
        disk_request = (
            dv_template.get("spec", {})
            .get("storage", {})
            .get("resources", {})
            .get("requests", {})
            .get("storage", "")
        )
        dv_status = dv.get("status", {})
        progress = dv_status.get("progress")
        blueprint_name = str(meta.get("labels", {}).get("lab.local/blueprint", "?"))
        details = blueprint_inventory_details(blueprint_name, rdp_enabled=name in rdp_config)
        inventory.append(
            {
                "name": name,
                "segment": namespace,
                "blueprint": blueprint_name,
                "distro": details["distro"],
                "os": details["os"],
                "desktop": details["desktop"],
                "status": vm.get("status", {}).get("printableStatus", "Unknown"),
                "instance_status": vmi.get("status", {}).get("phase", "Stopped"),
                "ready": readiness == "True",
                "ip": ip,
                "ports": [int(port["port"]) for port in ports],
                "rdp": name in rdp_config,
                "rdp_user": rdp_config[name].user if name in rdp_config else "",
                "vcpus": domain["cpu"]["cores"],
                "memory_gib": domain["memory"]["guest"],
                "disk": disk_request,
                "labels": meta.get("labels", {}),
                "import_phase": dv_status.get("phase", "Unknown"),
                "import_progress": progress,
            }
        )
    return sorted(inventory, key=lambda item: str(item["name"]))


def list_vms(cluster: Cluster) -> None:
    """Show status, IP, sizing, ports, and access for every managed VM (FR-2.4)."""
    from lab.config import load_config

    inventory = vm_inventory(cluster, load_config().vms)
    if not inventory:
        typer.echo("No managed VMs found. Define them in lab.yaml and run `uv run lab vm apply`.")
        return
    header = (
        f"{'NAME':<12} {'SEGMENT':<8} {'BLUEPRINT':<14} {'STATUS':<14} "
        f"{'READY':<6} {'IP':<15} PORTS"
    )
    typer.echo(header)
    for vm in inventory:
        typer.echo(
            f"{vm['name']:<12} {vm['segment']:<8} "
            f"{vm['blueprint']:<14} "
            f"{vm['status']:<14} "
            f"{str(vm['ready']):<6} {vm['ip']:<15} "
            f"{','.join(str(port) for port in vm['ports'])}"
        )


def _managed_vm_namespace(cluster: Cluster, name: str) -> str:
    """Resolve a managed VM's namespace; refuse unmanaged VMs (FR-1.5)."""
    for vm in _get_managed_json(cluster, "vm"):
        if vm["metadata"]["name"] == name:
            return str(vm["metadata"]["namespace"])
    raise ProvisionError(f"no managed VM named {name!r}; see `lab vm list`")


def set_run_strategy(cluster: Cluster, name: str, strategy: str) -> None:
    namespace = _managed_vm_namespace(cluster, name)
    patch = json.dumps({"spec": {"runStrategy": strategy}})
    cluster.rsh(
        f"{KUBECTL} patch vm {name} -n {namespace} --type=merge -p '{patch}'",
        f"set {name} runStrategy={strategy}",
    )
    typer.echo(f"{name}: runStrategy={strategy} (note: `lab vm apply` resets this to lab.yaml).")


def restart_vm(cluster: Cluster, name: str) -> None:
    namespace = _managed_vm_namespace(cluster, name)
    cluster.rsh(
        f"{KUBECTL} delete vmi {name} -n {namespace} --ignore-not-found",
        f"restart {name} by deleting its instance",
        timeout=120,
    )
    typer.echo(f"{name}: instance deleted; KubeVirt recreates it if runStrategy is Always.")


def delete_vm(cluster: Cluster, name: str) -> None:
    """Delete a managed VM and its disks after explicit confirmation (FR-2.2)."""
    namespace = _managed_vm_namespace(cluster, name)
    confirmation = typer.prompt(
        f"This permanently deletes {name} and its disk. Type 'delete {name}' to continue"
    )
    if confirmation != f"delete {name}":
        typer.echo("Confirmation did not match; nothing deleted.")
        raise typer.Exit(1)
    cluster.rsh(f"{KUBECTL} delete vm {name} -n {namespace}", f"delete VM {name}", timeout=120)
    typer.echo(f"{name} deleted. Remove it from lab.yaml or the next apply recreates it.")

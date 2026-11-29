"""Load and validate lab.yaml, and resolve the gitignored state/ paths."""

import os
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
LAB_YAML = REPO_ROOT / "lab.yaml"
LAB_UI_YAML = REPO_ROOT / "lab-ui.yaml"
LABD_YAML = REPO_ROOT / "labd.yaml"


class ConfigError(Exception):
    """lab.yaml is missing, malformed, or fails validation."""


def state_dir() -> Path:
    override = os.environ.get("LAB_STATE_DIR")
    if override:
        return Path(override)
    labd = load_labd_config()
    return Path(labd.state_dir)


def secrets_dir() -> Path:
    path = state_dir() / "secrets"
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def cache_dir() -> Path:
    path = state_dir() / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def logs_dir() -> Path:
    path = state_dir() / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass(frozen=True)
class Size:
    vcpus: int
    memory_gib: int
    disk_gib: int


@dataclass(frozen=True)
class OuterVM:
    name: str
    os: str
    vcpus: int
    memory_gib: int
    disk_gib: int
    network: str
    user: str

    @property
    def managed_title(self) -> str:
        """Ownership marker stored as the libvirt domain title (FR-1.5)."""
        return f"microsegmentation-iac-v2-{self.name}"


@dataclass(frozen=True)
class RDPConfig:
    local_port: int
    user: str


@dataclass(frozen=True)
class VMDef:
    name: str
    blueprint: str
    size: Size
    segment: str
    ports: tuple[int, ...]
    run: bool
    rdp: RDPConfig | None = None


@dataclass(frozen=True)
class LabConfig:
    outer_vm: OuterVM
    vms: tuple[VMDef, ...]


@dataclass(frozen=True)
class UIConfig:
    host: str
    port: int
    labd_url: str
    username: str
    password_file: str
    labd_username: str = ""
    labd_password_file: str = ""
    labd_token: str = ""
    labd_ca_cert: str = ""
    labd_verify_tls: bool = True


@dataclass(frozen=True)
class LabDConfig:
    host: str
    port: int
    username: str
    password_file: str = ""
    token: str = ""
    lab_yaml: str = ""
    state_dir: str = ""
    kubernetes: "KubernetesConfig | None" = None
    outer_ssh: "OuterSSHConfig | None" = None


@dataclass(frozen=True)
class KubernetesConfig:
    kubeconfig: str
    context: str = ""
    kubectl: str = "kubectl"
    transport: str = "ssh"


@dataclass(frozen=True)
class OuterSSHConfig:
    host: str = ""
    user: str = ""
    key: str = ""
    known_hosts: str = ""


def _absolute_from_repo(value: str) -> str:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = REPO_ROOT / candidate
    return str(candidate)


def _read_config_mapping(path: Path, name: str) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(f"{name} config not found: {path}")
    loaded = yaml.safe_load(path.read_text())
    if not isinstance(loaded, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return cast(dict[str, Any], loaded)


def _required(value: dict[str, Any], key: str, context: str) -> Any:
    if key not in value:
        raise ConfigError(f"{context}: missing required key '{key}'")
    return value[key]


def load_ui_config(path: Path | None = None) -> UIConfig:
    config_path = path or Path(os.environ.get("LAB_UI_CONFIG", LAB_UI_YAML))
    raw = _read_config_mapping(config_path, "UI")
    port = int(_required(raw, "port", str(config_path)))
    if not 1 <= port <= 65535:
        raise ConfigError(f"{config_path}: port must be between 1 and 65535")
    ca_cert = str(raw.get("labd_ca_cert", ""))
    password_file = str(_required(raw, "password_file", str(config_path)))
    return UIConfig(
        host=str(_required(raw, "host", str(config_path))),
        port=port,
        labd_url=str(_required(raw, "labd_url", str(config_path))),
        username=str(_required(raw, "username", str(config_path))),
        password_file=_absolute_from_repo(password_file),
        labd_token=str(raw.get("labd_token", "")),
        labd_username=str(raw.get("labd_username", "")),
        labd_password_file=_absolute_from_repo(str(raw["labd_password_file"]))
        if raw.get("labd_password_file")
        else "",
        labd_ca_cert=_absolute_from_repo(ca_cert) if ca_cert else "",
        labd_verify_tls=bool(raw.get("labd_verify_tls", True)),
    )


def load_labd_config(path: Path | None = None) -> LabDConfig:
    config_path = path or Path(os.environ.get("LABD_CONFIG", LABD_YAML))
    raw = _read_config_mapping(config_path, "labd")
    port = int(_required(raw, "port", str(config_path)))
    if not 1 <= port <= 65535:
        raise ConfigError(f"{config_path}: port must be between 1 and 65535")

    k8s_value = raw.get("kubernetes")
    ssh_value = raw.get("outer_ssh")
    if not isinstance(k8s_value, dict) or not isinstance(ssh_value, dict):
        raise ConfigError(f"{config_path}: kubernetes and outer_ssh must be mappings")
    k8s = cast(dict[str, Any], k8s_value)
    ssh = cast(dict[str, Any], ssh_value)
    transport = str(_required(k8s, "transport", "kubernetes"))
    if transport not in {"ssh", "kubeconfig"}:
        raise ConfigError(f"{config_path}: kubernetes.transport must be 'ssh' or 'kubeconfig'")
    kubeconfig = str(_required(k8s, "kubeconfig", "kubernetes"))
    kubernetes = KubernetesConfig(
        kubeconfig=_absolute_from_repo(kubeconfig),
        context=str(k8s.get("context", "")),
        kubectl=str(_required(k8s, "kubectl", "kubernetes")),
        transport=transport,
    )
    outer_ssh = OuterSSHConfig(
        host=str(ssh.get("host", "")),
        user=str(ssh.get("user", "")),
        key=_absolute_from_repo(str(ssh["key"])) if ssh.get("key") else "",
        known_hosts=_absolute_from_repo(str(ssh["known_hosts"])) if ssh.get("known_hosts") else "",
    )
    return LabDConfig(
        host=str(_required(raw, "host", str(config_path))),
        port=port,
        username=str(_required(raw, "username", str(config_path))),
        password_file=_absolute_from_repo(str(_required(raw, "password_file", str(config_path)))),
        token=str(raw.get("token", "")),
        lab_yaml=_absolute_from_repo(str(_required(raw, "lab_yaml", str(config_path)))),
        state_dir=_absolute_from_repo(str(_required(raw, "state_dir", str(config_path)))),
        kubernetes=kubernetes,
        outer_ssh=outer_ssh,
    )


def kubectl_command(kubernetes: KubernetesConfig | None = None) -> str:
    config = kubernetes
    if config is None:
        labd = load_labd_config()
        if labd.kubernetes is None:
            raise ConfigError("labd Kubernetes configuration is missing")
        config = labd.kubernetes
    if config.transport == "ssh":
        return "sudo k3s kubectl"
    parts = [shlex.quote(config.kubectl), "--kubeconfig", shlex.quote(config.kubeconfig)]
    if config.context:
        parts.extend(["--context", shlex.quote(config.context)])
    return " ".join(parts)


def _require(mapping: dict[str, Any], key: str, context: str) -> Any:
    if key not in mapping:
        raise ConfigError(f"{context}: missing required key '{key}'")
    return mapping[key]


def _positive_int(value: Any, key: str, context: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"{context}: '{key}' must be a positive integer, got {value!r}")
    return value


def load_config(path: Path | None = None) -> LabConfig:
    if path is None:
        labd = load_labd_config()
        path = Path(labd.lab_yaml)
    if not path.is_file():
        raise ConfigError(f"lab definition not found: {path}")
    raw = yaml.safe_load(path.read_text())
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")

    outer_raw = _require(raw, "outer_vm", str(path))
    if not isinstance(outer_raw, dict):
        raise ConfigError("outer_vm: must be a mapping")
    outer = OuterVM(
        name=str(_require(outer_raw, "name", "outer_vm")),
        os=str(outer_raw.get("os", "ubuntu-24.04")),
        vcpus=_positive_int(_require(outer_raw, "vcpus", "outer_vm"), "vcpus", "outer_vm"),
        memory_gib=_positive_int(
            _require(outer_raw, "memory_gib", "outer_vm"), "memory_gib", "outer_vm"
        ),
        disk_gib=_positive_int(_require(outer_raw, "disk_gib", "outer_vm"), "disk_gib", "outer_vm"),
        network=str(outer_raw.get("network", "default")),
        user=str(outer_raw.get("user", "labadmin")),
    )

    vms: list[VMDef] = []
    for entry in raw.get("vms") or []:
        if not isinstance(entry, dict):
            raise ConfigError("vms: each entry must be a mapping")
        name = str(_require(entry, "name", "vms"))
        context = f"vms[{name}]"
        size_raw = _require(entry, "size", context)
        size = Size(
            vcpus=_positive_int(_require(size_raw, "vcpus", context), "vcpus", context),
            memory_gib=_positive_int(
                _require(size_raw, "memory_gib", context), "memory_gib", context
            ),
            disk_gib=_positive_int(_require(size_raw, "disk_gib", context), "disk_gib", context),
        )
        rdp_raw = entry.get("rdp")
        rdp = None
        if rdp_raw is not None:
            if not isinstance(rdp_raw, dict):
                raise ConfigError(f"{context}: 'rdp' must be a mapping")
            port = _positive_int(_require(rdp_raw, "local_port", context), "local_port", context)
            if not 1024 <= port <= 65535:
                raise ConfigError(f"{context}: RDP local_port must be between 1024 and 65535")
            user = _require(rdp_raw, "user", context)
            if (
                not isinstance(user, str)
                or not user
                or not user.isascii()
                or not all(c.isalnum() or c in "_-" for c in user)
            ):
                raise ConfigError(f"{context}: RDP user must be a valid account name")
            if 22 not in entry.get("ports", []):
                raise ConfigError(f"{context}: RDP requires SSH port 22")
            rdp = RDPConfig(local_port=port, user=user)
        vms.append(
            VMDef(
                name=name,
                blueprint=str(_require(entry, "blueprint", context)),
                size=size,
                segment=str(_require(entry, "segment", context)),
                ports=tuple(int(p) for p in entry.get("ports", [])),
                run=bool(entry.get("run", False)),
                rdp=rdp,
            )
        )

    names = [vm.name for vm in vms] + [outer.name]
    duplicates = {n for n in names if names.count(n) > 1}
    if duplicates:
        raise ConfigError(f"duplicate VM names: {sorted(duplicates)}")

    ports = [vm.rdp.local_port for vm in vms if vm.rdp is not None]
    if len(set(ports)) != len(ports):
        raise ConfigError("RDP local ports must be unique")

    return LabConfig(outer_vm=outer, vms=tuple(vms))

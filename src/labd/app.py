"""Lab control-plane API (FR-5, deployable labd application)."""

import logging
import os
import secrets
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hmac import compare_digest
from pathlib import Path
from threading import Lock
from typing import Annotated

import uvicorn
import yaml
from fastapi import Depends, FastAPI, Form, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field
from ruamel.yaml.error import YAMLError as RoundTripError
from starlette.requests import Request

from lab import cluster as cluster_module
from lab import editor, host, host_resize, vms
from lab.access import (
    fix_desktop_rdp,
    install_xfce_rdp_fallback,
    open_rdp_tunnel,
    patch_vm,
    restart_desktop_rdp_services,
    set_desktop_password_noninteractive,
    set_desktop_session,
    terminate_desktop_sessions,
)
from lab.cluster import Cluster
from lab.config import ConfigError, LabConfig, VMDef, load_config, load_labd_config, secrets_dir
from lab.host import ProvisionError, discover_ip, domain_exists, domain_state
from lab.run import CommandError

BASIC_OPTIONAL = HTTPBasic(auto_error=False)
LABD = load_labd_config()
API_USERNAME = LABD.username
PATCH_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="vm-patch")
PATCH_LOCK = Lock()
PATCH_JOBS: dict[str, dict[str, str]] = {}
LOGGER = logging.getLogger(__name__)


def get_password() -> str:
    state_override = os.environ.get("LAB_STATE_DIR")
    if state_override:
        path = Path(state_override) / "secrets" / "web_password"
    else:
        path = Path(LABD.password_file) if LABD.password_file else secrets_dir() / "web_password"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(secrets.token_urlsafe(32))
        path.chmod(0o600)
    return path.read_text().strip()


def require_auth(
    request: Request,
    credentials: HTTPBasicCredentials | None = Depends(BASIC_OPTIONAL),  # noqa: B008
) -> None:
    password = get_password()
    session = request.cookies.get("lab_session")
    authorization = request.headers.get("authorization", "")
    bearer_ok = bool(
        LABD.token
        and authorization.startswith("Bearer ")
        and compare_digest(authorization.removeprefix("Bearer "), LABD.token)
    )
    basic_ok = bool(
        credentials
        and credentials.username == API_USERNAME
        and compare_digest(credentials.password, password)
    )
    cookie_ok = bool(session and compare_digest(session, password))
    if not bearer_ok and not basic_ok and not cookie_ok:
        raise HTTPException(401, "Invalid credentials")


def cluster_and_config() -> tuple[LabConfig, Cluster]:
    lab_config = load_config()
    outer_config = LABD.outer_ssh
    ip = (outer_config.host if outer_config is not None else "") or discover_ip(
        lab_config.outer_vm.name
    )
    if not ip:
        raise HTTPException(503, "Outer VM has no DHCP lease")
    return lab_config, Cluster(lab_config.outer_vm, ip=ip)


api_app = FastAPI(title="Microsegmentation Lab Control Plane")


class EditorModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class BlueprintInput(EditorModel):
    name: str
    image_url: str
    image_sha256: str
    os: str
    user: str
    user_data_template: str
    revision: str | None = None


class SizeInput(EditorModel):
    vcpus: Annotated[int, Field(gt=0)]
    memory_gib: Annotated[int, Field(gt=0)]
    disk_gib: Annotated[int, Field(gt=0)]


class RDPInput(EditorModel):
    local_port: Annotated[int, Field(ge=1024, le=65535)]
    user: str


class VMInput(EditorModel):
    name: str
    blueprint: str
    segment: str
    size: SizeInput
    ports: list[int]
    run: bool
    rdp: RDPInput | None = None
    revision: str
    original_name: str | None = None


class ApplyInput(EditorModel):
    revision: str
    confirmation: str


class HostResizeInput(ApplyInput):
    memory_gib: Annotated[int, Field(gt=0)]
    disk_gib: Annotated[int, Field(gt=0)]


class ConfirmInput(EditorModel):
    confirmation: str


@contextmanager
def editor_errors() -> Iterator[None]:
    try:
        yield
    except editor.EditConflict as error:
        raise HTTPException(409, str(error)) from error
    except (ConfigError, ProvisionError) as error:
        raise HTTPException(400, str(error)) from error
    except (yaml.YAMLError, RoundTripError) as error:
        raise HTTPException(400, f"Invalid YAML configuration: {error}") from error
    except CommandError as error:
        raise HTTPException(502, str(error)) from error
    except OSError as error:
        LOGGER.exception("Configuration operation failed")
        raise HTTPException(500, f"Configuration operation failed: {error}") from error


@api_app.get("/blueprints")
def list_blueprints(authenticated: None = Depends(require_auth)) -> list[dict[str, object]]:
    with editor_errors():
        return [editor.blueprint(name) for name in editor.blueprint_names()]


@api_app.put("/blueprints/{name}")
def put_blueprint(
    name: str, data: BlueprintInput, authenticated: None = Depends(require_auth)
) -> dict[str, object]:
    if name != data.name:
        raise HTTPException(400, "blueprint name does not match URL")
    with editor_errors():
        return editor.save_blueprint(data.model_dump(exclude={"revision"}), data.revision)


@api_app.get("/definitions")
def get_definitions(authenticated: None = Depends(require_auth)) -> dict[str, object]:
    with editor_errors():
        return editor.definitions()


@api_app.put("/definitions/vms/{name}")
def put_vm_definition(
    name: str, data: VMInput, authenticated: None = Depends(require_auth)
) -> dict[str, object]:
    if name != data.name:
        raise HTTPException(400, "VM name does not match URL")
    with editor_errors():
        return editor.save_vm(
            data.model_dump(exclude={"revision", "original_name"}),
            data.revision,
            data.original_name,
        )


@api_app.post("/definitions/vms/{name}/apply")
def apply_vm_definition(
    name: str, data: ApplyInput, authenticated: None = Depends(require_auth)
) -> dict[str, str]:
    if data.confirmation != f"apply {name}":
        raise HTTPException(400, f"Confirmation must be 'apply {name}'")
    with editor_errors(), editor.LOCK:
        if editor.definitions()["revision"] != data.revision:
            raise editor.EditConflict("lab definition changed; reload before applying")
        with PATCH_LOCK:
            if PATCH_JOBS.get(name, {}).get("state") == "running":
                raise editor.EditConflict(f"{name}: wait for the package update to finish")
        config, cluster = cluster_and_config()
        vm = next((item for item in config.vms if item.name == name), None)
        if vm is None:
            raise HTTPException(404, f"Unknown VM: {name}")
        vms.apply_vm(cluster, vm)
    return {"message": f"{name}: definition applied. Running VMs may need a restart."}


@api_app.get("/host/resources")
def host_resources(authenticated: None = Depends(require_auth)) -> host_resize.HostResources:
    with editor_errors():
        return host_resize.inspect(load_config().outer_vm)


@api_app.post("/host/resize")
def resize_host(
    data: HostResizeInput, authenticated: None = Depends(require_auth)
) -> host_resize.HostResources:
    vm = load_config().outer_vm
    if data.confirmation != f"resize {vm.name}":
        raise HTTPException(400, f"Confirmation must be 'resize {vm.name}'")
    with editor_errors():
        return host_resize.resize(data.memory_gib, data.disk_gib, data.revision)


@api_app.post("/host/{action}")
def host_action(
    action: str, data: ConfirmInput, authenticated: None = Depends(require_auth)
) -> dict[str, str]:
    vm = load_config().outer_vm
    if action not in {"shutdown", "start", "expand-filesystem"}:
        raise HTTPException(404, "Unknown host action")
    if data.confirmation != f"{action} {vm.name}":
        raise HTTPException(400, f"Confirmation must be '{action} {vm.name}'")
    with editor_errors(), editor.LOCK:
        host.assert_managed(vm)
        if action == "shutdown":
            with PATCH_LOCK:
                if any(job["state"] == "running" for job in PATCH_JOBS.values()):
                    raise editor.EditConflict("wait for guest package updates before host shutdown")
            if host.domain_state(vm.name) != "running":
                raise ProvisionError("hosting VM is not running")
            host_resize._virsh(["shutdown", vm.name], f"request shutdown of {vm.name}")
            return {
                "message": "Shutdown requested. Wait until the host is shut off before resizing."
            }
        if action == "start":
            if host.domain_state(vm.name) != "shut off":
                raise ProvisionError("hosting VM must be shut off before starting")
            host_resize._virsh(["start", vm.name], f"start hosting VM {vm.name}")
            return {"message": "Hosting VM start requested. Wait for SSH and cluster recovery."}
        if host.domain_state(vm.name) != "running":
            raise ProvisionError("hosting VM must be running to expand its root filesystem")
        try:
            host_resize.grow_filesystem(Cluster(vm))
        except CommandError as error:
            raise ProvisionError(
                f"Filesystem expansion did not complete: {error}. Earlier steps may have "
                "succeeded; inspect the host and retry."
            ) from error
        return {"message": "Hosting VM root partition, LVM, and filesystem expansion completed."}


@api_app.get("/health")
def api_health(authenticated: None = Depends(require_auth)) -> dict[str, object]:
    lab_config = load_config()
    vm = lab_config.outer_vm
    outer_config = LABD.outer_ssh
    ip = (outer_config.host if outer_config is not None else "") or discover_ip(vm.name)
    outer_info = {
        "name": vm.name,
        "exists": domain_exists(vm.name),
        "state": domain_state(vm.name) if domain_exists(vm.name) else "missing",
        "ip": ip,
    }
    if not ip:
        return {"outer": outer_info, "cluster": [], "ssh": False}
    cluster = Cluster(vm, ip=ip)
    ssh_ok = cluster._check("true", "probe outer VM SSH")
    if not ssh_ok:
        return {"outer": outer_info, "cluster": [], "ssh": False}
    return {
        "outer": outer_info,
        "cluster": cluster_module.cluster_health(cluster),
        "ssh": True,
    }


@api_app.get("/vms")
def api_vms(authenticated: None = Depends(require_auth)) -> list[dict[str, object]]:
    lab_config, cluster = cluster_and_config()
    return vms.vm_inventory(cluster, lab_config.vms)


@api_app.post("/vms/{name}/start")
def start_vm(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    _, cluster = cluster_and_config()
    vms.set_run_strategy(cluster, name, "Always")
    return {"name": name, "action": "start requested"}


@api_app.post("/vms/{name}/stop")
def stop_vm(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    _, cluster = cluster_and_config()
    vms.set_run_strategy(cluster, name, "Halted")
    return {"name": name, "action": "stop requested"}


@api_app.post("/vms/{name}/restart")
def restart_vm(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    _, cluster = cluster_and_config()
    vms.restart_vm(cluster, name)
    return {"name": name, "action": "restart requested"}


def _patch_guest(name: str, cluster: Cluster, vm: VMDef) -> None:
    try:
        result = patch_vm(cluster, vm)
        if result == 0:
            job = {
                "state": "succeeded",
                "message": f"{name}: updates completed; no reboot requested.",
            }
        else:
            job = {
                "state": "failed",
                "message": f"{name}: update failed (exit {result}); check labd output.",
            }
    except (ProvisionError, CommandError) as error:
        job = {"state": "failed", "message": f"{name}: update failed: {error}"}
    except Exception:
        LOGGER.exception("Unexpected update failure for VM %s", name)
        job = {"state": "failed", "message": f"{name}: update failed; check labd output."}
    with PATCH_LOCK:
        PATCH_JOBS[name] = job


@api_app.post("/vms/{name}/patch", status_code=202)
def patch_guest(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    lab_config, cluster = cluster_and_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    with editor.LOCK, PATCH_LOCK:
        if PATCH_JOBS.get(name, {}).get("state") == "running":
            raise HTTPException(409, f"{name}: an update is already running")
        PATCH_JOBS[name] = {"state": "running", "message": f"{name}: updating packages."}
        PATCH_EXECUTOR.submit(_patch_guest, name, cluster, vm)
    return {"name": name, "state": "running", "message": f"{name}: update started."}


@api_app.get("/vms/{name}/patch")
def patch_guest_status(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    with PATCH_LOCK:
        job = PATCH_JOBS.get(name)
        if job is None:
            raise HTTPException(404, f"No update job for {name}")
        return {"name": name, **job}


@api_app.post("/vms/{name}/rdp")
def open_vm_rdp(
    name: str,
    size_mode: str = Form("fixed"),
    size: str = Form("1280x800"),
    authenticated: None = Depends(require_auth),
) -> dict[str, str]:
    lab_config, cluster = cluster_and_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    endpoint = f"127.0.0.1:{vm.rdp.local_port}"
    command = rdp_command(endpoint, vm.rdp.user, size_mode=size_mode, size=size)
    try:
        inventory = vms.vm_inventory(cluster, lab_config.vms)
        selected = next(
            (item for item in inventory if item["name"] == name and item["segment"] == vm.segment),
            None,
        )
        if selected is None or selected["instance_status"] != "Running" or not selected["ip"]:
            raise HTTPException(409, f"{name} is not running with an IP")
        open_rdp_tunnel(cluster, vm, str(selected["ip"]))
    except ProvisionError as error:
        raise HTTPException(503, str(error), headers={"Retry-After": "5"}) from error
    except CommandError as error:
        raise HTTPException(502, str(error)) from error
    return {"endpoint": endpoint, "user": vm.rdp.user, "command": command}


def rdp_command(
    endpoint: str,
    user: str,
    size_mode: str = "fixed",
    size: str = "1280x800",
) -> str:
    base = f"xfreerdp3 /v:{endpoint} /u:{user} /d: /cert:tofu /bpp:32"
    if size_mode == "resizable":
        return f"{base} /dynamic-resolution /smart-sizing"
    if size_mode == "smart":
        return f"{base} /smart-sizing:{size}"
    if size_mode != "fixed":
        raise HTTPException(400, "size_mode must be fixed, resizable or smart")
    if not size or "x" not in size:
        raise HTTPException(400, "fixed size must use WIDTHxHEIGHT")
    width, height = size.lower().split("x", 1)
    if not width.isdigit() or not height.isdigit():
        raise HTTPException(400, "fixed size must use WIDTHxHEIGHT")
    return f"{base} /size:{width}x{height}"


@api_app.get("/vms/{name}/ssh")
def ssh_command(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    lab_config, cluster = cluster_and_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    inventory = vms.vm_inventory(cluster, lab_config.vms)
    selected = next((item for item in inventory if item["name"] == name), None)
    if selected is None or not selected["ip"]:
        raise HTTPException(409, f"{name} is not running with an IP")
    del vm
    return {"command": f"uv run lab ssh {name}"}


@api_app.get("/account")
def account(authenticated: None = Depends(require_auth)) -> dict[str, str]:
    return {"username": API_USERNAME}


@api_app.post("/account/password")
def reset_password(
    password: str = Form(),
    authenticated: None = Depends(require_auth),
) -> dict[str, str]:
    if len(password) < 12:
        raise HTTPException(400, "Password must be at least 12 characters")
    state_override = os.environ.get("LAB_STATE_DIR")
    if state_override:
        path = Path(state_override) / "secrets" / "web_password"
    else:
        path = Path(LABD.password_file) if LABD.password_file else secrets_dir() / "web_password"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(password)
    path.chmod(0o600)
    return {"username": API_USERNAME, "message": "Password reset. Sign in again."}


@api_app.post("/vms/{name}/password")
def reset_vm_password(
    name: str,
    password: str = Form(),
    authenticated: None = Depends(require_auth),
) -> dict[str, str]:
    lab_config = load_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    if len(password) < 8:
        raise HTTPException(400, "VM password must be at least 8 characters")
    _, cluster = cluster_and_config()
    try:
        set_desktop_password_noninteractive(cluster, vm, password)
    except (ProvisionError, CommandError) as error:
        raise HTTPException(409, str(error)) from error
    return {
        "name": name,
        "username": vm.rdp.user,
        "message": f"RDP password reset for {vm.rdp.user}@{name}",
    }


@api_app.post("/vms/{name}/fix-rdp")
def fix_vm_rdp(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    lab_config = load_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    _, cluster = cluster_and_config()
    try:
        fix_desktop_rdp(cluster, vm)
    except (ProvisionError, CommandError) as error:
        raise HTTPException(409, str(error)) from error
    return {"name": name, "message": f"RDP troubleshooting fix applied to {name}"}


@api_app.post("/vms/{name}/restart-rdp")
def restart_vm_rdp(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    lab_config = load_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    _, cluster = cluster_and_config()
    try:
        restart_desktop_rdp_services(cluster, vm)
    except (ProvisionError, CommandError) as error:
        raise HTTPException(409, str(error)) from error
    return {"name": name, "message": f"RDP services restarted on {name}"}


@api_app.post("/vms/{name}/terminate-rdp")
def terminate_vm_rdp(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    lab_config = load_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    _, cluster = cluster_and_config()
    try:
        terminate_desktop_sessions(cluster, vm)
    except (ProvisionError, CommandError) as error:
        raise HTTPException(409, str(error)) from error
    return {"name": name, "message": f"Desktop RDP sessions ended for {name}"}


@api_app.post("/vms/{name}/install-xfce")
def install_vm_xfce(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    lab_config = load_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    _, cluster = cluster_and_config()
    try:
        install_xfce_rdp_fallback(cluster, vm)
    except (ProvisionError, CommandError) as error:
        raise HTTPException(409, str(error)) from error
    return {"name": name, "message": f"XFCE RDP fallback installed on {name}"}


@api_app.post("/vms/{name}/desktop")
def set_vm_desktop(
    name: str,
    desktop: str = Form(),
    authenticated: None = Depends(require_auth),
) -> dict[str, str]:
    lab_config = load_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    _, cluster = cluster_and_config()
    try:
        set_desktop_session(cluster, vm, desktop)
    except (ProvisionError, CommandError) as error:
        raise HTTPException(409, str(error)) from error
    return {"name": name, "desktop": desktop, "message": f"Desktop session set to {desktop}"}


@api_app.post("/fixes/rdp")
def fix_all_rdp(authenticated: None = Depends(require_auth)) -> dict[str, object]:
    lab_config = load_config()
    _, cluster = cluster_and_config()
    inventory = vms.vm_inventory(cluster, lab_config.vms)
    running = {
        str(item["name"])
        for item in inventory
        if item["rdp"] and (item["instance_status"] == "Running" or item["status"] == "Running")
    }
    fixed: list[str] = []
    failed: list[str] = []
    for vm in lab_config.vms:
        if vm.name not in running:
            continue
        try:
            fix_desktop_rdp(cluster, vm)
            fixed.append(vm.name)
        except (ProvisionError, CommandError) as error:
            failed.append(f"{vm.name}: {error}")
    return {"fixed": fixed, "failed": failed}


@api_app.post("/fixes/xfce")
def install_xfce_all(authenticated: None = Depends(require_auth)) -> dict[str, object]:
    lab_config = load_config()
    _, cluster = cluster_and_config()
    inventory = vms.vm_inventory(cluster, lab_config.vms)
    running = {
        str(item["name"])
        for item in inventory
        if item["rdp"] and (item["instance_status"] == "Running" or item["status"] == "Running")
    }
    fixed: list[str] = []
    failed: list[str] = []
    for vm in lab_config.vms:
        if vm.name not in running:
            continue
        try:
            install_xfce_rdp_fallback(cluster, vm)
            fixed.append(vm.name)
        except (ProvisionError, CommandError) as error:
            failed.append(f"{vm.name}: {error}")
    return {"fixed": fixed, "failed": failed}


app = FastAPI(title="Microsegmentation Lab Control Plane")
app.mount("/api", api_app)


def run_api() -> int:
    uvicorn.run(app, host=LABD.host, port=LABD.port, log_level="info")
    return 0

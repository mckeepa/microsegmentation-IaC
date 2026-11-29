"""Lab control-plane API (FR-5, component boundary for CLI/UI clients)."""

import secrets
from hmac import compare_digest

import uvicorn
from fastapi import Depends, FastAPI, Form, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from starlette.requests import Request

from lab import cluster as cluster_module
from lab import vms
from lab.access import (
    fix_desktop_rdp,
    install_xfce_rdp_fallback,
    open_rdp_tunnel,
    restart_desktop_rdp_services,
    set_desktop_password_noninteractive,
    terminate_desktop_sessions,
)
from lab.cluster import Cluster
from lab.config import LabConfig, load_config, secrets_dir
from lab.host import ProvisionError, discover_ip, domain_exists, domain_state
from lab.run import CommandError

BASIC_OPTIONAL = HTTPBasic(auto_error=False)
API_USERNAME = "lab"


def get_password() -> str:
    path = secrets_dir() / "web_password"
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
    basic_ok = bool(
        credentials
        and credentials.username == API_USERNAME
        and compare_digest(credentials.password, password)
    )
    cookie_ok = bool(session and compare_digest(session, password))
    if not basic_ok and not cookie_ok:
        raise HTTPException(401, "Invalid credentials")


def cluster_and_config() -> tuple[LabConfig, Cluster]:
    lab_config = load_config()
    ip = discover_ip(lab_config.outer_vm.name)
    if not ip:
        raise HTTPException(503, "Outer VM has no DHCP lease")
    return lab_config, Cluster(lab_config.outer_vm, ip=ip)


api_app = FastAPI(title="Microsegmentation Lab Control Plane")


@api_app.get("/health")
def api_health(authenticated: None = Depends(require_auth)) -> dict[str, object]:
    lab_config = load_config()
    vm = lab_config.outer_vm
    ip = discover_ip(vm.name)
    outer = {
        "name": vm.name,
        "exists": domain_exists(vm.name),
        "state": domain_state(vm.name) if domain_exists(vm.name) else "missing",
        "ip": ip,
    }
    if not ip:
        return {"outer": outer, "cluster": [], "ssh": False}
    cluster = Cluster(vm, ip=ip)
    ssh_ok = cluster._check("true", "probe outer VM SSH")
    if not ssh_ok:
        return {"outer": outer, "cluster": [], "ssh": False}
    return {
        "outer": outer,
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


@api_app.post("/vms/{name}/rdp")
def open_vm_rdp(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    lab_config, cluster = cluster_and_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    inventory = vms.vm_inventory(cluster, lab_config.vms)
    selected = next((item for item in inventory if item["name"] == name), None)
    if selected is None or not selected["ip"]:
        raise HTTPException(409, f"{name} is not running with an IP")
    open_rdp_tunnel(cluster, vm, str(selected["ip"]))
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    endpoint = f"127.0.0.1:{vm.rdp.local_port}"
    command = rdp_command(endpoint, vm.rdp.user)
    return {"endpoint": endpoint, "user": vm.rdp.user, "command": command}


def rdp_command(endpoint: str, user: str) -> str:
    return f"xfreerdp3 /v:{endpoint} /u:{user} /d: /cert:tofu /bpp:32"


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
    path = secrets_dir() / "web_password"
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


@api_app.post("/fixes/rdp")
def fix_all_rdp(authenticated: None = Depends(require_auth)) -> dict[str, object]:
    lab_config = load_config()
    _, cluster = cluster_and_config()
    inventory = vms.vm_inventory(cluster, lab_config.vms)
    running = {
        str(item["name"])
        for item in inventory
        if item["rdp"]
        and (item["instance_status"] == "Running" or item["status"] == "Running")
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
        if item["rdp"]
        and (item["instance_status"] == "Running" or item["status"] == "Running")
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


def run_api(host: str = "127.0.0.1", port: int = 8766) -> int:
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0

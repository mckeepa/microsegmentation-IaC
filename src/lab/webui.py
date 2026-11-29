"""Loopback switchboard UI for the lab (FR-5)."""

import base64
import secrets
from hmac import compare_digest

import uvicorn
from fastapi import Depends, FastAPI, Form, HTTPException, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from starlette.requests import Request

from lab import cluster as cluster_module
from lab import vms
from lab.cluster import Cluster
from lab.config import LabConfig, load_config, secrets_dir
from lab.host import ProvisionError, discover_ip, domain_exists, domain_state
from lab.run import CommandError

app = FastAPI(title="Microsegmentation Lab Switchboard")
BASIC_OPTIONAL = HTTPBasic(auto_error=False)
WEB_USERNAME = "lab"


def _web_password() -> str:
    path = secrets_dir() / "web_password"
    if not path.exists():
        path.write_text(secrets.token_urlsafe(32))
        path.chmod(0o600)
    return path.read_text().strip()


def require_auth(
    request: Request,
    credentials: HTTPBasicCredentials | None = Depends(BASIC_OPTIONAL),  # noqa: B008
) -> None:
    password = _web_password()
    session = request.cookies.get("lab_session")
    basic_ok = bool(
        credentials
        and credentials.username == WEB_USERNAME
        and compare_digest(credentials.password, password)
    )
    cookie_ok = bool(session and compare_digest(session, password))
    if not basic_ok and not cookie_ok:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Basic"},
        )


def _cluster_and_config() -> tuple[LabConfig, Cluster]:
    lab_config = load_config()
    ip = discover_ip(lab_config.outer_vm.name)
    if not ip:
        raise HTTPException(503, "Outer VM has no DHCP lease")
    return lab_config, Cluster(lab_config.outer_vm, ip=ip)


def rdp_command(endpoint: str, user: str) -> str:
    return f"xfreerdp3 /v:{endpoint} /u:{user} /d: /cert:tofu /bpp:32"


@app.get("/api/health")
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


@app.get("/api/vms")
def api_vms(authenticated: None = Depends(require_auth)) -> list[dict[str, object]]:
    lab_config, cluster = _cluster_and_config()
    return vms.vm_inventory(cluster, lab_config.vms)


@app.post("/api/vms/{name}/start")
def start_vm(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    _, cluster = _cluster_and_config()
    vms.set_run_strategy(cluster, name, "Always")
    return {"name": name, "action": "start requested"}


@app.post("/api/vms/{name}/stop")
def stop_vm(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    _, cluster = _cluster_and_config()
    vms.set_run_strategy(cluster, name, "Halted")
    return {"name": name, "action": "stop requested"}


@app.post("/api/vms/{name}/restart")
def restart_vm(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    _, cluster = _cluster_and_config()
    vms.restart_vm(cluster, name)
    return {"name": name, "action": "restart requested"}


@app.post("/api/vms/{name}/rdp")
def open_rdp(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    lab_config, cluster = _cluster_and_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    inventory = vms.vm_inventory(cluster, lab_config.vms)
    selected = next((item for item in inventory if item["name"] == name), None)
    if selected is None or not selected["ip"]:
        raise HTTPException(409, f"{name} is not running with an IP")
    from lab.access import open_rdp_tunnel

    open_rdp_tunnel(cluster, vm, str(selected["ip"]))
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    endpoint = f"127.0.0.1:{vm.rdp.local_port}"
    command = rdp_command(endpoint, vm.rdp.user)
    return {"endpoint": endpoint, "user": vm.rdp.user, "command": command}


@app.get("/api/vms/{name}/ssh")
def ssh_command(name: str, authenticated: None = Depends(require_auth)) -> dict[str, str]:
    lab_config, cluster = _cluster_and_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    inventory = vms.vm_inventory(cluster, lab_config.vms)
    selected = next((item for item in inventory if item["name"] == name), None)
    if selected is None or not selected["ip"]:
        raise HTTPException(409, f"{name} is not running with an IP")
    return {"command": f"uv run lab ssh {name}"}


@app.get("/login", response_class=HTMLResponse)
def login_page(error: str = "") -> str:
    message = '<p class="bad">Invalid password.</p>' if error else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Lab login</title>
<style>body{{font-family:system-ui;background:#0b1020;color:#eef2ff;display:grid;
place-items:center;height:100vh}}form{{background:#151d33;padding:24px;border-radius:10px}}
input,button{{display:block;width:260px;margin:10px 0;padding:10px}}.bad{{color:#fca5a5}}</style>
</head><body><form method="post" action="/login">
<h2>Microsegmentation Lab</h2>{message}
<p>Username: <strong>lab</strong></p>
<label>Password<input type="password" name="password" autofocus></label>
<button type="submit">Sign in</button></form></body></html>"""


@app.post("/login")
def login(password: str = Form()) -> Response:
    if not compare_digest(password, _web_password()):
        return RedirectResponse("/login?error=1", status_code=303)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        "lab_session",
        _web_password(),
        httponly=True,
        samesite="strict",
        max_age=12 * 60 * 60,
    )
    return response


@app.get("/api/account")
def account(authenticated: None = Depends(require_auth)) -> dict[str, str]:
    return {"username": WEB_USERNAME}


@app.post("/api/account/password")
def reset_password(
    password: str = Form(),
    authenticated: None = Depends(require_auth),
) -> dict[str, str]:
    if len(password) < 12:
        raise HTTPException(400, "Password must be at least 12 characters")
    path = secrets_dir() / "web_password"
    path.write_text(password)
    path.chmod(0o600)
    return {"username": WEB_USERNAME, "message": "Password reset. Sign in again."}


@app.post("/api/vms/{name}/password")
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
    _, cluster = _cluster_and_config()
    from lab.access import set_desktop_password_noninteractive

    try:
        set_desktop_password_noninteractive(cluster, vm, password)
    except (ProvisionError, CommandError) as error:
        raise HTTPException(409, str(error)) from error
    return {
        "name": name,
        "username": vm.rdp.user,
        "message": f"RDP password reset for {vm.rdp.user}@{name}",
    }


@app.post("/api/vms/{name}/fix-rdp")
def fix_vm_rdp(
    name: str,
    authenticated: None = Depends(require_auth),
) -> dict[str, str]:
    lab_config = load_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    _, cluster = _cluster_and_config()
    from lab.access import fix_desktop_rdp

    try:
        fix_desktop_rdp(cluster, vm)
    except (ProvisionError, CommandError) as error:
        raise HTTPException(409, str(error)) from error
    return {"name": name, "message": f"RDP troubleshooting fix applied to {name}"}


@app.post("/api/vms/{name}/restart-rdp")
def restart_vm_rdp(
    name: str,
    authenticated: None = Depends(require_auth),
) -> dict[str, str]:
    lab_config = load_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    _, cluster = _cluster_and_config()
    from lab.access import restart_desktop_rdp_services

    try:
        restart_desktop_rdp_services(cluster, vm)
    except (ProvisionError, CommandError) as error:
        raise HTTPException(409, str(error)) from error
    return {"name": name, "message": f"RDP services restarted on {name}"}


@app.post("/api/vms/{name}/terminate-rdp")
def terminate_vm_rdp(
    name: str,
    authenticated: None = Depends(require_auth),
) -> dict[str, str]:
    lab_config = load_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    _, cluster = _cluster_and_config()
    from lab.access import terminate_desktop_sessions

    try:
        terminate_desktop_sessions(cluster, vm)
    except (ProvisionError, CommandError) as error:
        raise HTTPException(409, str(error)) from error
    return {"name": name, "message": f"Desktop RDP sessions ended for {name}"}


@app.post("/api/vms/{name}/install-xfce")
def install_vm_xfce(
    name: str,
    authenticated: None = Depends(require_auth),
) -> dict[str, str]:
    lab_config = load_config()
    vm = next((item for item in lab_config.vms if item.name == name), None)
    if vm is None:
        raise HTTPException(404, f"Unknown VM: {name}")
    if vm.rdp is None:
        raise HTTPException(400, f"{name} is not RDP-configured")
    _, cluster = _cluster_and_config()
    from lab.access import install_xfce_rdp_fallback

    try:
        install_xfce_rdp_fallback(cluster, vm)
    except (ProvisionError, CommandError) as error:
        raise HTTPException(409, str(error)) from error
    return {"name": name, "message": f"XFCE RDP fallback installed on {name}"}


@app.post("/api/fixes/rdp")
def fix_all_rdp(authenticated: None = Depends(require_auth)) -> dict[str, object]:
    lab_config = load_config()
    _, cluster = _cluster_and_config()
    from lab.access import fix_desktop_rdp
    from lab.vms import vm_inventory

    inventory = vm_inventory(cluster, lab_config.vms)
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


@app.post("/api/fixes/xfce")
def install_xfce_all(authenticated: None = Depends(require_auth)) -> dict[str, object]:
    lab_config = load_config()
    _, cluster = _cluster_and_config()
    from lab.access import install_xfce_rdp_fallback
    from lab.vms import vm_inventory

    inventory = vm_inventory(cluster, lab_config.vms)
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


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> Response:
    session = request.cookies.get("lab_session")
    cookie_ok = bool(session and compare_digest(session, _web_password()))
    basic_ok = False
    authorization = request.headers.get("authorization", "")
    if authorization.startswith("Basic "):
        try:
            username, password = base64.b64decode(authorization[6:]).decode().split(":", 1)
            basic_ok = username == WEB_USERNAME and compare_digest(password, _web_password())
        except (ValueError, UnicodeDecodeError):
            basic_ok = False
    if not cookie_ok and not basic_ok:
        return RedirectResponse("/login", status_code=303)
    return HTMLResponse(
        content="""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Microsegmentation Lab</title>
  <style>
    :root { color-scheme: dark; font-family: system-ui, sans-serif; }
    body { margin: 0; background: #0b1020; color: #eef2ff; }
    header { padding: 18px 24px; background: #151d33; border-bottom: 1px solid #293451; }
    header { display: flex; justify-content: space-between; align-items: center; }
    details { position: relative; }
    details menu { position: absolute; right: 0; z-index: 10; width: 300px; margin-top: 8px;
      padding: 12px; background: #151d33; border: 1px solid #293451; border-radius: 8px; }
    td details menu { right: 0; width: 220px; }
    details summary { cursor: pointer; list-style: none; }
    details menu input { margin: 4px 0 8px; }
    main { display: grid; grid-template-columns: 2fr 1fr; gap: 16px; padding: 20px; }
    section { background: #151d33; border: 1px solid #293451; border-radius: 10px; padding: 16px; }
    table { width: 100%; border-collapse: collapse; }
    th, td { text-align: left; padding: 9px; border-bottom: 1px solid #293451; }
    button { margin: 2px; padding: 7px 10px; border: 0; border-radius: 6px; cursor: pointer; }
    button:disabled { opacity: 0.45; cursor: not-allowed; }
    #feedback { min-height: 22px; padding: 8px; border-radius: 6px; }
    .command { display: block; margin: 8px 0; padding: 8px; background: #090d18;
      border: 1px solid #293451; border-radius: 6px; overflow-wrap: anywhere; }
    input { box-sizing: border-box; width: 100%; margin: 6px 0; padding: 8px; }
    form button { width: auto; }
    dialog { max-width: 440px; width: 90%; color: #eef2ff; background: #151d33;
      border: 1px solid #293451; border-radius: 10px; }
    dialog::backdrop { background: rgba(0, 0, 0, 0.7); }
    .ok { color: #86efac; } .bad { color: #fca5a5; } .muted { color: #aab3cf; }
    .segment { display: inline-block; margin: 4px; padding: 8px 12px; border-radius: 999px;
      background: #222e50; }
    pre { white-space: pre-wrap; }
    @media (max-width: 900px) { main { grid-template-columns: 1fr; } }
  </style>
</head>
<body>
<header>
  <strong>Microsegmentation Lab</strong>
  <span>
    <details id="admin-menu">
      <summary>Admin fixes</summary>
      <menu>
        <h3>Desktop RDP fixes</h3>
        <button id="fix-all-rdp" type="button">Fix RDP on running desktops</button>
        <button id="install-xfce-all" type="button">
          Install XFCE fallback on running desktops
        </button>
      </menu>
    </details>
    <details id="settings-menu">
      <summary>Settings</summary>
      <menu>
        <h3>Switchboard account</h3>
        <p>Username: <strong id="account-user">lab</strong></p>
        <form id="password-form">
          <label for="new-password">Set switchboard password</label>
          <input id="new-password" name="password" type="password" minlength="12" required>
          <button type="submit">Reset password</button>
        </form>
      </menu>
    </details>
  </span>
</header>
<main>
  <section>
    <h2>Virtual machines</h2>
    <div id="feedback" class="muted">No recent action.</div>
    <table><thead><tr>
      <th>Name</th><th>Segment</th><th>Status</th><th>IP</th>
      <th>RDP username</th><th>Import</th><th>Actions</th>
    </tr></thead>
    <tbody id="vms"><tr><td colspan="7">Loading...</td></tr></tbody></table>
    <div id="rdp-command"></div>
  </section>
  <section>
    <h2>Lab health</h2><div id="health">Loading...</div>
  </section>
  <section>
    <h2>Microsegmentation</h2>
    <div id="segments"></div>
    <p class="muted">Policy authoring and guest-flow testing are the next implementation phase.</p>
  </section>
</main>
<dialog id="vm-password-dialog">
  <form id="vm-password-form" method="dialog">
    <h2 id="vm-password-title">Set RDP password</h2>
    <p>RDP username: <strong id="vm-password-user">desktop</strong></p>
    <input id="vm-password-name" type="hidden">
    <label for="vm-password">Password</label>
    <input id="vm-password" type="password" minlength="8" required>
    <button type="submit">Set password</button>
    <button type="button" id="vm-password-cancel">Cancel</button>
  </form>
</dialog>
<script>
async function api(path, method='GET', body) {
  const options = {method};
  if (body) {
    options.headers = {'Content-Type': 'application/x-www-form-urlencoded'};
    options.body = new URLSearchParams(body);
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    let message = await response.text();
    try { message = (JSON.parse(message).detail) || message; } catch (_) {}
    throw new Error(message);
  }
  return response.json();
}
function feedback(message, isError=false) {
  const element = document.querySelector('#feedback');
  element.textContent = message;
  element.className = isError ? 'bad' : 'ok';
}
async function load() {
  try {
    const [vms, health, account] = await Promise.all([
      api('/api/vms'), api('/api/health'), api('/api/account')
    ]);
    document.querySelector('#account-user').textContent = account.username;
    document.querySelector('#vms').innerHTML = vms.map(vm => {
      const running = vm.instance_status === 'Running' || vm.status === 'Running';
      const reachable = running && Boolean(vm.ip);
      const rdpButton = vm.rdp
        ? `<button onclick="act('${vm.name}','rdp')"
             ${reachable ? '' : 'disabled'}>RDP command</button>`
        : '';
      const rdpActions = vm.rdp ? `
        <details>
          <summary>Actions</summary>
          <menu>
            <h4>RDP / admin</h4>
            <button onclick="openVmPassword('${vm.name}','${vm.rdp_user}')"
              ${reachable ? '' : 'disabled'}>Set RDP password</button>
            <button onclick="fixRdp('${vm.name}')"
              ${reachable ? '' : 'disabled'}>Fix RDP session</button>
            <button onclick="restartRdp('${vm.name}')"
              ${reachable ? '' : 'disabled'}>Restart RDP services</button>
            <button onclick="terminateRdp('${vm.name}')"
              ${reachable ? '' : 'disabled'}>End desktop sessions</button>
            <button onclick="installXfce('${vm.name}')"
              ${reachable ? '' : 'disabled'}>Install XFCE RDP fallback</button>
          </menu>
        </details>` : '';
      return `
      <tr><td>${vm.name}</td><td>${vm.segment}</td>
      <td class="${vm.ready ? 'ok' : 'muted'}">${vm.status}</td><td>${vm.ip || '-'}</td>
      <td>${vm.rdp_user || '-'}</td>
      <td>${vm.import_phase}${vm.import_progress ? ' ' + vm.import_progress : ''}</td>
      <td>
        <button onclick="act('${vm.name}','start')" ${running ? 'disabled' : ''}>Start</button>
        <button onclick="act('${vm.name}','stop')" ${running ? '' : 'disabled'}>Stop</button>
        <button onclick="act('${vm.name}','restart')" ${running ? '' : 'disabled'}>Restart</button>
        ${rdpButton}
        ${rdpActions}
        <button onclick="ssh('${vm.name}')" ${reachable ? '' : 'disabled'}>SSH</button>
      </td></tr>`;
    }).join('');
    document.querySelector('#health').innerHTML =
      `<p>Outer VM: ${health.outer.name} — ${health.outer.state} ` +
      `(${health.outer.ip || 'no IP'})</p>` +
      health.cluster.map(check =>
        `<p class="${check.ok ? 'ok' : 'bad'}">${check.name}: ` +
        `${check.ok ? 'OK' : 'FAIL'}</p>`
      ).join('');
    const segments = [...new Set(vms.map(vm => vm.segment))];
    document.querySelector('#segments').innerHTML = segments.map(name =>
      `<span class="segment">${name}</span>`).join('');
  } catch (error) {
    document.querySelector('#vms').innerHTML = `<tr><td colspan="6" class="bad">${error}</td></tr>`;
  }
}
async function act(name, action) {
  try {
    feedback(`Requesting ${action} for ${name}...`);
    if (action === 'rdp') {
      const result = await api(`/api/vms/${name}/rdp`, 'POST');
      document.querySelector('#rdp-command').innerHTML =
        `<p>RDP tunnel: ${result.endpoint} (user: ${result.user})</p>` +
        `<code class="command">${result.command}</code>` +
        `<button id="copy-rdp" type="button">Copy RDP command</button>`;
      document.querySelector('#copy-rdp').onclick = () => {
        navigator.clipboard.writeText(result.command);
        feedback('RDP command copied to the clipboard.');
      };
      feedback(`RDP tunnel ready for ${name}.`);
    } else {
      const result = await api(`/api/vms/${name}/${action}`, 'POST');
      feedback(`${name}: ${result.action}`);
      await load();
    }
  } catch (error) { feedback(error.message, true); }
}
async function ssh(name) {
  try {
    const result = await api(`/api/vms/${name}/ssh`);
    navigator.clipboard.writeText(result.command);
    feedback(`SSH command copied: ${result.command}`);
  } catch (error) { feedback(error.message, true); }
}
function openVmPassword(name, username) {
  document.querySelector('#vm-password-name').value = name;
  document.querySelector('#vm-password-user').textContent = username;
  document.querySelector('#vm-password-title').textContent = `Set RDP password for ${name}`;
  document.querySelector('#vm-password').value = '';
  document.querySelector('#vm-password-dialog').showModal();
}
async function fixRdp(name) {
  try {
    feedback(`Applying RDP troubleshooting fix to ${name}...`);
    const result = await api(`/api/vms/${name}/fix-rdp`, 'POST');
    feedback(result.message);
  } catch (error) {
    feedback(error.message, true);
  }
}
async function restartRdp(name) {
  try {
    feedback(`Restarting RDP services on ${name}...`);
    const result = await api(`/api/vms/${name}/restart-rdp`, 'POST');
    feedback(result.message);
  } catch (error) {
    feedback(error.message, true);
  }
}
async function terminateRdp(name) {
  try {
    feedback(`Ending desktop sessions on ${name}...`);
    const result = await api(`/api/vms/${name}/terminate-rdp`, 'POST');
    feedback(result.message);
  } catch (error) {
    feedback(error.message, true);
  }
}
async function installXfce(name) {
  try {
    feedback(`Installing XFCE RDP fallback on ${name}; this may take several minutes...`);
    const result = await api(`/api/vms/${name}/install-xfce`, 'POST');
    feedback(result.message);
  } catch (error) {
    feedback(error.message, true);
  }
}
document.querySelector('#fix-all-rdp').addEventListener('click', async () => {
  try {
    feedback('Applying RDP fixes to all running desktops...');
    const result = await api('/api/fixes/rdp', 'POST');
    const failures = result.failed.length
      ? ` Failures: ${result.failed.join('; ')}`
      : '';
    const targets = result.fixed.join(', ') || 'no running desktops';
    feedback(`RDP fixes applied to: ${targets}.${failures}`, result.failed.length > 0);
  } catch (error) {
    feedback(error.message, true);
  }
});
document.querySelector('#install-xfce-all').addEventListener('click', async () => {
  try {
    feedback(
      'Installing XFCE RDP fallback on all running desktops; this may take several minutes...'
    );
    const result = await api('/api/fixes/xfce', 'POST');
    const failures = result.failed.length
      ? ` Failures: ${result.failed.join('; ')}`
      : '';
    const targets = result.fixed.join(', ') || 'no running desktops';
    feedback(`XFCE fallback installed on: ${targets}.${failures}`, result.failed.length > 0);
  } catch (error) {
    feedback(error.message, true);
  }
});
document.querySelector('#vm-password-cancel').addEventListener('click', () => {
  document.querySelector('#vm-password-dialog').close();
});
document.querySelector('#vm-password-form').addEventListener('submit', async event => {
  event.preventDefault();
  const name = document.querySelector('#vm-password-name').value;
  const password = document.querySelector('#vm-password').value;
  try {
    const result = await api(`/api/vms/${name}/password`, 'POST', {password});
    document.querySelector('#vm-password-dialog').close();
    feedback(`${result.message}. RDP username: ${result.username}`);
  } catch (error) {
    feedback(error.message, true);
  }
});
document.querySelector('#password-form').addEventListener('submit', async event => {
  event.preventDefault();
  const password = document.querySelector('#new-password').value;
  try {
    const result = await api('/api/account/password', 'POST', {password});
    document.querySelector('#new-password').value = '';
    alert(`${result.message} Please sign in again.`);
    window.location.href = '/login';
  } catch (error) { feedback(error.message, true); }
});
load();
setInterval(load, 10000);
</script>
</body>
</html>"""
    )


def run_web(host: str = "127.0.0.1", port: int = 8765) -> int:
    password = _web_password()
    print(f"Switchboard: http://{host}:{port}")
    print(f"Username: {WEB_USERNAME}")
    print(f"Password: {password}")
    print("Credentials are stored only in state/secrets/web_password.")
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0

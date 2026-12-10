"""SSH access to guests (FR-3.1).

Guests sit behind KubeVirt masquerade networking: they are reachable only on
their launcher pod IP, only on ports declared in lab.yaml, and only from the
cluster network. The outer VM is the cluster node, so guest SSH uses it as a
key-authenticated jump host (ProxyCommand) - no guest is ever exposed
publicly, and every hop is audit-logged (NFR-6).
"""

import hashlib
import json
import shlex
import sys
import time
from tempfile import TemporaryFile

import typer

from lab.cluster import Cluster
from lab.config import OuterVM, VMDef, secrets_dir
from lab.host import ProvisionError, ssh_options
from lab.run import CommandError, run
from lab.vms import KUBECTL, MANAGED_LABEL, MANAGED_VALUE, load_blueprint


def guest_ssh_command(
    outer: OuterVM, outer_ip: str, vm_name: str, guest_ip: str, guest_user: str
) -> list[str]:
    """Build the host-side ssh argv for a guest, jumping via the outer VM."""
    jump = shlex.join(["ssh", *ssh_options(outer), "-W", "%h:%p", f"{outer.user}@{outer_ip}"])
    key = secrets_dir() / f"{vm_name}_ed25519"
    known_hosts = secrets_dir() / f"{vm_name}_known_hosts"
    return [
        "ssh",
        "-i",
        str(key),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        f"UserKnownHostsFile={known_hosts}",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"ProxyCommand={jump}",
        f"{guest_user}@{guest_ip}",
    ]


def _guest_address(cluster: Cluster, name: str, *, vm: VMDef | None = None) -> tuple[str, str]:
    """Return (guest_ip, guest_user) for a running managed VM."""
    result = cluster.rsh(
        f"{KUBECTL} get vmi -A -l {MANAGED_LABEL}={MANAGED_VALUE} -o json",
        f"resolve address of {name}",
    )
    for vmi in json.loads(result.stdout).get("items", []):
        if vmi["metadata"]["name"] != name:
            continue
        if vm is not None and vmi["metadata"]["namespace"] != vm.segment:
            continue
        if vm is not None and vmi.get("status", {}).get("phase") != "Running":
            raise ProvisionError(f"{name} is not running; see `lab vm list`")
        blueprint = vmi["metadata"]["labels"].get("lab.local/blueprint", "")
        if vm is not None and blueprint != vm.blueprint:
            raise ProvisionError(f"{name}: running VM blueprint does not match lab.yaml")
        interfaces = vmi.get("status", {}).get("interfaces", [])
        ip = interfaces[0].get("ipAddress", "") if interfaces else ""
        if not ip:
            raise ProvisionError(f"{name} is running but has no address yet; retry shortly")
        return ip, load_blueprint(blueprint).user
    raise ProvisionError(f"no running managed instance named {name!r}; see `lab vm list`")


def ssh_to_vm(cluster: Cluster, outer: OuterVM, name: str, command: list[str]) -> int:
    """Open an interactive shell (or run a one-shot command) on a guest."""
    guest_ip, guest_user = _guest_address(cluster, name)
    argv = guest_ssh_command(outer, cluster.ip, name, guest_ip, guest_user)
    if command:
        argv += ["--", *command]
    else:
        typer.echo(f"Connecting to {guest_user}@{name} ({guest_ip}) via {cluster.ip}...")
    result = run(
        argv,
        description=f"SSH to guest {name}",
        check=False,
        capture=False,
        timeout=None,
    )
    return result.returncode


def patch_vm(cluster: Cluster, vm: VMDef) -> int:
    """Update packages on one running guest without rebooting it."""
    blueprint = load_blueprint(vm.blueprint)
    if blueprint.os == "ubuntu-24.04":
        expected_os = "ubuntu"
        version_pattern = "24.04"
        update = (
            "export DEBIAN_FRONTEND=noninteractive\n"
            "apt-get update\n"
            "apt-get -y -o Dpkg::Options::=--force-confold upgrade --with-new-pkgs\n"
            'if [ -e /run/reboot-required ]; then echo "A reboot is required."; fi\n'
        )
    elif blueprint.os in ("rocky-9", "rocky-10"):
        expected_os = "rocky"
        version = blueprint.os.removeprefix("rocky-")
        version_pattern = f"{version}|{version}.*"
        update = "dnf -y upgrade --refresh\necho 'Check whether a reboot is required.'\n"
    else:
        raise ProvisionError(f"{vm.name}: patching is not supported for {blueprint.os!r}")

    script = (
        "set -eu\n"
        ". /etc/os-release\n"
        f'if [ "$ID" != {shlex.quote(expected_os)} ]; then\n'
        "  echo 'Guest OS does not match the configured blueprint' >&2\n"
        "  exit 1\n"
        "fi\n"
        f'case "$VERSION_ID" in {version_pattern}) ;; *)\n'
        "  echo 'Guest OS version does not match the configured blueprint' >&2\n"
        "  exit 1;;\n"
        "esac\n"
        "cloud-init status --wait\n"
        f"{update}"
    )
    guest_ip, guest_user = _guest_address(cluster, vm.name, vm=vm)
    ssh = guest_ssh_command(cluster.vm, cluster.ip, vm.name, guest_ip, guest_user)
    typer.echo(f"{vm.name}: updating guest packages; this may restart services.")
    result = run(
        [
            *ssh[:-1],
            "-o",
            "BatchMode=yes",
            ssh[-1],
            "sudo",
            "-n",
            "bash",
            "-c",
            shlex.quote(script),
        ],
        description=f"patch guest {vm.name}",
        check=False,
        capture=False,
        timeout=None,
    )
    if result.returncode == 0:
        typer.echo(f"{vm.name}: package update completed; the VM was not rebooted.")
    else:
        typer.secho(
            f"{vm.name}: package update failed (exit {result.returncode}); check output above.",
            err=True,
            fg=typer.colors.RED,
        )
    return result.returncode


def _rdp_vmi_addresses(cluster: Cluster) -> dict[tuple[str, str], str]:
    result = cluster.rsh(
        f"{KUBECTL} get vmi -A -l {MANAGED_LABEL}={MANAGED_VALUE} -o json",
        "list managed VM instances for RDP",
    )
    addresses = {}
    for vmi in json.loads(result.stdout)["items"]:
        status = vmi.get("status", {})
        interfaces = status.get("interfaces", [])
        if status.get("phase") == "Running" and interfaces:
            ip = interfaces[0].get("ipAddress")
            if ip:
                addresses[(vmi["metadata"]["namespace"], vmi["metadata"]["name"])] = ip
    return addresses


def _wait_for_rdp(ssh: list[str], name: str) -> None:
    deadline = time.monotonic() + 30
    last_error = "guest SSH or RDP listener unavailable"
    typer.echo(f"{name}: waiting up to 30s for guest SSH and RDP...")
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProvisionError(
                f"{name}: desktop not ready after 30s; retry shortly. Last error: {last_error}"
            )
        result = run(
            [
                *ssh[:-1],
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "-o",
                "ConnectionAttempts=1",
                ssh[-1],
                "timeout 2 bash -c '</dev/tcp/127.0.0.1/3389'",
            ],
            description=f"probe guest SSH and RDP listener for {name}",
            check=False,
            timeout=remaining,
        )
        if result.returncode == 0:
            return
        diagnostics = (result.stderr or result.stdout or "").strip().splitlines()
        last_error = diagnostics[-1] if diagnostics else f"probe exited {result.returncode}"
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(2, remaining))


def open_rdp_tunnel(cluster: Cluster, vm: VMDef, guest_ip: str) -> None:
    if vm.rdp is None:
        raise ProvisionError(f"{vm.name} is not configured for RDP in lab.yaml")
    blueprint = load_blueprint(vm.blueprint)
    ssh = guest_ssh_command(cluster.vm, cluster.ip, vm.name, guest_ip, blueprint.user)
    identity = f"{vm.segment}/{vm.name}/{guest_ip}/{vm.rdp.local_port}"
    digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
    control = secrets_dir() / f"rdp-{digest}"
    if control.is_symlink():
        raise ProvisionError(f"refusing symlinked RDP control socket: {control}")
    _wait_for_rdp(ssh, vm.name)
    if control.exists() or control.is_symlink():
        if control.is_symlink():
            raise ProvisionError(f"refusing symlinked RDP control socket: {control}")
        run(
            ["ssh", "-S", str(control), "-O", "check", ssh[-1]],
            description=f"check existing RDP tunnel for {vm.name}",
        )
        typer.echo(f"{vm.name}: tunnel already running at 127.0.0.1:{vm.rdp.local_port}")
        return
    with TemporaryFile(mode="w+") as diagnostics:
        run(
            [
                *ssh[:-1],
                "-o",
                "BatchMode=yes",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "ServerAliveInterval=30",
                "-o",
                "ServerAliveCountMax=3",
                "-f",
                "-N",
                "-M",
                "-S",
                str(control),
                "-L",
                f"127.0.0.1:{vm.rdp.local_port}:127.0.0.1:3389",
                ssh[-1],
            ],
            description=f"open RDP tunnel for {vm.name}",
            capture=False,
            stderr_file=diagnostics,
            timeout=30,
        )
    typer.echo(f"{vm.name}: 127.0.0.1:{vm.rdp.local_port} (desktop user: {vm.rdp.user})")


def open_rdp_tunnels(cluster: Cluster, vms: tuple[VMDef, ...]) -> int:
    configured = [vm for vm in vms if vm.rdp is not None]
    if not configured:
        typer.echo("No VMs are configured for RDP in lab.yaml.")
        return 0
    addresses = _rdp_vmi_addresses(cluster)
    failed = False
    for vm in configured:
        ip = addresses.get((vm.segment, vm.name))
        if not ip:
            typer.echo(f"{vm.name}: not running or no IP; left unchanged.")
            failed = True
            continue
        try:
            open_rdp_tunnel(cluster, vm, ip)
        except (ProvisionError, CommandError) as error:
            typer.secho(f"{vm.name}: {error}", err=True, fg=typer.colors.RED)
            failed = True
    return int(failed)


def set_desktop_password(cluster: Cluster, vm: VMDef) -> int:
    if vm.rdp is None:
        raise ProvisionError(f"{vm.name} is not configured for RDP in lab.yaml")
    if not sys.stdin.isatty():
        raise ProvisionError("set-password requires an interactive terminal")
    guest_ip, guest_user = _guest_address(cluster, vm.name)
    ssh = guest_ssh_command(cluster.vm, cluster.ip, vm.name, guest_ip, guest_user)
    result = run(
        [*ssh[:-1], "-tt", ssh[-1], "sudo", "-n", "passwd", "--", vm.rdp.user],
        description=f"set desktop password for {vm.name}",
        capture=False,
        check=False,
    )
    return result.returncode


def set_desktop_password_noninteractive(cluster: Cluster, vm: VMDef, password: str) -> int:
    """Set an RDP account password without exposing it in the audit log command."""
    if vm.rdp is None:
        raise ProvisionError(f"{vm.name} is not configured for RDP in lab.yaml")
    if "\n" in password or "\r" in password or ":" in password:
        raise ProvisionError("password must not contain a newline or colon")
    guest_ip, guest_user = _guest_address(cluster, vm.name, vm=vm)
    ssh = guest_ssh_command(cluster.vm, cluster.ip, vm.name, guest_ip, guest_user)
    result = run(
        [
            *ssh[:-1],
            "-o",
            "BatchMode=yes",
            ssh[-1],
            "sudo",
            "-n",
            "chpasswd",
        ],
        description=f"set RDP password for {vm.name}",
        check=False,
        capture=True,
        input_text=f"{vm.rdp.user}:{password}\n",
        timeout=30,
    )
    if result.returncode != 0:
        raise ProvisionError(f"{vm.name}: failed to set RDP password (exit {result.returncode})")
    return result.returncode


def fix_desktop_rdp(cluster: Cluster, vm: VMDef) -> int:
    """Reset stale desktop sessions and restore the RDP window-manager configuration."""
    if vm.rdp is None:
        raise ProvisionError(f"{vm.name} is not configured for RDP in lab.yaml")
    guest_ip, guest_user = _guest_address(cluster, vm.name, vm=vm)
    ssh = guest_ssh_command(cluster.vm, cluster.ip, vm.name, guest_ip, guest_user)
    blueprint = load_blueprint(vm.blueprint)
    script = (
        "set -eu\n"
        "sudo -n loginctl terminate-user desktop 2>/dev/null || true\n"
        "sudo -n systemctl restart xrdp-sesman xrdp\n"
        "sudo -n systemctl is-active --quiet xrdp\n"
        "sudo -n systemctl is-active --quiet xrdp-sesman\n"
    )
    if blueprint.os == "ubuntu-24.04":
        script += (
            "if test -f /etc/gdm3/custom.conf; then\n"
            "  sudo -n sed -i 's/^#\\\\?WaylandEnable=.*/WaylandEnable=false/' "
            "/etc/gdm3/custom.conf\n"
            "fi\n"
            "printf '%s\\n' '#!/bin/sh' 'unset DBUS_SESSION_BUS_ADDRESS' "
            "'unset XDG_RUNTIME_DIR' 'export GNOME_SHELL_SESSION_MODE=ubuntu' "
            "'export XDG_CURRENT_DESKTOP=ubuntu:GNOME' "
            "'exec dbus-run-session -- gnome-session --session=ubuntu' "
            "| sudo -n tee /etc/xrdp/startwm.sh >/dev/null\n"
            "sudo -n chmod 0755 /etc/xrdp/startwm.sh\n"
            "sudo -n loginctl terminate-user desktop 2>/dev/null || true\n"
            "sudo -n systemctl restart gdm3 xrdp-sesman xrdp\n"
        )
    result = run(
        [
            *ssh[:-1],
            "-o",
            "BatchMode=yes",
            ssh[-1],
            "sudo",
            "-n",
            "bash",
            "-c",
            shlex.quote(script),
        ],
        description=f"fix RDP desktop session for {vm.name}",
        check=False,
        capture=False,
        timeout=60,
    )
    if result.returncode != 0:
        raise ProvisionError(f"{vm.name}: RDP troubleshooting fix failed")
    return result.returncode


def restart_desktop_rdp_services(cluster: Cluster, vm: VMDef) -> int:
    if vm.rdp is None:
        raise ProvisionError(f"{vm.name} is not configured for RDP in lab.yaml")
    guest_ip, guest_user = _guest_address(cluster, vm.name, vm=vm)
    ssh = guest_ssh_command(cluster.vm, cluster.ip, vm.name, guest_ip, guest_user)
    script = "sudo -n systemctl restart xrdp-sesman xrdp\n"
    script += "sudo -n systemctl is-active --quiet xrdp\n"
    script += "sudo -n systemctl is-active --quiet xrdp-sesman\n"
    result = run(
        [
            *ssh[:-1],
            "-o",
            "BatchMode=yes",
            ssh[-1],
            "sudo",
            "-n",
            "bash",
            "-c",
            shlex.quote(script),
        ],
        description=f"restart RDP services for {vm.name}",
        check=False,
        capture=False,
        timeout=60,
    )
    if result.returncode != 0:
        raise ProvisionError(f"{vm.name}: failed to restart RDP services")
    return result.returncode


def terminate_desktop_sessions(cluster: Cluster, vm: VMDef) -> int:
    if vm.rdp is None:
        raise ProvisionError(f"{vm.name} is not configured for RDP in lab.yaml")
    guest_ip, guest_user = _guest_address(cluster, vm.name, vm=vm)
    ssh = guest_ssh_command(cluster.vm, cluster.ip, vm.name, guest_ip, guest_user)
    script = f"sudo -n loginctl terminate-user {shlex.quote(vm.rdp.user)} 2>/dev/null || true\n"
    result = run(
        [
            *ssh[:-1],
            "-o",
            "BatchMode=yes",
            ssh[-1],
            "sudo",
            "-n",
            "bash",
            "-c",
            shlex.quote(script),
        ],
        description=f"terminate RDP desktop sessions for {vm.name}",
        check=False,
        capture=False,
        timeout=60,
    )
    if result.returncode != 0:
        raise ProvisionError(f"{vm.name}: failed to terminate desktop sessions")
    return result.returncode


def install_xfce_rdp_fallback(cluster: Cluster, vm: VMDef) -> int:
    """Install XFCE and make it the xrdp-only fallback session."""
    if vm.rdp is None:
        raise ProvisionError(f"{vm.name} is not configured for RDP in lab.yaml")
    blueprint = load_blueprint(vm.blueprint)
    if not blueprint.os.startswith("ubuntu"):
        raise ProvisionError(f"{vm.name}: XFCE fallback is currently implemented for Ubuntu")
    guest_ip, guest_user = _guest_address(cluster, vm.name, vm=vm)
    ssh = guest_ssh_command(cluster.vm, cluster.ip, vm.name, guest_ip, guest_user)
    script = (
        "set -eu\n"
        "export DEBIAN_FRONTEND=noninteractive\n"
        "sudo -n apt-get update\n"
        "sudo -n apt-get install -y --no-install-recommends "
        "xfce4 xfce4-goodies dbus-x11\n"
        "sudo -n loginctl terminate-user desktop 2>/dev/null || true\n"
        "printf '%s\\n' '#!/bin/sh' 'unset DBUS_SESSION_BUS_ADDRESS' "
        "'unset XDG_RUNTIME_DIR' 'exec dbus-run-session -- startxfce4' "
        "| sudo -n tee /etc/xrdp/startwm.sh >/dev/null\n"
        "sudo -n chmod 0755 /etc/xrdp/startwm.sh\n"
        "printf '%s\\n' 'startxfce4' "
        "| sudo -n tee /home/desktop/.xsession >/dev/null\n"
        "sudo -n chown desktop:desktop /home/desktop/.xsession\n"
        "sudo -n chmod 0644 /home/desktop/.xsession\n"
        "sudo -n systemctl restart xrdp-sesman xrdp\n"
        "sudo -n systemctl is-active --quiet xrdp\n"
        "sudo -n systemctl is-active --quiet xrdp-sesman\n"
    )
    result = run(
        [
            *ssh[:-1],
            "-o",
            "BatchMode=yes",
            ssh[-1],
            "sudo",
            "-n",
            "bash",
            "-c",
            shlex.quote(script),
        ],
        description=f"install XFCE RDP fallback for {vm.name}",
        check=False,
        capture=False,
        timeout=900,
    )
    if result.returncode != 0:
        raise ProvisionError(f"{vm.name}: failed to install XFCE RDP fallback")
    return result.returncode


def set_desktop_session(cluster: Cluster, vm: VMDef, desktop: str) -> int:
    """Set the RDP window manager for one VM, with distro-aware defaults."""
    if vm.rdp is None:
        raise ProvisionError(f"{vm.name} is not configured for RDP in lab.yaml")
    allowed = {"xfce", "gnome", "distro-default"}
    if desktop not in allowed:
        raise ProvisionError(f"{vm.name}: unsupported desktop session {desktop!r}")
    guest_ip, guest_user = _guest_address(cluster, vm.name, vm=vm)
    ssh = guest_ssh_command(cluster.vm, cluster.ip, vm.name, guest_ip, guest_user)
    blueprint = load_blueprint(vm.blueprint)

    if desktop == "distro-default":
        resolved = "xfce" if blueprint.os.startswith("rocky") else "gnome"
    else:
        resolved = desktop

    if resolved == "gnome":
        if not blueprint.os.startswith("ubuntu"):
            raise ProvisionError(
                f"{vm.name}: GNOME restore is only supported for Ubuntu desktop blueprints"
            )
        script = (
            "set -eu\n"
            "sudo -n loginctl terminate-user desktop 2>/dev/null || true\n"
            "printf '%s\\n' '#!/bin/sh' 'unset DBUS_SESSION_BUS_ADDRESS' "
            "'unset XDG_RUNTIME_DIR' 'export GNOME_SHELL_SESSION_MODE=ubuntu' "
            "'export XDG_CURRENT_DESKTOP=ubuntu:GNOME' "
            "'exec dbus-run-session -- gnome-session --session=ubuntu' "
            "| sudo -n tee /etc/xrdp/startwm.sh >/dev/null\n"
            "sudo -n chmod 0755 /etc/xrdp/startwm.sh\n"
            "printf '%s\\n' 'exec dbus-run-session -- gnome-session --session=ubuntu' "
            "| sudo -n tee /home/desktop/.xsession >/dev/null\n"
            "sudo -n chown desktop:desktop /home/desktop/.xsession\n"
            "sudo -n systemctl restart xrdp-sesman xrdp\n"
        )
    else:
        script = (
            "set -eu\n"
            "sudo -n loginctl terminate-user desktop 2>/dev/null || true\n"
            "printf '%s\\n' '#!/bin/sh' 'unset DBUS_SESSION_BUS_ADDRESS' "
            "'unset XDG_RUNTIME_DIR' 'exec dbus-run-session -- startxfce4' "
            "| sudo -n tee /etc/xrdp/startwm.sh >/dev/null\n"
            "sudo -n chmod 0755 /etc/xrdp/startwm.sh\n"
            "printf '%s\\n' 'exec dbus-run-session -- startxfce4' "
            "| sudo -n tee /home/desktop/.xsession >/dev/null\n"
            "sudo -n chown desktop:desktop /home/desktop/.xsession\n"
            "sudo -n systemctl restart xrdp-sesman xrdp\n"
        )
    result = run(
        [
            *ssh[:-1],
            "-o",
            "BatchMode=yes",
            ssh[-1],
            "sudo",
            "-n",
            "bash",
            "-c",
            shlex.quote(script),
        ],
        description=f"set {resolved} RDP session for {vm.name}",
        check=False,
        capture=False,
        timeout=60,
    )
    if result.returncode != 0:
        raise ProvisionError(f"{vm.name}: failed to set {resolved} desktop session")
    return result.returncode

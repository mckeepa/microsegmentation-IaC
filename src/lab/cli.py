"""The `lab` CLI - the single entry point for every operation (NFR-1.1).

Commands are registered up front with their phase so `lab --help` shows the
full surface; unimplemented ones exit with NOT_IMPLEMENTED_EXIT_CODE and say
which phase delivers them.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

import typer

app = typer.Typer(
    no_args_is_help=True,
    help="Declarative KubeVirt home lab: VMs on Kubernetes with one-command SSH/RDP.",
    epilog=(
        "Examples:\n\n"
        "\b\n"
        "  uv run lab vm list                 List VMs\n"
        "  uv run lab rdp desk-01             Start one RDP loopback\n"
        "  uv run lab rdp --all               Start all configured RDP loopbacks\n"
        "  xfreerdp3 /v:127.0.0.1:13389 /u:desktop /d: /cert:tofu /bpp:32\n\n"
        "RDP tunnels require running, configured desktop VMs. "
        "Use the printed port and desktop username to connect."
    ),
)
vm_app = typer.Typer(no_args_is_help=True, help="Declarative VM lifecycle (phase 2).")
image_app = typer.Typer(no_args_is_help=True, help="Guest image cache and experimental builder.")
policy_app = typer.Typer(
    no_args_is_help=True, help="Microsegmentation policies and tests (phase 3)."
)
app.add_typer(vm_app, name="vm")
app.add_typer(image_app, name="image")
app.add_typer(policy_app, name="policy")

NOT_IMPLEMENTED_EXIT_CODE = 3


def _todo(phase: int) -> None:
    typer.secho(
        f"Not implemented yet - planned for phase {phase} (see requirements/10-functional.md).",
        err=True,
        fg=typer.colors.YELLOW,
    )
    raise typer.Exit(NOT_IMPLEMENTED_EXIT_CODE)


@app.command()
def status(
    install_image_tools: Annotated[
        bool,
        typer.Option(
            "--install-image-tools",
            help="Install or update image-building packages in the outer VM.",
        ),
    ] = False,
) -> None:
    """Report host, outer VM, cluster, and per-VM health with a NEXT: hint (FR-1.3)."""
    from lab import cluster
    from lab.config import ConfigError, load_config
    from lab.run import CommandError

    try:
        lab_config = load_config()
        raise typer.Exit(cluster.status(lab_config.outer_vm, install_image_tools))
    except (ConfigError, CommandError) as error:
        typer.secho(f"Error: {error}", err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from None


@app.command()
def up(
    start_vm: Annotated[
        bool, typer.Option("--start-vm", help="Start the outer VM without prompting.")
    ] = False,
) -> None:
    """Recover the whole lab after a laptop or outer-VM restart (FR-1.4)."""
    from lab import cluster, host
    from lab.config import ConfigError, load_config

    try:
        lab_config = load_config()
        raise typer.Exit(cluster.up(lab_config.outer_vm, start_vm=start_vm))
    except (ConfigError, host.ProvisionError) as error:
        typer.secho(f"Error: {error}", err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from None


@app.command()
def provision(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Preview without creating anything.")
    ] = False,
) -> None:
    """Provision the outer VM and the K3s/Cilium/KubeVirt/CDI stack (FR-1.1, FR-1.2)."""
    from lab import cluster, host
    from lab.config import ConfigError, load_config

    try:
        lab_config = load_config()
        host.provision_outer_vm(lab_config.outer_vm, dry_run=dry_run)
        if not dry_run:
            cluster.provision_cluster(lab_config.outer_vm)
    except (ConfigError, host.ProvisionError) as error:
        typer.secho(f"Error: {error}", err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from None
    if not dry_run:
        typer.echo(
            "NEXT: run `uv run lab status` to verify, then define VMs in lab.yaml (phase 2)."
        )


@app.command()
def _connect() -> "tuple[Any, Any]":
    """Load config and connect to the cluster, exiting cleanly on known errors."""
    from lab.cluster import Cluster
    from lab.config import ConfigError, load_config
    from lab.host import ProvisionError

    try:
        lab_config = load_config()
        return lab_config, Cluster(lab_config.outer_vm)
    except (ConfigError, ProvisionError) as error:
        typer.secho(f"Error: {error}", err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from None


@contextmanager
def _vm_errors() -> Iterator[None]:
    """Convert known VM-layer errors to a clean exit."""
    from lab.host import ProvisionError
    from lab.run import CommandError

    try:
        yield
    except (ProvisionError, CommandError) as error:
        typer.secho(f"Error: {error}", err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from None


@app.command()
def ssh(
    vm_name: str,
    command: Annotated[list[str] | None, typer.Argument(help="Optional one-shot command.")] = None,
) -> None:
    """Open an interactive shell (or run a one-shot command) on a guest (FR-3.1)."""
    from lab import access

    lab_config, cluster = _connect()
    with _vm_errors():
        raise typer.Exit(access.ssh_to_vm(cluster, lab_config.outer_vm, vm_name, command or []))


@app.command()
def rdp(
    vm_name: Annotated[str | None, typer.Argument(help="Configured desktop VM name.")] = None,
    all_vms: Annotated[
        bool, typer.Option("--all", help="Open all configured RDP tunnels.")
    ] = False,
) -> None:
    """Open loopback RDP tunnels to running desktop guests (FR-3.2)."""
    from lab import access

    if (vm_name is None) == (not all_vms):
        raise typer.BadParameter("specify a VM name or --all, but not both")
    lab_config, cluster = _connect()
    with _vm_errors():
        selected = tuple(vm for vm in lab_config.vms if all_vms or vm.name == vm_name)
        if not selected:
            raise typer.BadParameter(f"VM {vm_name!r} is not defined in lab.yaml")
        if not all_vms and selected[0].rdp is None:
            raise typer.BadParameter(f"VM {vm_name!r} is not configured for RDP")
        raise typer.Exit(access.open_rdp_tunnels(cluster, selected))


@app.command()
def web() -> None:
    """Run the local switchboard web UI (FR-5)."""
    from lab_ui.app import run_web

    raise typer.Exit(run_web())


@image_app.command("fetch")
def image_fetch(blueprint_name: str) -> None:
    """Download and checksum-verify a blueprint's guest image."""
    from lab.images import fetch_image
    from lab.vms import load_blueprint

    with _vm_errors():
        blueprint = load_blueprint(blueprint_name)
        fetch_image(blueprint.image_url, blueprint.image_sha256)


@image_app.command("build-base")
def image_build_base(blueprint_name: str) -> None:
    """Build an experimental Ubuntu server base disk in the outer VM."""
    from lab.image_builder import build
    from lab.vms import load_blueprint

    _, cluster = _connect()
    with _vm_errors():
        build(cluster, load_blueprint(blueprint_name), patch=False)


@image_app.command("patch")
def image_patch(blueprint_name: str) -> None:
    """Build an experimental patched disk from the local base image."""
    from lab.image_builder import build
    from lab.vms import load_blueprint

    _, cluster = _connect()
    with _vm_errors():
        build(cluster, load_blueprint(blueprint_name), patch=True)


@image_app.command("list")
def image_list(blueprint_name: str) -> None:
    """List experimental local disk-image versions."""
    from lab.image_builder import list_images
    from lab.vms import load_blueprint

    _, cluster = _connect()
    with _vm_errors():
        list_images(cluster, load_blueprint(blueprint_name))


@image_app.command("verify")
def image_verify(blueprint_name: str, version: Annotated[str, typer.Argument()] = "latest") -> None:
    """Verify a local image checksum and manifest (default: latest)."""
    from lab.image_builder import verify_image
    from lab.vms import load_blueprint

    _, cluster = _connect()
    with _vm_errors():
        verify_image(cluster, load_blueprint(blueprint_name), version)


@image_app.command("fetch")
def image_fetch(blueprint_name: str) -> None:
    """Download and checksum-verify a blueprint's guest image."""
    from lab.images import fetch_image
    from lab.vms import load_blueprint

    with _vm_errors():
        blueprint = load_blueprint(blueprint_name)
        fetch_image(blueprint.image_url, blueprint.image_sha256)


@image_app.command("build-base")
def image_build_base(blueprint_name: str) -> None:
    """Build an experimental Ubuntu server base disk in the outer VM."""
    from lab.image_builder import build
    from lab.vms import load_blueprint

    _, cluster = _connect()
    with _vm_errors():
        build(cluster, load_blueprint(blueprint_name), patch=False)


@image_app.command("patch")
def image_patch(blueprint_name: str) -> None:
    """Build an experimental patched disk from the local base image."""
    from lab.image_builder import build
    from lab.vms import load_blueprint

    _, cluster = _connect()
    with _vm_errors():
        build(cluster, load_blueprint(blueprint_name), patch=True)


@image_app.command("list")
def image_list(blueprint_name: str) -> None:
    """List experimental local disk-image versions."""
    from lab.image_builder import list_images
    from lab.vms import load_blueprint

    _, cluster = _connect()
    with _vm_errors():
        list_images(cluster, load_blueprint(blueprint_name))


@image_app.command("verify")
def image_verify(blueprint_name: str, version: Annotated[str, typer.Argument()] = "latest") -> None:
    """Verify a local image checksum and manifest (default: latest)."""
    from lab.image_builder import verify_image
    from lab.vms import load_blueprint

    _, cluster = _connect()
    with _vm_errors():
        verify_image(cluster, load_blueprint(blueprint_name), version)


@vm_app.command("apply")
def vm_apply() -> None:
    """Reconcile lab.yaml definitions to the cluster (FR-2.2)."""
    from lab import vms

    lab_config, cluster = _connect()
    with _vm_errors():
        vms.apply_vms(cluster, lab_config.vms)


@vm_app.command("list")
def vm_list() -> None:
    """Show status, IP, sizing, ports, and access methods for every VM (FR-2.4)."""
    from lab import vms

    _, cluster = _connect()
    with _vm_errors():
        vms.list_vms(cluster)


@vm_app.command("start")
def vm_start(vm_name: str) -> None:
    """Start a defined VM (FR-2.5)."""
    from lab import vms

    _, cluster = _connect()
    with _vm_errors():
        vms.set_run_strategy(cluster, vm_name, "Always")


@vm_app.command("stop")
def vm_stop(vm_name: str) -> None:
    """Stop a running VM (FR-2.5)."""
    from lab import vms

    _, cluster = _connect()
    with _vm_errors():
        vms.set_run_strategy(cluster, vm_name, "Halted")


@vm_app.command("restart")
def vm_restart(vm_name: str) -> None:
    """Restart a running VM (FR-2.5)."""
    from lab import vms

    _, cluster = _connect()
    with _vm_errors():
        vms.restart_vm(cluster, vm_name)


@vm_app.command("patch")
def vm_patch(vm_name: str) -> None:
    """Update packages on one running VM without rebooting it."""
    from lab import access

    lab_config, cluster = _connect()
    with _vm_errors():
        selected = next((vm for vm in lab_config.vms if vm.name == vm_name), None)
        if selected is None:
            raise typer.BadParameter(f"VM {vm_name!r} is not defined in lab.yaml")
        raise typer.Exit(access.patch_vm(cluster, selected))


@vm_app.command("delete")
def vm_delete(vm_name: str) -> None:
    """Delete a VM after explicit confirmation (FR-2.2)."""
    from lab import vms

    _, cluster = _connect()
    with _vm_errors():
        vms.delete_vm(cluster, vm_name)


@vm_app.command("console")
def vm_console(vm_name: str) -> None:
    """Open the serial/VNC console for boot debugging (FR-2.5)."""
    _todo(2)


@vm_app.command("set-password")
def vm_set_password(vm_name: str) -> None:
    """Set a desktop guest's RDP/graphical password (FR-3.3)."""
    from lab import access

    lab_config, cluster = _connect()
    with _vm_errors():
        selected = next((vm for vm in lab_config.vms if vm.name == vm_name), None)
        if selected is None:
            raise typer.BadParameter(f"VM {vm_name!r} is not defined in lab.yaml")
        raise typer.Exit(access.set_desktop_password(cluster, selected))


@policy_app.command("apply")
def policy_apply() -> None:
    """Apply segment and NetworkPolicy manifests (FR-4.1)."""
    _todo(3)


@policy_app.command("test")
def policy_test() -> None:
    """Verify allowed and denied flows with real guest traffic (FR-4.2)."""
    _todo(3)

# KubeVirt Home Lab — v2

A restart of the microsegmentation lab on a clean branch. The old implementation
lives on `main` for reference. The v1 outer VM was removed during the restart;
v2 uses a separate outer VM.

**Goal in one line:** declaratively run VMs (with and without desktops) on
Kubernetes/KubeVirt, and get an SSH or RDP session to any of them in one command.

## Run the lab

Run these commands from the **repository root on the laptop**, not inside a
guest VM. Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

If `uv run lab ...` reports `Failed to spawn: lab`, the terminal is outside
this repository (or `uv sync` has not been run there). Change to the repository
root before running lab commands:

```sh
cd ~/repos/microsegmentation-IaC
uv sync
uv run lab --help
uv run lab ssh ubuntu-desktop
```

Replace the repository path if you cloned it somewhere else. Do not run
`uv run lab` from `~` or another unrelated directory.

The lab has separate process surfaces:

- `lab`: laptop host, bootstrap, outer-VM and Kubernetes lifecycle commands
- `labd`: control plane for VM inventory, lifecycle and guest fixes
- `lab-ui`: browser switchboard UI

The bootstrap and existing host remains `lab provision`/`lab up`; it is not
started automatically with `labd` or `lab-ui`.

### Quick checklists

**First setup**

```sh
uv sync
uv run lab provision
uv run lab status
uv run lab vm apply
uv run labd
# Separate terminal
uv run lab-ui
```

**Normal laptop restart**

```sh
uv run lab up --start-vm
uv run lab status
uv run lab vm list
uv run labd
# Separate terminal
uv run lab-ui
```

### 1. Start and check the lab

```sh
uv sync                      # install dependencies into .venv
uv run lab up --start-vm     # start the outer VM and wait for recovery
uv run lab status            # check the outer VM and cluster
```

Check that `lab status` reports `OK` for the outer VM, K3s, the node,
Cilium, KubeVirt (including its API/webhook endpoints) and CDI. If it reports a
failure, follow its `NEXT:` message
before proceeding. This check does not verify every service inside every
guest.

### Initial setup after provisioning

On a new laptop or a freshly rebuilt repository state, first create the outer
VM and cluster:

```sh
uv sync
uv run lab provision
uv run lab status
uv run lab vm apply
uv run lab vm list
```

`lab provision` is idempotent; rerunning it does not reinstall or destroy an
existing managed outer VM. `lab vm apply` reconciles every VM definition in
`lab.yaml`; review `run:` values before applying because it resets desired VM
run state.

If VM apply reports `virtualmachines-mutator.kubevirt.io` with `no endpoints
available for service "virt-api"`, KubeVirt's API pods are not ready, even if
its phase still says `Deployed`. Provisioning and VM apply now wait for the
API deployment and ready webhook endpoints; `lab status` checks them too.
For a transient restart, rerun `uv run lab vm apply`. If the wait times out,
use the Kubernetes pod check below to investigate KubeVirt pods before retrying.
Do not disable the webhook.

### Restart after laptop or outer-VM reboot

Start the host/cluster recovery path first:

```sh
uv run lab up --start-vm
uv run lab status
uv run lab vm list
```

If a guest was running before shutdown, start it only when ready:

```sh
uv run lab vm start <vm-name>
uv run lab vm list
```

Stopped guest VMs remain stopped. RDP tunnels and browser processes are not
part of outer-VM recovery; stop and restart the UI/control-plane processes
after a laptop reboot if they were not launched as services.

For a quick recovery from all stopped outer/guest state:

```sh
cd ~/repos/microsegmentation-IaC
uv sync
uv run lab up --start-vm
uv run lab status
uv run lab vm list
uv run labd
# Separate terminal
uv run lab-ui
```

Start only desired guests after recovery:

```sh
uv run lab vm start web-01
uv run lab vm start db-01
# Optional desktops:
uv run lab vm start desk-01
uv run lab vm start ubuntu-desktop
```

Image-building tools are optional and checked separately. To install or update
`libguestfs-tools`, `qemu-utils` and `isc-dhcp-client` **inside the outer VM**:

```sh
uv run lab status --install-image-tools
```

This installs Ubuntu packages and their dependencies using sudo; it does not
update the laptop or guest VMs. It requires network access and can take several
minutes. A normal `lab status` only checks these tools and does not install
anything. The local image registry is not yet available.

For a fuller Kubernetes pod check, run the following **on the laptop**, from
the repository root. It discovers the outer VM's current IP and runs `k3s`
inside that VM over SSH. Do not run `sudo k3s` directly on the laptop.

```sh
VM_NAME=lab2-20261114-k8s  # outer_vm.name in lab.yaml
VM_IP=$(virsh -c qemu:///system domifaddr "$VM_NAME" --source lease |
  awk '$3 == "ipv4" { split($4, a, "/"); print a[1]; exit }')
if [ -n "$VM_IP" ]; then
  ssh -i "state/secrets/${VM_NAME}_ed25519" -o IdentitiesOnly=yes \
    -o "UserKnownHostsFile=state/secrets/${VM_NAME}_known_hosts" \
    "labadmin@$VM_IP" 'sudo -n k3s kubectl get pods -A'
else
  echo "No DHCP address found; check the outer VM with uv run lab status." >&2
fi
```

Check that long-running pods are `Running` and ready, and completed jobs are
`Completed`. Investigate pods in error or crash-loop states. This direct SSH
command does not go through the `lab` audit logger.

### Switchboard

The switchboard is split into two loopback-only processes:

- `labd`: control plane and lab operations on `127.0.0.1:8766`
- `lab-ui`: static switchboard UI on `127.0.0.1:8765`

The UI does not implement VM operations itself; it proxies `/api/*` requests
to `labd`.

1. Complete the lab startup in this section and confirm `uv run lab status`
   reports a reachable outer VM.
2. Start the control plane in one terminal:

```sh
uv run labd
```

If it reports a bind or config error, verify [labd.yaml](labd.yaml) and
override it with `LABD_CONFIG=/absolute/path/to/labd.yaml`.
An `address already in use` error on port 8766 usually means `labd` is already
running. Check with `ss -ltnp '( sport = :8766 )'`; reuse that process, or stop
it with `Ctrl+C` in its original terminal before restarting. Do not start a
second control plane on the same port.

3. In a second terminal, start the UI:

```sh
uv run lab-ui
```

Override UI deployment settings with
`LAB_UI_CONFIG=/absolute/path/to/lab-ui.yaml`.

4. Keep both terminals open while the switchboard is running. On startup, the
   command prints the dashboard URL and credentials. The username is `lab`;
   retrieve the password in another terminal with:

```sh
cat state/secrets/web_password
```

5. Open `http://127.0.0.1:8765/login`, enter those credentials, and leave both
   terminals running. Press `Ctrl+C` in the UI terminal to stop the switchboard
   and in the control-plane terminal to stop `labd`.

To restart only the UI after a config or static-asset change:

```sh
uv run lab-ui
```

To restart only `labd` after changing Kubernetes, SSH or service settings:

```sh
uv run labd
```

Restart `labd` first, then `lab-ui`, because the UI proxies `/api/*` requests
to `labd`. If the UI is running while `labd` restarts, the UI should show a
temporary API connection error and recover on the next refresh.

The password is generated once and stored with owner-only permissions in
`state/secrets/web_password`. The browser session expires after 12 hours.
Do not share the password or commit `state/`; it is intentionally gitignored.

Deployment endpoints and credentials are configured separately:

- UI settings: [lab-ui.yaml](lab-ui.yaml), or `LAB_UI_CONFIG`
- Control-plane settings: [labd.yaml](labd.yaml), or `LABD_CONFIG`

The UI config contains only its listener and `labd` connection. The labd config
contains its listener, credentials, lab YAML, state directory, Kubernetes
kubeconfig/context and outer-VM SSH settings. No deployment host, port or
kubeconfig path is hardcoded in either application.

The dashboard shows outer-VM and cluster health, VM status/IP/import state,
each configured segment, the blueprint, distro/OS and whether the VM is RDP-
desktop-capable. It can start, stop, and restart managed VMs, copy an SSH
command, and open an RDP tunnel for an RDP-configured running desktop. RDP
and SSH actions require the VM to be running and reachable.
Start/Stop controls are disabled when the VM is already running/stopped.
VM inventory, lab health, and account details refresh independently. A failed
refresh leaves previously loaded data visible and marks the affected section
as stale, with the error and an automatic retry notice. Stale data is not a
current health result. Dashboard refresh cycles do not overlap. Inventory and
health proxy requests allow up to 30 seconds for the control plane to respond;
timeouts return a readable error rather than an empty response.
Each VM's **Actions** menu offers **Update and patch packages**. This runs
the existing guest update workflow (Ubuntu apt or Rocky dnf) asynchronously.
The guest must be running and reachable, and cloud-init must complete first.
Package updates can restart services; the workflow does not reboot the guest.
Progress and failures appear in dashboard feedback; detailed command output
is written to the `labd` terminal. Do not restart `labd` during an update.
After opening RDP, the dashboard shows and allows copying the FreeRDP command:

```sh
xfreerdp3 /v:127.0.0.1:<port> /u:<desktop-user> /d: /cert:tofu /bpp:32 /size:1280x800
```

In a VM's **Actions** menu, choose **Desktop size** to generate:

- A fixed-size window with `/size:WIDTHxHEIGHT`
- A resizable window with `/dynamic-resolution /smart-sizing`
- Smart sizing with `/smart-sizing:WIDTHxHEIGHT`

The default is 1280x800. The fixed and smart-sizing modes can be resized in
the terminal command by changing the requested size.

The switchboard Settings menu shows username `lab`. It can reset the
switchboard password under the **Settings** menu so it does not
consume space on the main dashboard. The reset requires at least 12 characters
and signs the browser out so the new password can be used immediately.

### Blueprint and VM configuration editors

Use the left-hand navigation to open **Virtual machines**, **Microsegmentation**,
**Blueprints**, **Hosting VM resources**, or **Health Checks**.
One section is displayed at a time. Switching sections preserves loaded data and
unsaved form edits. Section URLs can be bookmarked, and browser Back/Forward
returns to previously selected sections. On small screens the navigation wraps
above the content.

The **Health Checks** menu badge refreshes automatically, even while another
section is open: green **Passing**, red **Failing**, gray **Unknown** (or initially
**Checking**), or amber **Stale** when a refresh fails after loading data.
Passing requires a running hosting VM with an IP, working SSH, and nonempty,
successful cluster checks. Open the section for a Check / Status table with
aligned, color-coded results and hosting VM details above it.

- **Blueprints:** the table lists existing blueprints. Use a row's **Edit**
  button to inspect or change its image URL, SHA-256, OS identifier, SSH user,
  and cloud-init template. **+ Add blueprint** opens a blank creation form,
  separate from existing rows. Image URLs must use HTTPS. Templates must render to a valid
  cloud-config mapping; supported fields are `{hostname}`, `{user}`, and
  `{ssh_public_key}`. Escape literal braces as `{{` and `}}`.
- **Virtual machines:** one table combines saved VM definitions and live
  KubeVirt inventory. It shows live status separately from desired state and
  includes saved VMs not yet deployed. Use a row's **Edit** button to change
  its saved blueprint, segment, CPUs, memory, disk, ports, desired run state,
  and optional RDP settings.
  **+ Add VM from blueprint** opens a blank creation form and requires choosing
  a blueprint explicitly. Create a blueprint first if none exist. Only deployed
  VMs have live controls such as **Start** and **Stop**, and only VMs with a saved
  definition have **Edit** and **Apply saved VM**.
- Creation and editing use popup dialogs over the current section, clearly
  identifying the item being edited. **Cancel**, **Close**, or **Escape** closes the form
  without saving. **Create VM definition** or **Save changes** in the VM editor
  changes only `lab.yaml`, preserving unrelated settings and YAML comments; it does not deploy
  the VM. The table row's **Apply saved VM** requires typing `apply <name>` and
  reconciles only that VM, not the whole fleet. It resets the selected VM's
  desired run state. CPU, memory, and network changes may require restarting
  the guest afterward.
  While a save request is in progress, closing is disabled until it completes;
  a failed save keeps the dialog and its draft open with the error shown inside.

Existing VM names cannot be renamed here. Applying a changed segment, blueprint,
image, or disk size to an existing VM is refused rather than silently replacing
or resizing its disk. New definitions can use any of the configured sizes and
blueprints. Changing a blueprint does not rebuild existing guest disks or rerun
cloud-init. The recorded SHA-256 is validated as metadata but CDI import still
does not verify it.

Edits use revision checks to avoid overwriting changes saved by another editor.
If a conflict occurs, use **Reload blueprints** or **Reload VM definitions** in
the relevant section and reapply your edit.
Blueprint cloud-init runs with guest root privileges: only trusted operators
should have switchboard access. Both the UI proxy and control plane authenticate
editing requests; cross-origin UI proxy requests are refused.

### Hosting VM memory and disk resizing

**Hosting VM resources** shows the actual libvirt resources, not just desired
values. Back up the hosting VM and its guest disks before resizing.

1. Request host shutdown and type `shutdown <host-name>`. This stops the cluster
   and interrupts its guests. Refresh status until the host is **shut off**;
   the UI never force-powers it off.
2. Set memory and disk sizes in GiB, then select **Resize stopped host** and type
   `resize <host-name>`. Memory changes are persistent for the next boot.
   The disk can only grow. The resize verifies libvirt's resulting sizes and
   then saves them in `lab.yaml`.
3. Use **Start host** and type `start <host-name>`. Wait for SSH and cluster
   recovery. RDP tunnels must be reopened after the restart.
4. If the disk grew, select **Expand host root filesystem** and type
   `expand-filesystem <host-name>`. This grows the partition, LVM physical
   volume, logical volume, and ext4 root filesystem.
5. Run `uv run lab up` / `uv run lab status` to check recovery.

Resizing requires libvirt permissions on the machine running `labd`. It supports
the managed host's single qcow2 `vda` disk in the default storage pool, refuses
snapshots/backing chains and saved states, reserves 2 GiB of physical host memory,
and requires free storage equal to disk growth plus 20 GiB. Root expansion is
restricted to the expected Ubuntu single-PV/single-LV `ubuntu-vg/ubuntu-lv`
ext4 layout on `/dev/vda3`; unsupported layouts fail before modification.

Resizing is staged, not transactional. If a command fails, earlier changes may
already have succeeded. Refresh the actual host resources and retry before
starting it; a grown disk is never shrunk as a rollback. Root expansion is
retryable if only some stages succeeded. Existing guest disks are not resized.
Do not run simultaneous external libvirt operations or restart `labd` while a
resize is in progress.

Desktop session selection is per VM. Open a running RDP VM's **Actions** menu
and choose **Set desktop**. Available choices are:

- **Distro default**: Rocky uses XFCE; Ubuntu desktop uses GNOME
- **XFCE**: explicitly select XFCE
- **GNOME**: available for Ubuntu desktop VMs

Changing a desktop session does not replace the VM disk or change another VM.

Each RDP-configured running VM also has a **Set RDP password** button. The
dashboard shows the VM-specific RDP username (normally `desktop`) and sets
that account password directly inside the guest. The password is sent over the
existing key-authenticated SSH connection and is not written to the audit log
command line.
Microsegmentation policy authoring and live policy testing are planned; the
current segment cards are an overview, not policy controls.

### 2. List guest VMs

```sh
uv run lab vm list
```

This lists project-managed KubeVirt VMs with their status, readiness, IP and
ports. `Running` and `READY True` indicate that the VM is running and ready;
they do not guarantee that its applications or desktop services are ready.
VMs only defined in [lab.yaml](lab.yaml), but not yet created, will not appear.

To start an already-created VM that is stopped:

```sh
uv run lab vm start desk-01  # replace desk-01 with the VM name
uv run lab vm list
```

For command help, use `uv run lab --help` or `uv run lab vm --help`.
For development checks, run `make check`.

### Save work and shut down

Run these commands from the laptop, in the repository root:

Before stopping the outer VM or laptop, stop the switchboard processes with
`Ctrl+C` in their terminals:

- Stop `lab-ui` first.
- Stop `labd`.
- Close RDP sessions or stop RDP tunnels when they are no longer needed.

Then:

1. Save open files in each guest and finish database transactions or other
   application work. Stopping a VM is not a backup or snapshot.
2. List the guests and stop each one that is running. For example:

   ```sh
   uv run lab vm list
   uv run lab vm stop web-01
   uv run lab vm stop db-01
   uv run lab vm stop ubuntu-desktop
   uv run lab vm list
   ```

   Replace the example names with the running guests shown by `lab vm list`.
   Repeat the list command and wait until all guests you stopped show
   `Stopped` before proceeding. Use `lab vm stop`, rather than shutting down
   inside a guest: a VM configured to run may otherwise restart.
3. Shut down the outer VM and wait for `shut off` before shutting down the
   laptop. Replace the name if `outer_vm.name` in [lab.yaml](lab.yaml) differs:

   ```sh
   virsh -c qemu:///system shutdown lab2-20261114-k8s
   virsh -c qemu:///system domstate lab2-20261114-k8s
   ```

   If it does not shut off, investigate rather than forcing it off. These
   direct `virsh` commands do not go through the lab audit logger.

To resume later, run `uv run lab up --start-vm`, then use `uv run lab vm
start <name>` for each guest you want running. `lab up` does not start guests
that were explicitly stopped. A later `lab vm apply` resets each VM's run
state to the value in [lab.yaml](lab.yaml); review those values first.

### Verify a guest image

To download a blueprint's image into `state/cache/` and verify its SHA-256:

```sh
uv run lab image fetch ubuntu-desktop  # replace with a blueprint name
```

The cache is verified again on reuse. **This does not yet change VM
provisioning:** `lab vm apply` still imports independently from the URL
through CDI, so its downloads are not checksum-verified.

### Patch an existing guest

For a running Ubuntu 24.04, Rocky 9 or Rocky 10 guest, from the laptop:

```sh
uv run lab vm patch db-01
```

This waits for cloud-init, updates guest packages over SSH and does not
reboot or replace the disk. Package updates can restart services; back up
important data and choose a suitable maintenance window first. Ubuntu reports
if `/run/reboot-required` exists; on Rocky, check reboot requirements separately.
Restart the VM explicitly when appropriate. This does not update the base image
or other VMs.

### Test the experimental image builder

The first builder stage supports **ubuntu-server only**. It creates private,
timestamped QCOW2 files in the outer VM, not container images. It does not
publish to a registry or change `lab vm apply`; the results have not yet been
tested through KubeVirt and should not be used for production VMs. A disposable
QEMU boot and cloud-init test passed for the Ubuntu server base and patched
disk. The separate CDI import checksum issue described above remains open.

On the laptop, from the repository root:

```sh
uv run lab status --install-image-tools
uv run lab image build-base ubuntu-server
uv run lab image list ubuntu-server
uv run lab image verify ubuntu-server base
uv run lab image patch ubuntu-server
uv run lab image list ubuntu-server
uv run lab image verify ubuntu-server latest
# Verify a previous version using its timestamp printed by the list command:
uv run lab image verify ubuntu-server 20261125T120117656855Z
```

Replace the example timestamp with one from your own list. The base build
checks the pinned download, expands a copy to 10 GiB, installs the guest agent
and SSH server, updates packages and removes instance-specific data. Patching
copies and updates that base; it does not modify the base or existing VMs.
Both steps verify the new disk and record its SHA-256 and source in a manifest.
Each successful build advances the local `latest` pointer; rebuilding the
base also advances `base`. Old versions remain on the outer VM and consume
disk space. Builds require network access, nested KVM, and several GiB of free
space; they can take several minutes. If a build is interrupted or loses its
SSH connection, it can leave a workspace and build lock. Inspect the outer VM
and confirm no build is still running before removing either.

## Where to start

| Folder | Contents |
| --- | --- |
| [requirements/](requirements/) | What v2 must do, in what order, and what we learned from v1 |
| [design/](design/) | Proposed repository structure and architecture for the solution |
| [src/lab/](src/lab/) | The Python package behind the `lab` CLI — all logic lives here |
| [tests/](tests/) | pytest suite, run via `make check` |
| `state/` (gitignored) | Local runtime state — `state/secrets/` (keys, kubeconfig, passwords), `state/cache/` (downloaded images), `state/logs/` (audit log of every external command) — never committed |

## Provision and access the outer VM

```sh
uv run lab provision   # idempotent: creates the outer VM from lab.yaml, or reports it
```

SSH to the outer VM (`lab ssh` will wrap this in phase 2). Its IP is a DHCP
lease that can change after any restart, so discover it — never hardcode it:

```sh
VM_NAME=lab2-20261114-k8s   # outer_vm.name in lab.yaml
VM_IP=$(virsh -c qemu:///system domifaddr "$VM_NAME" --source lease |
  awk '$3 == "ipv4" { split($4, a, "/"); print a[1]; exit }')
ssh -i "state/secrets/${VM_NAME}_ed25519" -o IdentitiesOnly=yes \
  -o "UserKnownHostsFile=state/secrets/${VM_NAME}_known_hosts" \
  "labadmin@$VM_IP"
```

Login is key-only (the key is generated into `state/secrets/` by `lab
provision`); the account has passwordless sudo and no usable password.

## Desktop RDP

The VMs run under KubeVirt in Kubernetes pods; RDP connects to a **desktop
guest VM**, not directly to a container. Only VMs with an `rdp` entry in
[lab.yaml](lab.yaml) are selected.

**Current limitation:** the Ubuntu desktop has been accessed over RDP after
manual fixes, but provisioning a fresh VM with the updated blueprint and
restarting it have not yet been tested end-to-end. The existing VM importer
downloads images directly through CDI without checking the blueprint's
SHA-256; do not rely on that value as verification. A definition in
`lab.yaml` alone does not create a VM.

### Ubuntu GNOME desktop

The `ubuntu-desktop` definition uses Ubuntu 24.04 with the standard Ubuntu
GNOME desktop and xrdp, 4 vCPUs, 8 GiB RAM, 40 GiB disk and local port
`13390`. It starts with `run: false`; change that to `true` in
[lab.yaml](lab.yaml) if it should also start automatically after later applies.

**Before applying:** `lab vm apply` reconciles **every** VM in `lab.yaml`,
including its `run` value. For example, it stops `desk-01` if that VM is
running while its definition says `run: false`. Review the run states against
`uv run lab vm list` and adjust them before applying. Ensure the outer VM has
enough free CPU, memory and disk for the additional desktop.

Run on the laptop, from the repository root:

```sh
uv run lab vm apply
uv run lab vm start ubuntu-desktop
uv run lab vm list
```

While the VM is `Provisioning`, check its image import progress from the
laptop with this temporary troubleshooting command:

```sh
uv run python - <<'PY'
from lab.cluster import Cluster
from lab.config import load_config

cluster = Cluster(load_config().outer_vm)
result = cluster.rsh(
    "sudo k3s kubectl get datavolume ubuntu-desktop-root -n mgmt -o wide",
    "inspect Ubuntu desktop image import",
)
print(result.stdout, end="")
PY
```

The `PROGRESS` column is the CDI image import percentage, not the progress of
the entire desktop installation. This command uses the lab's audit-logged SSH
runner. For another VM, replace the DataVolume name and namespace.

Once the VM is running and has an IP, check first-boot installation:

```sh
uv run lab ssh ubuntu-desktop -- sudo cloud-init status --wait
```

Cloud-init does not report an overall completion percentage. To watch the
installation while the command above is waiting, open a second laptop terminal
in the repository root and run:

```sh
uv run lab ssh ubuntu-desktop -- sudo tail -n 0 -f /var/log/cloud-init-output.log
```

Press `Ctrl+C` to stop watching; installation continues. A percentage shown in
the log applies to that individual download or operation, not the entire
installation.

Proceed only if cloud-init reports `status: done`. If it reports an error, use
`uv run lab ssh ubuntu-desktop -- sudo cloud-init status --long` for details.
During package installation, systemd may report that `colord`,
`gnome-remote-desktop` or `speech-dispatcher` users do not yet exist. If
cloud-init finishes successfully, check for incomplete packages with
`uv run lab ssh ubuntu-desktop -- sudo dpkg --audit`; no output indicates no
packages were reported by that check.
Then set a password for the separate, initially locked `desktop` account and
open its loopback tunnel:

```sh
uv run lab vm set-password ubuntu-desktop
uv run lab rdp ubuntu-desktop
xfreerdp3 /v:127.0.0.1:13390 /u:desktop /d: /cert:tofu /bpp:32
```

For this desktop, FreeRDP 2.11.5 (`xfreerdp`, from `freerdp2-x11` on Ubuntu)
was verified to resize dynamically. FreeRDP 3.32.2 (`xfreerdp3`) disconnected
when resizing in this lab. With trust-on-first-use, verify the certificate
fingerprint on first connection against the guest over SSH:

```sh
uv run lab ssh ubuntu-desktop -- sudo openssl x509 -in /etc/xrdp/cert.pem -noout -fingerprint -sha256
```

Select **Xorg** if the xrdp login screen asks for a session, and log in as
`desktop` with the password you set. SSH remains key-only. Log out of the
graphical console session before using RDP, or vice versa.

### Rocky desktop and all-desktop tunnels

Once an RDP-configured desktop VM has been created and is running, its desktop
account needs a password. For `desk-01`, set it interactively on first use:

```sh
uv run lab vm set-password desk-01
```

Open loopback tunnels for all configured, running desktops, or just one:

```sh
uv run lab rdp --all
# Or: uv run lab rdp desk-01
```

The command prints the local port and user for each tunnel. For the `desk-01`
settings in [lab.yaml](lab.yaml), connect from the laptop with FreeRDP:

```sh
xfreerdp3 /v:127.0.0.1:13389 /u:desktop /d: /cert:tofu /bpp:32
```

Use the printed port and user for other desktops. `--all` reports stopped or
unreachable desktops without starting them and returns a nonzero status if any
cannot be opened. Each desktop needs a unique `rdp.local_port`. Tunnels bind
only to the laptop's loopback interface and must be reopened after a restart.

Opening a tunnel waits up to 30 seconds for authenticated guest SSH and the
guest's loopback RDP listener. A VM can be `Running` before these services are
ready. If startup takes longer, retry shortly; this does not start a stopped
VM or restart guest services. The switchboard reports readiness timeouts and
SSH failures as readable errors rather than unhandled HTTP 500 tracebacks.
Restart existing `labd` and `lab-ui` processes after updating this code.

## Status

- [x] Phase 0 — requirements and structure defined (this branch)
- [x] Phase 1 — foundation: outer VM + K3s + KubeVirt, one health command
      (`lab provision`, `lab status`, `lab up`)
- [ ] Phase 2 — VM lifecycle and SSH implemented; Ubuntu desktop and RDP
      tunnels need end-to-end validation
- [ ] Phase 3 — microsegmentation: NetworkPolicy test harness on guest traffic
- [x] Phase 4 — switchboard core: authenticated loopback web UI for health,
      inventory, VM actions and RDP/SSH access

See [STATUS.md](STATUS.md) for the latest implementation checkpoint and resume
steps, [requirements/00-vision.md](requirements/00-vision.md) for scope and
[design/00-proposed-structure.md](design/00-proposed-structure.md) for the plan.
The first UI/control-plane deployment split is documented in
[design/10-ui-control-plane-separation.md](design/10-ui-control-plane-separation.md).

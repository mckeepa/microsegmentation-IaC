# Implementation Checkpoint — 2026-11-14

## Guest image verification — in progress

- `lab image fetch <blueprint>` downloads and SHA-256-verifies an image in the
  local cache and verifies cached files again on reuse.
- **Still pending:** make CDI import those verified bytes. `lab vm apply`
  currently downloads independently inside the cluster and is not verified;
  running `lab image fetch` does not change that. Existing VM disks have not
  been modified.
- The installed CDI supports HTTP source checksums, but a server-side dry run
  confirmed the installed KubeVirt VM template rejects the checksum field.
  A safe implementation must use a supported import path and preserve existing
  disks rather than adding the field to the existing VM template.

## VM image build requirements — 2026-11-25

- `lab vm patch <name>` updates packages on an existing running Ubuntu 24.04,
  Rocky 9 or Rocky 10 guest over SSH, without rebooting or replacing its disk.
  The user reports that patching a running VM is working.
- **Pending (FR-2.7–2.10):** Build a reusable base image with the software
  needed for each VM variant, then create patched images from that base.
  Give each successful build an immutable date-and-time version and keep
  previous versions. `latest` selects the most recent verified build; lab
  configuration can instead select an earlier timestamped version.
- The user selected container images in a local registry, with the build
  workflow running in the outer lab VM. Patching must update the guest disk,
  not merely the container filesystem. The registry does not yet exist.
- The outer VM has guestfs, qemu-utils and isc-dhcp-client installed. `lab
  status` checks these optional tools; `lab status --install-image-tools`
  installs or updates them in the outer VM.
- An experimental `ubuntu-server` disk builder creates a timestamped base and
  patched copy, local base/latest pointers and SHA-256 provenance. A disposable
  boot test found the initial resize strategy renumbered partitions and broke
  GRUB; those invalid test images were removed. The corrected strategy preserves
  partition numbers. Both the corrected base and patched image booted and
  completed cloud-init in disposable QEMU tests; KubeVirt provisioning has not
  been tested.
- **Still pending:** desktop and Rocky builds, publishing disk images as OCI
  images to the local registry, version selection for new VMs and safe
  checksum-verified CDI provisioning. These local disks are not selectable by
  `lab vm apply`.
- Record each new VM's resolved image version and checksum. Keep secrets and
  instance-specific settings out of images. Selecting a different image does
  not patch or silently replace existing VM disks.
- Instructions for the experimental local build and patch commands are in the
  README. Registry publishing and VM image selection instructions remain pending.

## Switchboard requirement — 2026-11-25

- **Implemented core (FR-5.1–5.6):** `lab-ui` starts an authenticated,
  loopback-only switchboard using the existing VM and cluster Python modules.
  It shows lab health, VM blueprint/distro/desktop metadata, inventory, import
  state, SSH commands, RDP tunnels, fixed/resizable/smart RDP command modes,
  per-VM desktop selection and start/stop/restart actions. Segment cards provide
  the microsegmentation dashboard scaffold; policy authoring remains pending.
- **Pending (FR-5.4):** Show each VM's image import phase and percentage during
  provisioning, plus progress for other long-running tasks where available.
  Show the state when a percentage is unavailable, and distinguish image
  import progress from overall desktop installation. The switchboard has not
  yet been implemented.

## Update — 2026-11-21

- Added a Rocky desktop blueprint, a `desk-01` definition, and `lab rdp --all`
  for RDP-configured VMs. Stopped or unreachable VMs are reported, not started.
- The new desktop and tunnels have **not** been tested end-to-end. The existing
  CDI HTTP importer does not verify the blueprint image SHA-256.

Branch `v2-20261114`. This is the resume point after a deliberate stop (laptop
shutdown). The lab was **healthy and all verifications below passed** when the
outer VM was shut down.

## Resume in two commands

```sh
uv run lab up --start-vm   # starts the outer VM, waits for SSH + pod recovery, prints health
uv run lab vm list         # inspect guest states
```

In separate terminals, start the split applications:

```sh
uv run labd
uv run lab-ui
```

VMs explicitly stopped before shutdown remain stopped; start each desired
guest with `uv run lab vm start <name>`. See the README's shutdown procedure.

If anything fails, `lab status` ends with a `NEXT:` hint.

## Where the implementation is up to

| Phase | State |
| --- | --- |
| 0 — requirements/design | Done ([requirements/](requirements/), [design/](design/)) |
| 1 — foundation | **Done and verified**: `lab provision` (outer VM + K3s v1.36.5+k3s1 + Cilium 1.20.4 + KubeVirt v1.9.1 + CDI v1.66.1), `lab status`, `lab up` (verified with a real outer-VM restart) |
| 2 — VM lifecycle | **Core done and verified**: blueprints (`ubuntu-server`, `rocky-server`, `rocky-desktop`, `ubuntu-desktop`), `lab vm apply/list/start/stop/restart/delete`, `lab ssh <vm>`, per-VM desktop session selection and RDP account/password actions. Verified: `lab ssh web-01` and `lab ssh db-01`; desktop blueprints and RDP image access exist. **Remaining**: `lab vm console`, image registry and immutable version selection |
| 3 — microsegmentation | Not started. First task: the phase gate — prove Cilium enforces NetworkPolicy on guest traffic (FR-4.2) |
| 4 — switchboard web UI | **Separate deployable packages implemented**: `src/labd` is the API process and `src/lab_ui` is the static UI process, each with its own config file (`labd.yaml` and `lab-ui.yaml`). VM health/inventory, lifecycle, RDP/SSH and repair actions are exposed through the API; image-import percentages and live policy controls remain pending |

## Live state at shutdown

- Outer VM `lab2-20261114-k8s` (8 vCPU / 32 GiB / 150 GiB) is shut off.
- All guests are stopped: `web-01`, `db-01`, `desk-01` and `ubuntu-desktop`.
- Guest and outer-VM state is recovered with `lab up --start-vm`; DHCP IPs
  are rediscovered, never hardcoded.
- `state/` holds all keys/kubeconfig/audit-logs (gitignored, survives reboot).
- v1 lab is fully torn down; `main` is reference-only.

## Next work items (in order)

1. `rocky-desktop` blueprint (XFCE + xrdp) + `lab rdp desk-01` tunnel +
   `lab vm set-password`; re-enable desk-01 in lab.yaml.
2. Phase-3 gate: apply a deny policy between segments and prove allowed/denied
   flows with real guest traffic (`lab policy apply/test`, FR-4).
3. `lab vm console` (needs virtctl on the host or via outer VM).
4. Switchboard policy controls and live import percentages (`lab-ui`, FR-5).

## Notes and gotchas discovered this session (already fixed in code)

- Autoinstall's final reboot leaves the domain shut off; `wait_for_ssh`
  restarts it and (only in that flow) drops the installer's transient SSH host
  key ([host.py](src/lab/host.py)).
- CDI does not know K3s's `local-path` provisioner: its StorageProfile needs
  `claimPropertySets` (access mode) or every DataVolume fails with
  `ErrClaimNotValid`; `install_cdi` now patches it ([cluster.py](src/lab/cluster.py)).
- Guest SSH is a ProxyCommand jump through the outer VM to the launcher pod IP;
  masquerade only forwards ports declared in lab.yaml. Note for phase 3:
  NetworkPolicies will affect this path (it rides the pod network) — expect to
  move to a virtctl/API-server path when policies land.

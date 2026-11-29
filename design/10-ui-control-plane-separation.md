# UI and control-plane separation

Status: implemented for the first split.

## Components

The source layout is:

```text
src/labd/      Control-plane application package
src/lab_ui/    Switchboard UI application package
src/lab/       Shared lab domain modules used by the CLI and labd
labd.yaml      labd-only deployment configuration
lab-ui.yaml    UI-only deployment configuration
```

### `labd` control plane

The control-plane package is [src/labd/app.py](/home/paul/repos/microsegmentation-IaC/src/labd/app.py).
It owns lab operations and exposes loopback HTTP endpoints. Start it with:

```sh
uv run labd
```

The listener is `127.0.0.1:8766`.

The control plane owns:

- VM inventory and lifecycle
- Cluster health
- RDP and SSH task entry points
- Guest password, RDP session and desktop fixes
- Ownership-marker and same-name resource guards
- External-command audit logging
- The lab switchboard password

The control plane must not serve presentation assets or contain browser-specific
layout logic.

### `lab-ui` switchboard UI

The UI package is [src/lab_ui/app.py](/home/paul/repos/microsegmentation-IaC/src/lab_ui/app.py)
plus static assets under [src/lab_ui/static/](/home/paul/repos/microsegmentation-IaC/src/lab_ui/static).

Start it with:

```sh
uv run lab-ui
```

The listener is `127.0.0.1:8765`.

The UI owns:

- Login page
- HTML shell
- CSS
- Browser JavaScript
- Browser authentication session
- User feedback and menus

The UI must not call `virsh`, `kubectl`, SSH or guest-fix modules directly. It
proxies `/api/*` requests to `labd` on `127.0.0.1:8766`.

## Deploy separately

Development and the initial split use one repository but two processes:

```text
Terminal 1: uv run labd
Terminal 2: uv run lab-ui
```

Browser:

```text
http://127.0.0.1:8765/
```

Control-plane API:

```text
http://127.0.0.1:8766/api/...
```

Both listeners bind loopback only. The UI process depends on `labd`; if `labd`
is unavailable, API operations return a connection error and remain visible in
the UI feedback area.

## API boundary

Example operations:

```text
GET  /api/v1/health
GET  /api/v1/vms
POST /api/v1/vms/{name}/actions/start
POST /api/v1/vms/{name}/actions/stop
POST /api/v1/vms/{name}/actions/rdp
POST /api/v1/vms/{name}/actions/repair
POST /api/v1/jobs/{job_id}/cancel
```

The current implementation uses `/api/health`, `/api/vms`, `/api/fixes`,
`/api/account` and `/api/vms/{name}/...`. These routes are the initial
boundary and should remain stable while migration to `/api/v1/...` is added.

## CLI relationship

The CLI is not yet an HTTP client. It continues to call shared domain modules
directly. The intended migration is:

```text
lab vm start web-01
  -> labd POST /api/v1/vms/web-01/actions/start
```

The next split should extract asynchronous job state. Mutating APIs should then
return `202 Accepted` plus a job ID, and the UI/CLI should poll job status.

## Bootstrap boundary

Outer-VM provisioning remains in [src/lab/host.py](/home/paul/repos/microsegmentation-IaC/src/lab/host.py)
and [src/lab/cluster.py](/home/paul/repos/microsegmentation-IaC/src/lab/cluster.py).
It is intentionally not part of the UI/control-plane split.

Host bootstrap commands remain:

```sh
uv run lab provision
uv run lab up --start-vm
uv run lab status
```

## Deployment configuration

Runtime settings use two separate files:

- [lab-ui.yaml](/home/paul/repos/microsegmentation-IaC/lab-ui.yaml)
- [labd.yaml](/home/paul/repos/microsegmentation-IaC/labd.yaml)

Use `LAB_UI_CONFIG=/absolute/path/to/ui.yaml` or
`LABD_CONFIG=/absolute/path/to/labd.yaml` for host-specific deployment.

The UI file configures:

- UI bind host and port
- UI-to-`labd` URL
- Optional bearer token and CA certificate for `labd`
- UI password file

The labd file configures:

- `labd` bind host and port
- `labd` username and password file
- Lab YAML and shared state directory
- Kubernetes transport, kubeconfig and context
- Configured outer-VM SSH endpoint, key and known-hosts file

Example remote deployment:

`lab-ui.yaml`:

```yaml
host: 0.0.0.0
port: 8765
labd_url: https://labd.internal:8766
labd_verify_tls: true
labd_ca_cert: /etc/lab/tls/labd-ca.pem
labd_token: ""
username: lab
password_file: /etc/lab/secrets/ui-password
```

`labd.yaml`:

```yaml
host: 0.0.0.0
port: 8766
username: lab
password_file: /etc/lab/secrets/labd-password
lab_yaml: /etc/lab/lab.yaml
state_dir: /var/lib/lab
kubernetes:
  transport: kubeconfig
  kubeconfig: /etc/lab/secrets/kubeconfig.yaml
  context: lab
  kubectl: kubectl

outer_ssh:
  host: 192.168.122.57
  user: labadmin
  key: /etc/lab/secrets/outer_ed25519
  known_hosts: /etc/lab/secrets/outer_known_hosts
```

With `kubernetes.transport: ssh`, Kubernetes operations continue through the
outer VM's existing `sudo k3s kubectl` path. With `kubeconfig`, local
`kubectl --kubeconfig <path> --context <context>` operations run directly,
while host/bootstrap operations that require virsh or outer-VM shell commands
remain on the bootstrap host.

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from fastapi.testclient import TestClient

from lab.config import load_config
from lab.host import ProvisionError
from lab.run import CommandError
from lab_ui import app as ui_app
from labd import app as labd_app


def test_switchboard_requires_auth(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    client = TestClient(ui_app.app)
    assert client.get("/", follow_redirects=False).status_code == 303
    assert client.get("/login").status_code == 200


def test_switchboard_dashboard_accepts_stored_password(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    password = ui_app._web_password()
    client = TestClient(ui_app.app)
    response = client.get("/", auth=("lab", password))
    assert response.status_code == 200
    assert "Microsegmentation Lab" in response.text
    assert "/ui/app.js" in response.text
    app_js = client.get("/ui/app.js", auth=("lab", password))
    assert app_js.status_code == 200
    assert "RDP command" in app_js.text
    assert "Set RDP password" in app_js.text
    assert "Resizable window" in app_js.text
    assert "Fixed size" in app_js.text
    assert "Fix RDP" in app_js.text
    assert "Update and patch packages" in app_js.text
    assert 'class="vm-actions"' in app_js.text
    assert "Install XFCE RDP fallback" in app_js.text
    assert "Reset password" in response.text
    assert "RDP username" in response.text
    assert "Set RDP password" in response.text
    assert "Fix RDP on running desktops" in response.text
    assert "Install XFCE fallback on running desktops" in response.text


def test_switchboard_account_reports_username(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    password = labd_app.get_password()
    client = TestClient(labd_app.app)
    response = client.get("/api/account", auth=("lab", password))
    assert response.status_code == 200
    assert response.json() == {"username": "lab"}


def test_switchboard_password_reset(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    old_password = labd_app.get_password()
    client = TestClient(labd_app.app)
    response = client.post(
        "/api/account/password",
        auth=("lab", old_password),
        data={"password": "a-new-password-123"},
    )
    assert response.status_code == 200
    assert response.json()["username"] == "lab"
    assert (tmp_path / "secrets" / "web_password").read_text() == "a-new-password-123"


def test_rdp_command_is_copyable() -> None:
    assert ui_app.rdp_command("127.0.0.1:13389", "desktop") == (
        "xfreerdp3 /v:127.0.0.1:13389 /u:desktop /d: /cert:tofu /bpp:32 /size:1280x800"
    )


def test_rdp_command_supports_fixed_and_resizable_modes() -> None:
    assert labd_app.rdp_command("127.0.0.1:13390", "desktop", "fixed", "1440x900") == (
        "xfreerdp3 /v:127.0.0.1:13390 /u:desktop /d: /cert:tofu /bpp:32 /size:1440x900"
    )
    assert labd_app.rdp_command("127.0.0.1:13390", "desktop", "resizable") == (
        "xfreerdp3 /v:127.0.0.1:13390 /u:desktop "
        "/d: /cert:tofu /bpp:32 /dynamic-resolution /smart-sizing"
    )


def test_vm_password_rejects_short_password(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    password = labd_app.get_password()
    client = TestClient(labd_app.app)
    response = client.post(
        "/api/vms/ubuntu-desktop/password",
        auth=("lab", password),
        data={"password": "short"},
    )
    assert response.status_code == 400


@pytest.fixture
def rdp_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[TestClient, Mock, Mock]:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    config = load_config()
    monkeypatch.setattr(labd_app, "cluster_and_config", lambda: (config, Mock()))
    inventory = Mock(
        return_value=[
            {
                "name": "ubuntu-desktop",
                "segment": "mgmt",
                "instance_status": "Running",
                "ip": "10.0.0.1",
            }
        ]
    )
    monkeypatch.setattr(labd_app.vms, "vm_inventory", inventory)
    tunnel = Mock()
    monkeypatch.setattr(labd_app, "open_rdp_tunnel", tunnel)
    client = TestClient(labd_app.app)
    client.auth = ("lab", labd_app.get_password())
    return client, tunnel, inventory


def test_rdp_api_preserves_success_response(rdp_api: tuple[TestClient, Mock, Mock]) -> None:
    client, tunnel, _ = rdp_api
    response = client.post("/api/vms/ubuntu-desktop/rdp")
    assert response.status_code == 200
    assert response.json() == {
        "endpoint": "127.0.0.1:13390",
        "user": "desktop",
        "command": labd_app.rdp_command("127.0.0.1:13390", "desktop"),
    }
    tunnel.assert_called_once()


@pytest.mark.parametrize("phase", ["Pending", "Stopped"])
def test_rdp_api_rejects_nonrunning_guest_with_ip(
    rdp_api: tuple[TestClient, Mock, Mock], phase: str
) -> None:
    client, tunnel, inventory = rdp_api
    inventory.return_value[0]["instance_status"] = phase
    assert client.post("/api/vms/ubuntu-desktop/rdp").status_code == 409
    tunnel.assert_not_called()


def test_rdp_api_reports_readiness_timeout(rdp_api: tuple[TestClient, Mock, Mock]) -> None:
    client, tunnel, _ = rdp_api
    tunnel.side_effect = ProvisionError("desktop not ready after 30s; retry shortly")
    response = client.post("/api/vms/ubuntu-desktop/rdp")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert "desktop not ready" in response.json()["detail"]


def test_rdp_api_reports_tunnel_failure(rdp_api: tuple[TestClient, Mock, Mock]) -> None:
    client, tunnel, _ = rdp_api
    tunnel.side_effect = CommandError("open RDP tunnel failed: Connection closed")
    response = client.post("/api/vms/ubuntu-desktop/rdp")
    assert response.status_code == 502
    assert response.json()["detail"] == "open RDP tunnel failed: Connection closed"


def test_rdp_api_validates_size_before_opening_tunnel(
    rdp_api: tuple[TestClient, Mock, Mock],
) -> None:
    client, tunnel, _ = rdp_api
    response = client.post("/api/vms/ubuntu-desktop/rdp", data={"size": "invalid"})
    assert response.status_code == 400
    tunnel.assert_not_called()


def test_vm_patch_starts_job_and_prevents_duplicates(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    labd_app.PATCH_JOBS.clear()
    cluster = Mock()
    config = load_config()
    monkeypatch.setattr(labd_app, "cluster_and_config", lambda: (config, cluster))
    executor = Mock()
    monkeypatch.setattr(labd_app, "PATCH_EXECUTOR", executor)
    patch = Mock(return_value=0)
    monkeypatch.setattr(labd_app, "patch_vm", patch)
    client = TestClient(labd_app.app)
    client.auth = ("lab", labd_app.get_password())
    assert client.post("/api/vms/not-configured/patch").status_code == 404
    executor.submit.assert_not_called()
    response = client.post("/api/vms/ubuntu-desktop/patch")
    assert response.status_code == 202
    assert client.post("/api/vms/ubuntu-desktop/patch").status_code == 409
    job = executor.submit.call_args.args
    job[0](*job[1:])
    response = client.get("/api/vms/ubuntu-desktop/patch")
    assert response.json()["state"] == "succeeded"
    assert "no reboot" in response.json()["message"]
    patch.assert_called_once()
    labd_app.PATCH_JOBS.clear()


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (23, "exit 23"),
        (ProvisionError("guest is not running"), "guest is not running"),
        (RuntimeError("unexpected failure"), "check labd output"),
    ],
)
def test_vm_patch_job_reports_failures(monkeypatch, tmp_path, outcome, message) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    labd_app.PATCH_JOBS.clear()
    config = load_config()
    vm = next(vm for vm in config.vms if vm.name == "ubuntu-desktop")
    operation = (
        Mock(side_effect=outcome) if isinstance(outcome, Exception) else Mock(return_value=outcome)
    )
    monkeypatch.setattr(labd_app, "patch_vm", operation)
    labd_app._patch_guest(vm.name, Mock(), vm)
    assert labd_app.PATCH_JOBS[vm.name]["state"] == "failed"
    assert message in labd_app.PATCH_JOBS[vm.name]["message"]
    labd_app.PATCH_JOBS.clear()


@pytest.mark.parametrize(
    ("method", "path", "timeout"),
    [
        ("POST", "/api/vms/ubuntu-desktop/rdp", 60.0),
        ("POST", "/api/host/resize", 360.0),
        ("POST", "/api/definitions/vms/test/apply", 360.0),
        ("GET", "/api/vms", 30.0),
        ("GET", "/api/health", 30.0),
        ("GET", "/api/definitions", 5.0),
    ],
)
def test_ui_proxy_allows_rdp_readiness_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, method: str, path: str, timeout: float
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    upstream = Mock()
    upstream.request = AsyncMock(
        return_value=httpx2.Response(
            503,
            json={"detail": "desktop not ready"},
            headers={"Retry-After": "5"},
        )
    )
    context = Mock()
    context.__aenter__ = AsyncMock(return_value=upstream)
    context.__aexit__ = AsyncMock(return_value=False)
    client_factory = Mock(return_value=context)
    monkeypatch.setattr(ui_app.httpx2, "AsyncClient", client_factory)
    response = TestClient(ui_app.app).request(method, path, auth=("lab", ui_app.get_password()))
    assert client_factory.call_args.kwargs["timeout"] == timeout
    assert response.status_code == 503
    assert response.json() == {"detail": "desktop not ready"}
    assert response.headers["retry-after"] == "5"


def test_ui_proxy_requires_auth_and_rejects_cross_origin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    client = TestClient(ui_app.app)
    assert client.put("/api/blueprints/test").status_code == 401
    assert (
        client.put(
            "/api/blueprints/test",
            auth=("lab", ui_app.get_password()),
            headers={"Origin": "https://example.invalid"},
        ).status_code
        == 403
    )


@pytest.mark.parametrize(
    ("error", "status", "detail"),
    [
        (httpx2.ReadTimeout(""), 504, "timed out while requesting /api/vms"),
        (httpx2.ConnectError("Connection refused"), 502, "Cannot reach the control plane"),
    ],
)
def test_ui_proxy_reports_refresh_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: Exception, status: int, detail: str
) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    upstream = Mock()
    upstream.request = AsyncMock(side_effect=error)
    context = Mock()
    context.__aenter__ = AsyncMock(return_value=upstream)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(ui_app.httpx2, "AsyncClient", Mock(return_value=context))
    response = TestClient(ui_app.app).get("/api/vms", auth=("lab", ui_app.get_password()))
    assert response.status_code == status
    assert detail in response.json()["detail"]


def test_dashboard_refresh_behavior() -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for dashboard JavaScript regression tests")
    result = subprocess.run(
        [node, "--test", str(Path(__file__).with_name("ui_refresh.test.cjs"))],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr

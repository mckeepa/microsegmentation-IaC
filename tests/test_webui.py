from fastapi.testclient import TestClient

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

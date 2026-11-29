from fastapi.testclient import TestClient

from lab import webui


def test_switchboard_requires_auth(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    client = TestClient(webui.app)
    assert client.get("/", follow_redirects=False).status_code == 303
    assert client.get("/login").status_code == 200


def test_switchboard_dashboard_accepts_stored_password(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    password = webui._web_password()
    client = TestClient(webui.app)
    response = client.get("/", auth=("lab", password))
    assert response.status_code == 200
    assert "Microsegmentation Lab" in response.text
    assert "Reset password" in response.text
    assert "Start" in response.text
    assert "RDP username" in response.text
    assert "Set RDP password" in response.text
    assert "RDP command" in response.text
    assert "Fix RDP" in response.text
    assert "Fix RDP on running desktops" in response.text
    assert "Install XFCE RDP fallback" in response.text
    assert "Install XFCE fallback on running desktops" in response.text


def test_switchboard_account_reports_username(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    password = webui._web_password()
    client = TestClient(webui.app)
    response = client.get("/api/account", auth=("lab", password))
    assert response.status_code == 200
    assert response.json() == {"username": "lab"}


def test_switchboard_password_reset(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    old_password = webui._web_password()
    client = TestClient(webui.app)
    response = client.post(
        "/api/account/password",
        auth=("lab", old_password),
        data={"password": "a-new-password-123"},
    )
    assert response.status_code == 200
    assert response.json()["username"] == "lab"
    assert (tmp_path / "secrets" / "web_password").read_text() == "a-new-password-123"


def test_rdp_command_is_copyable() -> None:
    assert webui.rdp_command("127.0.0.1:13389", "desktop") == (
        "xfreerdp3 /v:127.0.0.1:13389 /u:desktop /d: /cert:tofu /bpp:32"
    )


def test_vm_password_rejects_short_password(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LAB_STATE_DIR", str(tmp_path))
    password = webui._web_password()
    client = TestClient(webui.app)
    response = client.post(
        "/api/vms/ubuntu-desktop/password",
        auth=("lab", password),
        data={"password": "short"},
    )
    assert response.status_code == 400

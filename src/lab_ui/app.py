"""Switchboard UI deployable."""

import base64
import os
import secrets
from hmac import compare_digest
from pathlib import Path

import httpx2
import uvicorn
from fastapi import FastAPI, Form, HTTPException
from fastapi import Request as FastAPIRequest
from fastapi import Response as FastAPIResponse
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.requests import Request

from lab.config import load_ui_config

UI_CONFIG = load_ui_config()
API_USERNAME = UI_CONFIG.username


def get_password() -> str:
    state_override = os.environ.get("LAB_STATE_DIR")
    path = (
        Path(state_override) / "secrets" / "web_password"
        if state_override
        else Path(UI_CONFIG.password_file)
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(secrets.token_urlsafe(32))
        path.chmod(0o600)
    return path.read_text().strip()


def rdp_command(endpoint: str, user: str) -> str:
    return f"xfreerdp3 /v:{endpoint} /u:{user} /d: /cert:tofu /bpp:32 /size:1280x800"


_web_password = get_password

__all__ = ["app", "run_web", "_web_password", "rdp_command"]

UI_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="Microsegmentation Lab Switchboard UI")
app.mount("/ui", StaticFiles(directory=UI_DIR), name="ui")


def ui_authenticated(request: Request) -> bool:
    session = request.cookies.get("lab_session")
    if session and compare_digest(session, get_password()):
        return True
    authorization = request.headers.get("authorization", "")
    if authorization.startswith("Basic "):
        try:
            username, password = (
                base64.b64decode(authorization[6:], validate=True).decode().split(":", 1)
            )
            return username == API_USERNAME and compare_digest(password, get_password())
        except (ValueError, UnicodeDecodeError):
            return False
    return False


@app.get("/api/account")
def account() -> dict[str, str]:
    return {"username": API_USERNAME}


@app.post("/api/account/password")
def reset_ui_password(request: Request, password: str = Form()) -> dict[str, str]:
    session = request.cookies.get("lab_session")
    if not session or not compare_digest(session, get_password()):
        raise HTTPException(401, "Invalid credentials")
    if len(password) < 12:
        raise HTTPException(400, "Password must be at least 12 characters")
    path = Path(UI_CONFIG.password_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(password)
    path.chmod(0o600)
    return {"username": API_USERNAME, "message": "Password reset. Sign in again."}


@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_control_plane(
    path: str,
    request: FastAPIRequest,
) -> FastAPIResponse:
    """Proxy UI API calls to the separate labd control-plane process."""
    if not ui_authenticated(request):
        raise HTTPException(401, "Invalid credentials")
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "Cross-origin requests are not allowed")
    target = f"{UI_CONFIG.labd_url.rstrip('/')}/api/{path}"
    headers = dict(request.headers)
    headers.pop("host", None)
    headers.pop("cookie", None)
    if UI_CONFIG.labd_token:
        headers["Authorization"] = f"Bearer {UI_CONFIG.labd_token}"
    elif UI_CONFIG.labd_username and UI_CONFIG.labd_password_file:
        password_path = Path(UI_CONFIG.labd_password_file)
        if password_path.is_file():
            credential = f"{UI_CONFIG.labd_username}:{password_path.read_text().strip()}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(credential).decode()
    verify: bool | str = (
        UI_CONFIG.labd_ca_cert if UI_CONFIG.labd_ca_cert else UI_CONFIG.labd_verify_tls
    )
    timeout = 5.0
    if request.method == "POST" and (
        path.startswith("host/") or path.startswith("definitions/vms/") and path.endswith("/apply")
    ):
        timeout = 360.0
    elif request.method == "POST" and path.startswith("vms/") and path.endswith("/rdp"):
        timeout = 60.0
    elif request.method == "GET" and path in {"vms", "health"}:
        timeout = 30.0
    try:
        async with httpx2.AsyncClient(verify=verify, timeout=timeout) as client:
            upstream = await client.request(
                request.method,
                target,
                content=await request.body(),
                headers=headers,
                params=request.query_params,
            )
    except httpx2.TimeoutException as error:
        raise HTTPException(
            504, f"Control plane timed out while requesting /api/{path}; retry shortly."
        ) from error
    except httpx2.RequestError as error:
        raise HTTPException(
            502, f"Cannot reach the control plane for /api/{path}: {error}"
        ) from error
    response_headers = {
        key: value
        for key, value in upstream.headers.items()
        if key.lower() not in {"content-length", "transfer-encoding"}
    }
    return FastAPIResponse(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=response_headers,
    )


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
<p>Username: <strong>{API_USERNAME}</strong></p>
<label>Password<input type="password" name="password" autofocus></label>
<button type="submit">Sign in</button></form></body></html>"""


@app.post("/login")
def login(password: str = Form()) -> Response:
    if not compare_digest(password, get_password()):
        return RedirectResponse("/login?error=1", status_code=303)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        "lab_session",
        get_password(),
        httponly=True,
        samesite="strict",
        max_age=12 * 60 * 60,
    )
    return response


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> Response:
    if not ui_authenticated(request):
        return RedirectResponse("/login", status_code=303)
    return HTMLResponse((UI_DIR / "index.html").read_text())


def run_web() -> int:
    password = get_password()
    print(f"Switchboard UI: http://{UI_CONFIG.host}:{UI_CONFIG.port}")
    print(f"Control plane: {UI_CONFIG.labd_url}")
    print(f"Username: {API_USERNAME}")
    print(f"Password: {password}")
    print("Credentials are stored only in state/secrets/web_password.")
    uvicorn.run(app, host=UI_CONFIG.host, port=UI_CONFIG.port, log_level="info")
    return 0

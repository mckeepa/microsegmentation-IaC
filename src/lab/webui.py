"""Switchboard UI server.

This component serves presentation assets and browser authentication. Control
plane operations are mounted from lab.api rather than implemented here.
"""

import base64
from hmac import compare_digest
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.requests import Request

from lab.api import API_USERNAME, api_app, get_password, rdp_command

_web_password = get_password

UI_DIR = Path(__file__).resolve().parent / "ui"

app = FastAPI(title="Microsegmentation Lab Switchboard UI")
app.mount("/ui", StaticFiles(directory=UI_DIR), name="ui")
app.mount("/api", api_app)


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
    session = request.cookies.get("lab_session")
    cookie_ok = bool(session and compare_digest(session, get_password()))
    basic_ok = False
    authorization = request.headers.get("authorization", "")
    if authorization.startswith("Basic "):
        try:
            username, password = base64.b64decode(authorization[6:]).decode().split(":", 1)
            basic_ok = username == API_USERNAME and compare_digest(password, get_password())
        except (ValueError, UnicodeDecodeError):
            basic_ok = False
    if not cookie_ok and not basic_ok:
        return RedirectResponse("/login", status_code=303)
    return HTMLResponse((UI_DIR / "index.html").read_text())


def run_web(host: str = "127.0.0.1", port: int = 8765) -> int:
    password = get_password()
    print(f"Switchboard UI: http://{host}:{port}")
    print(f"Username: {API_USERNAME}")
    print(f"Password: {password}")
    print("Credentials are stored only in state/secrets/web_password.")
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0

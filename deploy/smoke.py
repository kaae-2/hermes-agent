"""Runs inside the disposable container started by verify.sh."""

import os
from pathlib import Path
import re
import time

import httpx


def ready(url):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            httpx.get(url, timeout=2).raise_for_status()
            return
        except httpx.TransportError:
            time.sleep(0.5)
    raise RuntimeError(f"Service did not start at {url}")


assert os.environ["HERMES_HOME"] == "/opt/data"
assert os.environ["HERMES_DASHBOARD_HOST"] == "0.0.0.0"
gateway = "http://127.0.0.1:8642"
ready(gateway + "/health")
auth = {"Authorization": "Bearer " + os.environ["API_SERVER_KEY"]}
assert httpx.get(gateway + "/v1/models").status_code == 401
assert httpx.get(gateway + "/v1/models", headers=auth).status_code == 200

origin = "http://127.0.0.1:9119"
ready(origin + "/login")
headers = {"Origin": origin, "Sec-Fetch-Site": "same-origin"}
with httpx.Client(base_url=origin, headers=headers) as client:
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/").is_redirect
    login = client.post(
        "/auth/password-login",
        json={
            "provider": "basic",
            "username": "probe",
            "password": os.environ["HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"],
        },
    )
    assert login.status_code == 200 and login.cookies
    assert client.get("/api/auth/me").status_code == 200
    page = client.get("/").raise_for_status()
    dist = Path("/opt/hermes/hermes_cli/web_dist")
    asset = re.search(r'src="(/assets/[\w.-]+\.js)"', (dist / "index.html").read_text())
    assert asset and asset[1] in page.text
    script = client.get(asset[1]).raise_for_status()
    assert (
        script.content and script.content == (dist / asset[1].lstrip("/")).read_bytes()
    )
print("Isolated gateway, authenticated dashboard and served JavaScript passed")

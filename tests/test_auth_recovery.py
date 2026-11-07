import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest

from tests.test_server import make_auth_client

HOST = {"Host": "home.example.com"}
WEB = {"remote_domain": "home.example.com", "allowed_emails": ["you@gmail.com"], "broker_url": "https://auth.example.com"}


@pytest.fixture
def auth_client(monkeypatch):
    monkeypatch.setenv("BROKER_HANDOFF_SECRET", "test-handoff-secret-for-auth-recovery")
    client, _, gate = make_auth_client(web=WEB)
    return client, gate


def callback_url(response):
    return parse_qs(urlsplit(response.headers["Location"]).query)["return_url"][0]


@pytest.mark.parametrize("cookie_state", [None, "another-login"])
def test_bad_state_restarts_without_authenticating_or_approving(auth_client, cookie_state):
    client, gate = auth_client
    if cookie_state:
        client.set_cookie("home_oauth_state", cookie_state, domain="home.example.com")
    ticket = gate.make_grant_ticket()
    client.set_cookie("home_oauth_grant", ticket, domain="home.example.com")
    handoff = jwt.encode({"email": "newuser@gmail.com", "exp": int(time.time()) + 60}, gate.handoff_secret, algorithm="HS256")
    response = client.get("/api/auth/callback", query_string={"state": "old-login", "silver_oauth": handoff}, headers=HOST)
    assert response.status_code == 302
    assert response.headers["Location"] == "/api/auth/login?retry=1"
    assert client.get_cookie("home_session", domain="home.example.com") is None
    assert not gate.email_allowed("newuser@gmail.com")
    assert gate.consume_grant_ticket(ticket)  # Invalid state never redeemed it.


def test_recovery_retries_once_then_shows_actionable_page(auth_client):
    client, _ = auth_client
    response = client.get("/api/auth/callback?state=old", headers=HOST)
    start = client.get(response.headers["Location"], headers=HOST)
    callback = callback_url(start)
    assert parse_qs(urlsplit(callback).query)["retry"] == ["1"]
    client.delete_cookie("home_oauth_state", domain="home.example.com")
    failed = client.get(callback, headers=HOST)
    assert failed.status_code == 400
    assert 'href="/api/auth/login"' in failed.text
    assert "Sign in again" in failed.text
    assert "invalid state" not in failed.text
    assert "Location" not in failed.headers
    assert "no-store" in failed.headers["Cache-Control"]


def test_stale_callback_preserves_existing_session(auth_client):
    client, gate = auth_client
    session = gate.make_session("you@gmail.com")
    client.set_cookie("home_session", session, domain="home.example.com")
    response = client.get("/api/auth/callback?state=old&retry=1", headers=HOST)
    assert response.status_code == 302
    assert response.headers["Location"] == "/"
    assert client.get_cookie("home_session", domain="home.example.com").value == session


@pytest.mark.parametrize("retry,expected_status", [(False, 302), (True, 400)])
def test_invalid_handoff_recovers_without_accepting_identity(auth_client, retry, expected_status):
    client, _ = auth_client
    start = client.get("/api/auth/login" + ("?retry=1" if retry else ""), headers=HOST)
    response = client.get(callback_url(start) + "&silver_oauth=invalid", headers=HOST)
    assert response.status_code == expected_status
    assert "invalid handoff" not in response.text
    assert client.get_cookie("home_session", domain="home.example.com") is None


def test_valid_grant_survives_recovery_and_requires_fresh_verified_login(auth_client):
    client, gate = auth_client
    grant = client.post("/api/auth/grant-start", headers={"Host": "192.168.1.10"}).get_json()
    client.get(grant["login_url"], headers=HOST)
    recovery = client.get("/api/auth/callback?state=stale", headers=HOST)
    start = client.get(recovery.headers["Location"], headers=HOST)
    handoff = jwt.encode({"email": "newuser@gmail.com", "exp": int(time.time()) + 60}, gate.handoff_secret, algorithm="HS256")
    finished = client.get(callback_url(start) + "&silver_oauth=" + handoff, headers=HOST)
    assert finished.status_code == 302
    assert finished.headers["Location"] == "/"
    assert gate.email_allowed("newuser@gmail.com")
    assert client.get_cookie("home_session", domain="home.example.com") is not None
    assert client.get_cookie("home_oauth_grant", domain="home.example.com") is None


@pytest.mark.parametrize("path", ["/api/auth/login", "/api/auth/me", "/api/auth/callback?state=old"])
def test_auth_responses_are_not_cached(auth_client, path):
    client, _ = auth_client
    response = client.get(path, headers=HOST)
    assert "no-store" in response.headers.get("Cache-Control", "")
    assert response.headers.get("Referrer-Policy") == "no-referrer"


def test_concurrent_unauthorized_fetches_start_only_one_login():
    html = (Path(__file__).parents[1] / "static/index.html").read_text()
    helpers = html.split("// ── API helpers", 1)[1].split("async function postCommand", 1)[0]
    script = """
const assert = require('node:assert/strict');
const navigations = [];
global.window = {location: {replace: url => navigations.push(url)}};
global.fetch = async () => ({status: 401});
""" + helpers[helpers.index("\n"):] + """
(async () => {
  await Promise.allSettled([apiFetch('/api/state'), apiFetch('/api/home')]);
  assert.deepEqual(navigations, ['/api/auth/login']);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)

import hashlib
import json
import logging
import socket
import threading
import time
from http.client import HTTPConnection
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from werkzeug.serving import make_server

from tests.test_server import make_auth_client

HOST = {"Host": "home.example.com"}


@pytest.fixture
def auth(monkeypatch, caplog):
    monkeypatch.setenv("BROKER_HANDOFF_SECRET", "test-handoff-secret-for-audit-tests")
    caplog.set_level(logging.INFO)
    client, _, gate = make_auth_client(web={
        "remote_domain": "home.example.com", "broker_url": "https://auth.example.com",
        "allowed_emails": ["you@gmail.com"],
    })
    return client, gate


def events(caplog):
    return [json.loads(r.message) for r in caplog.records if r.name == "homed.auth.audit"]


def begin(client, grant=""):
    response = client.get("/api/auth/login", query_string={"grant": grant}, headers=HOST)
    return parse_qs(urlsplit(response.location).query)["return_url"][0]


def handoff(gate, email="person2@gmail.com", secret=None):
    return jwt.encode({"email": email, "exp": int(time.time()) + 60}, secret or gate.handoff_secret, algorithm="HS256")


@pytest.mark.parametrize("persist", [True, False])
def test_grant_approval_audit_correlates_verified_identity(auth, caplog, monkeypatch, persist):
    client, gate = auth
    if not persist:
        monkeypatch.setattr("homed.auth.os.replace", lambda *args: (_ for _ in ()).throw(OSError("disk unavailable")))
    grant = client.post("/api/auth/grant-start", headers={"Host": "127.0.0.1"}).json["ticket"]
    callback = begin(client, grant)
    token = handoff(gate)
    assert client.get(callback + "&silver_oauth=" + token, headers=HOST).status_code == 302
    records = events(caplog)
    assert [e["event"] for e in records] == ["grant_issued", "login_started", "approval_succeeded", "login_succeeded"]
    fingerprint = hashlib.sha256(grant.encode()).hexdigest()
    assert all(e["grant_id"] == fingerprint for e in records[:3])
    assert records[1]["grant_supplied"] is True
    assert records[2]["verified_email"] == "person2@gmail.com"
    assert records[2]["persistence"] == ("persisted" if persist else "failed")
    assert records[3]["verified_email"] == "person2@gmail.com"
    for secret in (grant, token, parse_qs(urlsplit(callback).query)["state"][0]):
        assert secret not in caplog.text


@pytest.mark.parametrize("reason", ["state mismatch", "invalid or expired handoff"])
def test_callback_rejection_never_trusts_unverified_identity(auth, caplog, reason):
    client, gate = auth
    callback = begin(client)
    if reason == "state mismatch":
        client.delete_cookie("home_oauth_state", domain="home.example.com")
    token = handoff(gate, secret="untrusted-signature-secret-for-testing")
    client.get(callback + "&silver_oauth=" + token, headers=HOST)
    record = events(caplog)[-1]
    assert record == {"event": "callback_rejected", "reason": reason}
    assert "person2@gmail.com" not in caplog.text
    assert token not in caplog.text


@pytest.mark.parametrize("grant", ["", "invalid-grant-secret"])
def test_verified_denial_and_normal_login(auth, caplog, grant):
    client, gate = auth
    callback = begin(client, grant)
    assert client.get(callback + "&silver_oauth=" + handoff(gate), headers=HOST).status_code == 403
    record = events(caplog)[-1]
    assert record["event"] == "login_denied"
    assert record["verified_email"] == "person2@gmail.com"
    assert record["reason"] == "email_not_approved"
    if grant:
        denied = next(e for e in events(caplog) if e["event"] == "approval_denied")
        assert denied["reason"] == "invalid_or_used_grant"
    assert "invalid-grant-secret" not in caplog.text
    caplog.clear()
    callback = begin(client)
    client.get(callback + "&silver_oauth=" + handoff(gate, "you@gmail.com"), headers=HOST)
    assert events(caplog)[-1] == {"event": "login_succeeded", "verified_email": "you@gmail.com"}


def test_real_http_access_log_omits_auth_secrets(auth, caplog):
    from homed.access_log import SafeRequestHandler

    client, _ = auth
    server = make_server("127.0.0.1", 0, client.application, request_handler=SafeRequestHandler)
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    try:
        connection = HTTPConnection("127.0.0.1", server.server_port)
        for path in ("/api/auth/callback", "/api/auth/login", "/api/%61uth/callback"):
            connection.request("GET", path + "?silver_oauth=private-token&state=private-state&grant=private-grant", headers=HOST | {"Cookie": "home_session=private-cookie"})
            connection.getresponse().read()
        connection.close()
        with socket.create_connection(("127.0.0.1", server.server_port)) as raw:
            raw.sendall(b"GET /api/auth/callback?silver_oauth=private-token&state=private-state HTTP/1.1 extra HTTP/1.1\r\n\r\n")
            while raw.recv(4096):
                pass
    finally:
        server.shutdown()
        worker.join()
        server.server_close()
    assert "GET /api/auth/callback HTTP/1.1" in caplog.text
    for secret in ("private-token", "private-state", "private-grant", "private-cookie"):
        assert secret not in caplog.text


def test_cli_uses_safe_access_handler(monkeypatch):
    from types import SimpleNamespace
    from homed import __main__ as cli
    from homed.access_log import SafeRequestHandler

    calls = []
    monkeypatch.setattr("sys.argv", ["homed"])
    monkeypatch.setattr(cli, "load_config", lambda _: SimpleNamespace(web={}))
    monkeypatch.setattr(cli, "build", lambda _: SimpleNamespace(run=lambda **kwargs: calls.append(kwargs)))
    cli.main()
    assert calls[0]["request_handler"] is SafeRequestHandler


def test_repeated_approval_does_not_claim_failed_write_was_persisted(auth, caplog, monkeypatch):
    client, gate = auth
    monkeypatch.setattr("homed.auth.os.replace", lambda *args: (_ for _ in ()).throw(OSError("disk unavailable")))
    for _ in range(2):
        grant = client.post("/api/auth/grant-start", headers={"Host": "127.0.0.1"}).json["ticket"]
        callback = begin(client, grant)
        client.get(callback + "&silver_oauth=" + handoff(gate), headers=HOST)
    approvals = [e for e in events(caplog) if e["event"] == "approval_succeeded"]
    assert [e["persistence"] for e in approvals] == ["failed", "already_approved"]


def test_auth_status_generates_logged_request_id(auth, caplog):
    from uuid import UUID

    client, gate = auth
    client.set_cookie("home_session", gate.make_session("you@gmail.com"), domain="home.example.com")
    first = client.get("/api/auth/me?origin_probe=private-probe", headers=HOST | {"X-Request-ID": "untrusted-id"})
    request_id = first.headers["X-Request-ID"]
    assert str(UUID(request_id)) == request_id
    record = events(caplog)[-1]
    assert record == {"event": "auth_status", "request_id": request_id, "verified_email": "you@gmail.com"}
    assert "untrusted-id" not in caplog.text
    assert "private-probe" not in caplog.text
    client.delete_cookie("home_session", domain="home.example.com")
    second = client.get("/api/auth/me", headers=HOST)
    assert second.headers["X-Request-ID"] != request_id
    assert events(caplog)[-1] == {"event": "auth_status", "request_id": second.headers["X-Request-ID"], "verified_email": None}

"""Blind (black-box) suite for docs/features/review-fixes.md, fix 9: refused origins and hosts.

The author did not read the implementation. `send` writes the `Host` and `Origin` headers exactly as given.
The readings assumed where the spec is open are in docs/features/review-fixes.test-plan.md.
"""
import http.client
import json
import socket

import psutil
import pytest

from conftest import C, D
from test_attention_inbox_blind import app, g  # noqa: F401 (fixtures)
from test_permission_approval_blind import bash

ORIGIN_REFUSED = {"error": "cross-origin request refused"}
HOST_REFUSED = {"error": "host not allowed"}

# {p} is the server's port, {other} another one.
ALLOWED_HOSTS = ["127.0.0.1:{p}", "localhost:{p}", "[::1]:{p}"]
BAD_HOSTS = ["evil.example", "evil.example:{p}", "127.0.0.1:{other}", "127.0.0.1.evil.example:{p}"]
BAD_ORIGINS = ["http://evil.example", "null", "https://127.0.0.1:{p}", "http://127.0.0.1:{other}", "http://127.0.0.1",
               "http://localhost.evil.example:{p}", "http://127.0.0.1:{p}.evil.example", "http://evil.example:{p}"]


def port(app):  # noqa: F811
    return int(app.base.rsplit(":", 1)[1])


def fill(app, template):  # noqa: F811
    return template.format(p=port(app), other=port(app) - 1)


def send(app, method, path, body=None, host=ALLOWED_HOSTS[0], origin=None, **headers):  # noqa: F811
    """(status, body bytes) of one request; no response may carry Access-Control-Allow-Origin."""
    c = http.client.HTTPConnection("127.0.0.1", port(app), timeout=30)
    try:
        c.putrequest(method, path, skip_host=True)
        c.putheader("Host", fill(app, host))
        if origin is not None:
            c.putheader("Origin", fill(app, origin))
        for name, value in headers.items():
            c.putheader(name.replace("_", "-"), value)
        data = b"" if body is None else json.dumps(body).encode()
        if body is not None:
            c.putheader("Content-Type", "application/json")
            c.putheader("Content-Length", str(len(data)))
        c.endheaders(data)
        r = c.getresponse()
        assert r.getheader("Access-Control-Allow-Origin") is None, (method, path, r.getheaders())
        return r.status, r.read()
    finally:
        c.close()


def assert_refused(response, *errors):
    status, raw = response
    assert status == 403, response
    assert json.loads(raw) in errors


@pytest.fixture
def calls(app):  # noqa: F811
    """The three POSTs of the acceptance list, each of which would change something: (path, body)."""
    app.settings(permission_timeout_s=120)
    app.ask(D, bash("git status -s"))
    request = app.one_pending(D)
    return [("/api/permission/answer", {"request_id": request["request_id"], "decision": "always", "scope": "project"}),
            ("/api/settings", {"permission_timeout_s": 77}),
            ("/api/inbox/dismiss", {"session_id": C, "kind": "finished"})]


def state(app):  # noqa: F811
    """What the three calls change."""
    return {"pending": [r["request_id"] for r in app.pending()], "rules": app.rules(),
            "timeout": app.ok(app.get("/api/settings"))["permission_timeout_s"], "dismissals": app.dismissals()}


def assert_all_refused(app, calls, *errors, **headers):  # noqa: F811
    before = state(app)
    assert len(before["pending"]) == 1 and before["rules"] == [] and (C, "finished") not in before["dismissals"]
    for path, body in calls:
        assert_refused(send(app, "POST", path, body, **headers), *errors)
        assert state(app) == before, path


def assert_all_accepted(app, calls, **headers):  # noqa: F811
    for path, body in calls:
        status, raw = send(app, "POST", path, body, **headers)
        assert status == 200 and json.loads(raw)["ok"] is True, (path, status, raw)
    after = state(app)
    assert after["pending"] == [] and len(after["rules"]) == 1 and after["timeout"] == 77
    assert (C, "finished") in after["dismissals"]


@pytest.mark.parametrize("origin", BAD_ORIGINS)
def test_fix9_ab_foreign_origin_is_refused(app, calls, origin):  # noqa: F811
    """(a), (b): 403 with the documented error, and nothing changed."""
    assert_all_refused(app, calls, ORIGIN_REFUSED, origin=origin)


@pytest.mark.parametrize("origin", ["http://" + h for h in ALLOWED_HOSTS])
def test_fix9_c_own_origin_is_accepted(app, calls, origin):  # noqa: F811
    """(c): the app's own origins work as before."""
    assert_all_accepted(app, calls, origin=origin)


@pytest.mark.parametrize("host", ALLOWED_HOSTS)
def test_fix9_d_no_origin_is_accepted(app, calls, host):  # noqa: F811
    """(d): POSTs without `Origin` work as before, under each allowed host."""
    assert_all_accepted(app, calls, host=host)


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "OPTIONS"])
def test_fix9_every_other_method_is_refused(app, method):  # noqa: F811
    """The origin rule covers every method other than GET and HEAD."""
    assert_refused(send(app, method, "/api/settings", {"permission_timeout_s": 77}, origin="http://evil.example"),
                   ORIGIN_REFUSED)


@pytest.mark.parametrize("origin", ["http://evil.example", "null"])
def test_fix9_get_ignores_the_origin(app, origin):  # noqa: F811
    """A GET with a foreign `Origin` and an allowed `Host` is answered; a HEAD is not refused by the rule."""
    for path in ("/api/inbox", "/"):
        assert send(app, "GET", path, origin=origin)[0] == 200
        assert send(app, "HEAD", path, origin=origin)[0] != 403


@pytest.mark.parametrize("host", BAD_HOSTS)
def test_fix9_e_bad_host_is_refused(app, calls, host):  # noqa: F811
    """(e): GET, HEAD and POST with another host are refused; the POSTs change nothing."""
    for path in ("/api/inbox", "/"):
        assert_refused(send(app, "GET", path, host=host), HOST_REFUSED)
        assert send(app, "HEAD", path, host=host)[0] == 403
    assert_all_refused(app, calls, HOST_REFUSED, host=host)
    assert_all_refused(app, calls, HOST_REFUSED, host=host, origin="http://127.0.0.1:{p}")
    assert_all_refused(app, calls, HOST_REFUSED, ORIGIN_REFUSED, host=host, origin="http://" + host)


@pytest.mark.parametrize("host", ALLOWED_HOSTS)
def test_fix9_e_allowed_host_is_answered(app, host):  # noqa: F811
    """(e): the three allowed hosts get the inbox and the page."""
    status, raw = send(app, "GET", "/api/inbox", host=host)
    assert status == 200 and "counts" in json.loads(raw)
    assert send(app, "GET", "/", host=host)[0] == 200


@pytest.mark.parametrize("origin", ["http://evil.example", "http://127.0.0.1:{p}"])
def test_fix9_preflight_gets_no_allow_origin(app, origin):  # noqa: F811
    """`send` checks the header on every response; here on a browser's preflight request."""
    send(app, "OPTIONS", "/api/settings", origin=origin, Access_Control_Request_Method="POST",
         Access_Control_Request_Headers="content-type")


@pytest.mark.parametrize("headers", ["Host: 127.0.0.1:{p}\r\nOrigin: http://evil.example", "Host: evil.example"],
                         ids=["origin", "host"])
def test_fix9_body_of_a_refused_request_is_not_run(app, headers):  # noqa: F811
    """A refused request changes nothing, also when its body is itself an acceptable request."""
    app.settings(permission_timeout_s=120)
    body = '{"permission_timeout_s": 77}'
    inner = ("POST /api/settings HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n"
             "Content-Length: %d\r\nConnection: close\r\n\r\n%s" % (port(app), len(body), body))
    outer = "POST /api/settings HTTP/1.1\r\n%s\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n\r\n%s" % (
        fill(app, headers), len(inner), inner)
    with socket.create_connection(("127.0.0.1", port(app)), timeout=3) as s:
        s.sendall(outer.encode())
        answer = b""
        try:
            while chunk := s.recv(65536):
                answer += chunk
        except (socket.timeout, ConnectionResetError):
            pass  # a server may keep the connection open, or drop the unread body
    assert answer.split(b" ", 2)[1:2] == [b"403"], answer
    assert app.ok(app.get("/api/settings"))["permission_timeout_s"] == 120


def test_fix10_only_this_machine_can_connect(app):  # noqa: F811
    """README: "The app listens on this machine only": the port is closed on the machine's network addresses."""
    addresses = [a.address for i in psutil.net_if_addrs().values() for a in i
                 if a.family == socket.AF_INET and not a.address.startswith("127.")]
    if not addresses:
        pytest.skip("the machine has no network address")
    socket.create_connection(("127.0.0.1", port(app)), timeout=5).close()
    for address in addresses:
        with pytest.raises(OSError):
            socket.create_connection((address, port(app)), timeout=2).close()

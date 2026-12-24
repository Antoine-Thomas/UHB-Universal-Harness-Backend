"""Surface réseau UHB : refus de ``Origin: null`` sur les POST, ``Host`` limité à la boucle locale.

Deux défauts mesurés par l'audit du 2026-12-24 :
- E1 : une page étrangère (iframe sandboxée, ``Origin: null``) atteignait les POST ;
- E2 : un en-tête ``Host`` étranger (DNS rebinding) atteignait GET /status, /runs et
  /machine/profile.
"""

from __future__ import annotations

import http.client
import json
import threading

import pytest

JSON = {"Content-Type": "application/json"}

#: Toutes les routes POST du serveur, plus la surface générique ``/tools/<nom>``.
POST_ROUTES = (
    "/v1/chat/completions",
    "/v1/messages",
    "/route",
    "/rag/reindex",
    "/tools/execute",
    "/tools/approvals",
    "/runs",
    "/shutdown",
    "/machine/scan",
    "/models/pull",
    "/tools/desktop_click",
)


@pytest.fixture()
def server():
    from uhb.entrypoints import server as server_module

    httpd = server_module.make_server(0, "127.0.0.1")
    threading.Thread(
        target=lambda: httpd.serve_forever(poll_interval=0.01), daemon=True
    ).start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


def _call(port: int, method: str, path: str, *, headers=None, payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    body = json.dumps(payload).encode() if payload is not None else None
    conn.request(method, path, body=body, headers=headers or {})
    response = conn.getresponse()
    raw = response.read().decode()
    result_headers = {key.lower(): value for key, value in response.getheaders()}
    conn.close()
    try:
        data = json.loads(raw or "null")
    except json.JSONDecodeError:
        data = raw
    return response.status, result_headers, data


# --- E1 : Origin: null sur les POST ---------------------------------------- #


@pytest.mark.parametrize("path", POST_ROUTES)
def test_origin_null_is_refused_on_every_post_route(server, path):
    status, _headers, data = _call(
        server, "POST", path, headers={**JSON, "Origin": "null"}, payload={}
    )

    assert status == 403, (path, status, data)
    assert "cross-origin" in data["error"]["message"]


def test_post_with_a_loopback_origin_is_still_allowed(server):
    status, _headers, data = _call(
        server,
        "POST",
        "/route",
        headers={**JSON, "Origin": "http://127.0.0.1:8080"},
        payload={"prompt": "hello"},
    )

    assert status == 200, data


def test_post_without_origin_is_still_allowed(server):
    status, _headers, data = _call(
        server, "POST", "/route", headers=JSON, payload={"prompt": "hello"}
    )

    assert status == 200, data


def test_get_status_with_origin_null_is_kept(server):
    """Le panneau ouvert depuis le disque (file://) lit GET /status : inchangé."""
    status, headers, _data = _call(server, "GET", "/status", headers={"Origin": "null"})

    assert status == 200
    assert headers.get("access-control-allow-origin") == "null"


# --- E2 : Host limité à la boucle locale ----------------------------------- #


@pytest.mark.parametrize("path", ["/status", "/runs", "/machine/profile"])
@pytest.mark.parametrize(
    "host", ["evil.example", "evil.example:8101", "localhost.evil.example"]
)
def test_a_foreign_host_header_is_refused(server, path, host):
    status, _headers, data = _call(server, "GET", path, headers={"Host": host})

    assert status == 403, (path, host, status, data)
    assert "host" in data["error"]["message"].lower()


@pytest.mark.parametrize("path", ["/status", "/runs", "/machine/profile"])
def test_a_loopback_host_header_is_allowed(server, path):
    port = server
    for host in (f"127.0.0.1:{port}", f"localhost:{port}"):
        status, _headers, data = _call(server, "GET", path, headers={"Host": host})
        assert status != 403, (path, host, status, data)


def test_a_foreign_host_is_refused_on_post_and_options(server):
    post_status, _h, post_data = _call(
        server,
        "POST",
        "/route",
        headers={
            **JSON,
            "Host": "evil.example",
            "Origin": f"http://127.0.0.1:{server}",
        },
        payload={"prompt": "hello"},
    )
    options_status, _h2, _d2 = _call(
        server,
        "OPTIONS",
        "/route",
        headers={"Host": "evil.example", "Origin": f"http://127.0.0.1:{server}"},
    )

    assert post_status == 403, post_data
    assert "host" in post_data["error"]["message"].lower()
    assert options_status == 403

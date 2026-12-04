"""The loopback server helper, shared by every test that drives the HTTP routes.

Il vit ici depuis P0-3A : `test_tools_execute.py` et `test_operator_token.py` ont besoin
du même serveur, et un fixture importé d'un module de test se heurte à F811 dès qu'un
test nomme son paramètre comme le fixture.

Le fixture configure aussi le **secret opérateur** et le fait envoyer par défaut. Les
tests qui ne portent pas sur lui gardent ainsi leur objet : sans cela, ils mesureraient
tous le même refus « no operator secret configured » et ne prouveraient plus rien sur
l'exécution. Les tests de refus passent `token=None` (aucun en-tête) ou un faux secret.
"""

from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

import pytest

from uhb.tools import execute as tool

#: Sentinel for "send the configured operator token", as opposed to ``None`` = "no header".
_NO_TOKEN = object()


class _Server:
    def __init__(self, port: int, module) -> None:
        self.port = port
        self._module = module
        #: `post()` mints the approval an interface obtains after the operator
        #: clicked, so the tests that are not about approvals keep testing what
        #: they were written for. The approval tests call ``post_unapproved``.
        self.approved = True
        #: The operator secret the fixture configured; sent on every call unless a
        #: test overrides it. Empty means "send no header", which is a refusal.
        self.token = ""

    def serve_mode(self, mode: str) -> None:
        """The mode the next request is served under (Handler.mode is per request)."""
        self._module.Handler.mode = mode

    def post(self, path: str, payload: dict) -> tuple[int, dict]:
        if path == "/tools/execute" and self.approved:
            # Le nonce est minté pour le corps qui va être envoyé : c'est l'action.
            payload = {
                **payload,
                "approval_id": self.approval(params={"code": payload.get("code")}),
            }
        return self.post_unapproved(path, payload)

    def post_unapproved(
        self, path: str, payload: dict, *, token: object = _NO_TOKEN
    ) -> tuple[int, dict]:
        """The raw call: no nonce added, whatever the path.

        ``token`` defaults to the operator secret the fixture configured; pass ``None``
        to send no header at all, or a string to send a wrong one.
        """
        headers = {"Content-Type": "application/json"}
        if token is _NO_TOKEN:
            if self.token:
                headers["X-UHB-Token"] = self.token
        elif token is not None:
            headers["X-UHB-Token"] = str(token)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request(
                "POST", path,
                body=json.dumps(payload).encode(),
                headers=headers,
            )
            response = conn.getresponse()
            return response.status, json.loads(response.read().decode())
        finally:
            conn.close()

    def approval(self, tool: str = "execute_code", params: dict | None = None) -> str:
        """Mint a nonce the way an interface does, after the operator clicked.

        `params` est l'action que le nonce couvre : depuis P0-1, UHB compare
        l'empreinte du corps exécuté à celle qui a été autorisée. Sans eux, le nonce
        ne peut autoriser aucun code — c'est voulu, et testé.
        """
        body: dict = {"tool": tool}
        if params is not None:
            body["params"] = params
        status, data = self.post_unapproved("/tools/approvals", body)
        assert status == 200, data
        return str(data["approval_id"])

    def execute(self, code: str, **extra) -> tuple[int, dict]:
        """Approved `POST /tools/execute`, spelled out rather than implied."""
        body = {"code": code, "approval_id": self.approval(params={"code": code}), **extra}
        return self.post_unapproved("/tools/execute", body)


@pytest.fixture()
def http_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from uhb.entrypoints import server as server_module

    monkeypatch.setenv(tool.RUNS_ENV, str(tmp_path / "runs"))
    token = "operator-token-for-tests"
    monkeypatch.setenv(server_module.OPERATOR_TOKEN_ENV, token)
    monkeypatch.setenv(server_module.OPERATOR_TOKEN_FILE_ENV, str(tmp_path / "no-such-token"))
    original = server_module.Handler.mode
    httpd = server_module.make_server(0, "127.0.0.1")
    threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.01), daemon=True).start()
    helper = _Server(httpd.server_address[1], server_module)
    helper.token = token
    try:
        yield helper
    finally:
        httpd.shutdown()
        httpd.server_close()
        server_module.Handler.mode = original

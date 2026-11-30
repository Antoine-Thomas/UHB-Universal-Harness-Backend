"""P2-9 côté UHB : le contrat de fil est publié dans `GET /status`.

UH ne peut vérifier que ce que UHB publie. Ce test regarde la réponse réelle du
serveur, pas la constante : un `/status` qui oublierait le bloc serait une
régression silencieuse côté UH.
"""

from __future__ import annotations

import json
import threading
import urllib.request

from uhb.core.contract import WIRE


def test_status_publishes_the_wire_contract() -> None:
    from uhb.entrypoints import server as server_module

    httpd = server_module.make_server(0, "127.0.0.1")
    threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.01), daemon=True).start()
    try:
        port = httpd.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=10) as response:
            payload = json.loads(response.read().decode())
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert payload["contract"] == {"name": "uh-uhb", "version": 1, "minor": 0}
    assert payload["contract"]["version"] == WIRE["version"]
    # Le reste du contrat n'a pas bougé : le bloc est ajouté, rien n'est retiré.
    for key in ("connected", "version", "mode", "harness", "providers", "modes"):
        assert key in payload, key


def test_the_contract_version_is_one_until_it_changes() -> None:
    """Une majeure qui bouge sans UH est une rupture : elle se change exprès."""
    assert WIRE["name"] == "uh-uhb"
    assert WIRE["version"] == 1

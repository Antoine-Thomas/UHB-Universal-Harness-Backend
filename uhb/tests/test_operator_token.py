"""P0-3A: the operator's secret, distinct from the shutdown token.

Mesuré le 03/12 : ``POST /tools/approvals`` et ``POST /tools/execute`` répondaient à
n'importe quel processus de la boucle locale. Le binding P0-1 garantit qu'un nonce
couvre une action précise, pas qu'un humain l'a demandée — donc n'importe quel script
pouvait s'en mint un et exécuter du code en deux appels.

Ce que ces tests fixent, et ce qu'ils ne prétendent pas fixer :

* le secret est indépendant de ``UHB_SHUTDOWN_TOKEN`` : posséder le droit d'arrêter la
  pile ne donne pas le droit d'y exécuter du code (séparation des privilèges) ;
* absent, invalide ou non configuré : refus, jamais de repli permissif, et trois codes
  distincts parce que ce sont trois pannes différentes ;
* **limite assumée** : un processus exécuté sous le même compte Windows et capable de
  lire le fichier secret reproduit ces appels. Fermer ce cas demande une séparation
  d'identités (P0-3C), pas un jeton de plus.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from uhb.entrypoints import server
from uhb.entrypoints import shutdown as shutdown_routes
from uhb.tests.conftest import _Server

LIMIT = "same Windows account"


# --------------------------------------------------------------------------- #
# les trois refus
# --------------------------------------------------------------------------- #
def test_a_call_without_the_header_is_refused(http_server: _Server) -> None:
    http_server.serve_mode("dev")
    nonce = http_server.approval(params={"code": "print(1)"})

    status, data = http_server.post_unapproved(
        "/tools/execute", {"code": "print(1)", "approval_id": nonce}, token=None
    )

    assert status == 403
    assert data["error"]["code"] == "operator_token_missing"
    assert LIMIT in data["error"]["message"], "le refus doit rappeler la limite, pas la taire"


def test_a_wrong_secret_is_refused(http_server: _Server) -> None:
    http_server.serve_mode("dev")

    status, data = http_server.post_unapproved(
        "/tools/execute", {"code": "print(1)"}, token="not-the-operator-token"
    )

    assert status == 403
    assert data["error"]["code"] == "operator_token_invalid"


def test_a_server_without_a_secret_refuses_everything(
    http_server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail-closed : pas de secret configuré, pas d'exécution — même pour l'opérateur."""
    monkeypatch.delenv(server.OPERATOR_TOKEN_ENV, raising=False)
    http_server.serve_mode("dev")

    status, data = http_server.post_unapproved(
        "/tools/approvals", {"tool": "execute_code", "params": {"code": "print(1)"}}
    )

    assert status == 403
    assert data["error"]["code"] == "operator_token_not_configured"
    assert "approval_id" not in data, "aucun nonce ne doit être émis sans secret serveur"
    assert LIMIT in data["error"]["message"]


# --------------------------------------------------------------------------- #
# les deux routes, et elles seules
# --------------------------------------------------------------------------- #
def test_the_mint_route_is_guarded_too(http_server: _Server) -> None:
    status, data = http_server.post_unapproved(
        "/tools/approvals", {"tool": "execute_code"}, token=None
    )

    assert status == 403
    assert data["error"]["code"] == "operator_token_missing"
    assert "approval_id" not in data


def test_the_operator_secret_does_not_stop_the_stack(http_server: _Server) -> None:
    """Non-régression : /shutdown garde SON secret, l'opérateur ne l'ouvre pas.

    `dry_run` n'est jamais atteint : le refus tombe avant le plan, donc ce test ne peut
    pas arrêter la machine qui l'exécute.
    """
    status, data = http_server.post_unapproved(
        "/shutdown", {"confirm": True, "dry_run": True}, token=http_server.token
    )

    assert status == 401, data


# --------------------------------------------------------------------------- #
# séparation des privilèges
# --------------------------------------------------------------------------- #
def test_the_shutdown_secret_does_not_authorise_code(
    http_server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(shutdown_routes.TOKEN_ENV, "a-shutdown-secret")

    status, data = http_server.post_unapproved(
        "/tools/approvals", {"tool": "execute_code"}, token="a-shutdown-secret"
    )

    assert status == 403
    assert data["error"]["code"] == "operator_token_invalid"


def test_the_two_secrets_rotate_independently(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operator_file = tmp_path / "operator-token"
    shutdown_file = tmp_path / "shutdown-token"
    operator_file.write_text("operator-1\n", encoding="utf-8")
    shutdown_file.write_text("shutdown-1\n", encoding="utf-8")
    monkeypatch.delenv(server.OPERATOR_TOKEN_ENV, raising=False)
    monkeypatch.setenv(server.OPERATOR_TOKEN_FILE_ENV, str(operator_file))
    monkeypatch.delenv(shutdown_routes.TOKEN_ENV, raising=False)
    monkeypatch.setenv(shutdown_routes.TOKEN_FILE_ENV, str(shutdown_file))

    assert server.operator_secret() == "operator-1"
    assert shutdown_routes.resolve_token(create=False) == "shutdown-1"

    operator_file.write_text("operator-2\n", encoding="utf-8")

    assert server.operator_secret() == "operator-2"
    assert shutdown_routes.resolve_token(create=False) == "shutdown-1", "rotation indépendante"
    assert shutdown_routes.token_matches("operator-2") is False
    assert shutdown_routes.token_matches("shutdown-1") is True


def test_the_secret_is_read_from_the_file_when_the_environment_is_empty(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "operator-token"
    path.write_text("  from-the-file  \n", encoding="utf-8")
    monkeypatch.delenv(server.OPERATOR_TOKEN_ENV, raising=False)
    monkeypatch.setenv(server.OPERATOR_TOKEN_FILE_ENV, str(path))

    assert server.operator_secret() == "from-the-file"


def test_creating_the_secret_takes_effect_without_a_restart(
    http_server: _Server, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Le secret est relu à chaque requête : créer le fichier suffit.

    Sans cela, un serveur démarré sans secret resterait inutilisable jusqu'au prochain
    redémarrage — et la seule façon de le savoir serait de lire ce fichier-là.
    """
    monkeypatch.delenv(server.OPERATOR_TOKEN_ENV, raising=False)
    path = tmp_path / "live-token"
    monkeypatch.setenv(server.OPERATOR_TOKEN_FILE_ENV, str(path))
    http_server.serve_mode("dev")

    before = http_server.post_unapproved("/tools/approvals", {"tool": "execute_code"}, token=None)
    assert before[0] == 403
    assert before[1]["error"]["code"] == "operator_token_not_configured"

    path.write_text("fresh-secret\n", encoding="utf-8")

    after = http_server.post_unapproved(
        "/tools/approvals", {"tool": "execute_code"}, token="fresh-secret"
    )
    assert after[0] == 200, after[1]
    assert after[1]["approval_id"]


def test_no_secret_is_ever_written_to_the_refusal_or_the_log(
    http_server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    http_server.serve_mode("dev")

    status, data = http_server.post_unapproved(
        "/tools/execute", {"code": "print(1)"}, token="wrong-secret-value"
    )

    assert status == 403
    captured = capsys.readouterr()
    written = captured.out + captured.err + json.dumps(data)
    assert "wrong-secret-value" not in written
    assert http_server.token not in written


# --------------------------------------------------------------------------- #
# démarrage réparable
# --------------------------------------------------------------------------- #
def test_the_hint_names_the_file_and_a_runnable_command(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "operator-token"
    monkeypatch.delenv(server.OPERATOR_TOKEN_ENV, raising=False)
    monkeypatch.setenv(server.OPERATOR_TOKEN_FILE_ENV, str(target))

    hint = server.operator_token_hint()

    assert str(target) in hint, "le message doit nommer le fichier exact"
    assert "secrets.token_urlsafe" in hint, "et une commande qu'on peut copier-coller"


def test_the_hint_survives_an_apostrophe_in_the_path(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un profil nommé ``o'brien`` ne doit pas rendre la commande de réparation invalide.

    Avant correctif, le chemin était injecté dans une chaîne brute ``Path(r'…')`` :
    l'apostrophe la fermait, la commande *paraissait* valide et levait une SyntaxError au
    moment où l'utilisateur s'en servait.
    """
    target = tmp_path / "o'brien" / "operator-token"
    monkeypatch.delenv(server.OPERATOR_TOKEN_ENV, raising=False)
    monkeypatch.setenv(server.OPERATOR_TOKEN_FILE_ENV, str(target))

    hint = server.operator_token_hint()
    payload = hint.split('python -c "', 1)[1].rsplit('"', 1)[0]

    compile(payload, "<hint>", "exec")  # lève SyntaxError avant le correctif
    # Exécuté dans un processus séparé, comme le ferait la console de l'opérateur : le
    # correctif ne vaut que si la commande *collée telle quelle* fonctionne.
    subprocess.run([sys.executable, "-c", payload], check=True)

    assert target.is_file(), "le fichier doit être créé exactement au chemin annoncé"
    written = target.read_text(encoding="utf-8").strip()
    assert written, "le secret écrit ne doit pas être vide"
    assert server.operator_secret() == written, "et il doit être celui que le serveur lit"


def test_starting_without_a_secret_prints_the_way_out(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Le démarrage est réparable : l'utilisateur lit quoi faire, il ne cherche pas.

    `make_server` est remplacé parce que ce test porte sur ce qui est imprimé avant
    d'accepter la première requête, pas sur le réseau.
    """

    class _NeverServes:
        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            return None

    monkeypatch.setattr(server, "make_server", lambda *a, **k: _NeverServes())
    monkeypatch.delenv(server.OPERATOR_TOKEN_ENV, raising=False)
    monkeypatch.setenv(server.OPERATOR_TOKEN_FILE_ENV, str(tmp_path / "absent"))

    server.serve()

    printed = capsys.readouterr().out
    assert str(tmp_path / "absent") in printed, "le message nomme le fichier à créer"
    assert "secrets.token_urlsafe" in printed
    assert "refuse every call" in printed


def test_a_secret_file_that_is_not_utf8_is_a_typed_refusal(
    http_server: _Server, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un fichier de secret illisible vaut « pas de secret », pas une connexion coupée.

    `UnicodeDecodeError` n'est pas un `OSError` : avant ce correctif, le `read_text`
    laissait remonter l'exception, donc le handler ne répondait pas (connexion coupée)
    et `serve()` ne démarrait pas. Deux symptômes, une seule cause.
    """
    path = tmp_path / "operator-token"
    path.write_bytes(b"\xff\xfe pas de l'utf-8")
    monkeypatch.delenv(server.OPERATOR_TOKEN_ENV, raising=False)
    monkeypatch.setenv(server.OPERATOR_TOKEN_FILE_ENV, str(path))
    http_server.serve_mode("dev")

    assert server.operator_secret() == ""

    for route, payload in (
        ("/tools/approvals", {"tool": "execute_code", "params": {"code": "print(1)"}}),
        ("/tools/execute", {"code": "print(1)", "approval_id": "any"}),
    ):
        status, data = http_server.post_unapproved(route, payload, token=None)
        assert status == 403, (route, status, data)
        assert data["error"]["code"] == "operator_token_not_configured", data
        assert "approval_id" not in data

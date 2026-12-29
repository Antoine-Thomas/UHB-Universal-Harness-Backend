"""P0-1: an approval covers ONE action, not one tool name.

Mesuré le 02/12 : `consume_approval(nonce, "execute_code")` ne comparait que le nom de
l'outil, donc un nonce minté pour `print(1)` autorisait `rm -rf ~` pendant les 120 s du
TTL. La moitié UH de ce défaut est corrigée (« toujours autoriser » porte désormais sur
l'empreinte des arguments) ; ces tests couvrent la moitié qui décide vraiment, côté
serveur, parce qu'un client peut toujours contourner l'interface.

Le contrat testé :

* l'empreinte couvre ``code``, le ``cwd`` d'exécution, le mode et la version de
  politique — pas l'enveloppe (``timeout``, ``include_base64``) : la lier au timeout
  rendrait l'accord cassé dès qu'un réglage change, donc contournable par lassitude ;
* le nonce reste à usage unique, **consommé même quand l'empreinte ne correspond pas** :
  un nonce qui survit à un refus est une permission qui outlived la décision ;
* un nonce minté sans paramètres ne peut autoriser aucun code — il est inutilisable,
  ce qui est la bonne direction pour un client qui n'a pas encore été mis à jour.
"""

from __future__ import annotations

import json
import os
import time

import pytest

from uhb.entrypoints import server
from uhb.tests.conftest import _Server


def mint(code: str = "print(1)", tool: str = "execute_code") -> dict:
    return server.issue_approval(tool, {"code": code})


# --------------------------------------------------------------------------- #
# T1 — deux corps différents ne partagent pas un accord
# --------------------------------------------------------------------------- #
def test_another_code_is_refused_with_params_mismatch() -> None:
    nonce = mint("print(1)")["approval_id"]

    check = server.consume_approval(nonce, "execute_code", {"code": "print(2)"})

    assert check.ok is False
    assert check.reason == "params_mismatch"


# --------------------------------------------------------------------------- #
# T2 — usage unique, même avec les bons paramètres
# --------------------------------------------------------------------------- #
def test_the_same_action_is_accepted_once() -> None:
    nonce = mint("print(1)")["approval_id"]

    assert server.consume_approval(nonce, "execute_code", {"code": "print(1)"}).ok is True
    second = server.consume_approval(nonce, "execute_code", {"code": "print(1)"})
    assert second.ok is False
    assert second.reason == "unknown_nonce"


def test_a_mismatched_nonce_is_burned_not_kept_for_another_try() -> None:
    """Un refus consomme le nonce : sinon un client pourrait essayer des codes à la suite.

    Le nonce ne doit pas devenir un oracle — « celui-là ne marche pas, essayons le
    suivant » — et un nonce qui survit à un refus est une permission qui outlives la
    décision.
    """
    nonce = mint("print(1)")["approval_id"]

    assert server.consume_approval(nonce, "execute_code", {"code": "print(2)"}).ok is False
    after = server.consume_approval(nonce, "execute_code", {"code": "print(1)"})
    assert after.ok is False
    assert after.reason == "unknown_nonce"


# --------------------------------------------------------------------------- #
# T3 — un accord pour un outil ne vaut pas pour un autre
# --------------------------------------------------------------------------- #
def test_another_tool_is_refused() -> None:
    nonce = mint("print(1)")["approval_id"]

    check = server.consume_approval(nonce, "desktop_click", {"code": "print(1)"})

    assert check.ok is False
    assert check.reason == "tool_mismatch"


# --------------------------------------------------------------------------- #
# T4 — inconnu, expiré, et l'expiration prime sur la comparaison
# --------------------------------------------------------------------------- #
def test_an_unknown_nonce_is_refused() -> None:
    check = server.consume_approval("not-a-real-nonce", "execute_code", {"code": "print(1)"})

    assert check.ok is False
    assert check.reason == "unknown_nonce"


def test_an_expired_nonce_is_refused_even_with_the_right_code() -> None:
    nonce = mint("print(1)")["approval_id"]
    tool, digest = "execute_code", server.approval_digest("execute_code", {"code": "print(1)"})
    server._APPROVALS[nonce] = server._Pending(
        expiry=time.monotonic() - 1.0, tool=tool, payload_hash=digest
    )

    check = server.consume_approval(nonce, "execute_code", {"code": "print(1)"})

    assert check.ok is False
    assert check.reason == "expired"


# --------------------------------------------------------------------------- #
# T0 — un nonce sans paramètres ne peut rien autoriser
# --------------------------------------------------------------------------- #
def test_a_nonce_minted_without_params_authorises_nothing() -> None:
    nonce = server.issue_approval("execute_code")["approval_id"]

    check = server.consume_approval(nonce, "execute_code", {"code": "print(1)"})

    assert check.ok is False
    assert check.reason == "params_mismatch"


# --------------------------------------------------------------------------- #
# T5 — chemins canoniques, T6 — commande shell verbatim
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(os.name != "nt", reason="normalisation de casse et de séparateurs Windows")
def test_the_same_windows_file_has_the_same_digest() -> None:
    first = server._canonical({"path": "C:/Users/searc/./projet/../projet/a.txt"})
    second = server._canonical({"path": "c:\\users\\searc\\projet\\a.txt"})

    assert first == second
    other = server._canonical({"path": "c:\\users\\searc\\projet\\b.txt"})
    assert first != other, "deux fichiers différents ne doivent pas partager une empreinte"


def test_a_shell_command_is_never_normalised() -> None:
    """Espaces, quotes et opérateurs changent le sens : l'empreinte les garde tels quels."""
    wide = server._canonical({"command": "rm  -rf  build"})
    narrow = server._canonical({"command": "rm -rf build"})
    quoted = server._canonical({"command": "rm -rf 'build'"})

    assert wide != narrow
    assert narrow != quoted


# --------------------------------------------------------------------------- #
# le digest lui-même
# --------------------------------------------------------------------------- #
def test_the_digest_ignores_key_order_and_covers_the_context() -> None:
    assert server.approval_digest("t", {"a": 1, "b": 2}) == server.approval_digest("t", {"b": 2, "a": 1})
    assert server.approval_digest("t", {"a": 1}, mode="dev") != server.approval_digest(
        "t", {"a": 1}, mode="chat"
    )
    assert server.approval_digest("t", {"a": 1}, cwd="C:/x") != server.approval_digest(
        "t", {"a": 1}, cwd="C:/y"
    )
    assert server.approval_digest("t", {"a": 1}, policy=1) != server.approval_digest(
        "t", {"a": 1}, policy=2
    )


def test_nan_and_infinity_are_refused_at_mint(http_server: _Server) -> None:
    """NaN et Infinity ne sont pas du JSON : aucun nonce n'est émis pour eux.

    Sans ``allow_nan=False``, ``json.dumps`` les écrivait littéralement, l'empreinte était
    calculable côté UHB et refusée côté UH (``_action_digest`` rend "") : les deux côtés ne
    pouvaient plus s'accorder, et rien ne le disait.
    """
    http_server.serve_mode("dev")

    for label, value in (("nan", float("nan")), ("infinity", float("inf"))):
        status, data = http_server.post_unapproved(
            "/tools/approvals",
            {"tool": "execute_code", "params": {"code": "print(1)", "x": value}},
        )
        assert status == 500, (label, status, data)
        assert data["error"]["code"] == "approval_check_failed", (label, data)
        assert "approval_id" not in data, (label, data)


def test_numeric_types_are_distinct_actions() -> None:
    """``1``, ``1.0`` et ``True`` sont trois sérialisations : trois empreintes.

    Le contrat est fixé ici pour ne pas dépendre d'un détail de ``json.dumps`` qu'une
    version future pourrait changer sans que rien ne le remarque.
    """
    as_int = server.approval_digest("t", {"x": 1})
    as_float = server.approval_digest("t", {"x": 1.0})
    as_bool = server.approval_digest("t", {"x": True})

    assert as_int != as_float, "1 et 1.0 ne doivent pas partager une empreinte"
    assert as_int != as_bool, "1 et True ne doivent pas partager une empreinte"
    assert as_float != as_bool

    assert server.approval_digest("t", {"a": 1, "b": 2}) == server.approval_digest(
        "t", {"b": 2, "a": 1}
    ), "l'ordre des clés ne change pas l'empreinte"


def test_the_digest_separates_two_codes() -> None:
    """Le corps exécuté est ce qui distingue deux actions : deux codes, deux empreintes.

    Le timeout n'entre pas dans `params` — c'est la route qui construit
    `{"code": code}`, et le test d'intégration
    `test_an_approval_survives_a_different_timeout` le vérifie sur le chemin HTTP.
    """
    assert server.approval_digest("t", {"code": "print(1)"}) != server.approval_digest(
        "t", {"code": "print(2)"}
    )


# --------------------------------------------------------------------------- #
# E1b — le vérificateur qui échoue : refus typé, pas une connexion coupée
# --------------------------------------------------------------------------- #
def _broken(monkeypatch, value=None, error=None):
    """Remplace le calcul d'empreinte par une panne, ou par une valeur inutilisable."""
    if error is not None:
        def boom(*_args, **_kwargs):
            raise error
        monkeypatch.setattr(server, "approval_digest", boom)
    else:
        monkeypatch.setattr(server, "approval_digest", lambda *_a, **_k: value)


def test_a_crashing_verifier_refuses_the_run_with_a_typed_500(
    http_server: _Server, tmp_path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """La traceback ne part pas dans la réponse, et surtout rien ne s'exécute.

    Mesuré avant correctif : TypeError dans le handler, connexion coupée sans réponse,
    et une interface incapable de distinguer un bug serveur d'un réseau tombé.
    """
    http_server.serve_mode("dev")
    nonce = http_server.approval(params={"code": "print(1)"})
    target = tmp_path / "side-effect.txt"
    _broken(monkeypatch, error=TypeError("boom: internal detail"))

    status, data = http_server.post_unapproved(
        "/tools/execute",
        {"code": f"open(r'{target}', 'w').write('x')", "approval_id": nonce},
    )

    journal = capsys.readouterr().out
    assert status == 500
    assert data["error"]["code"] == "approval_check_failed"
    assert f"policy={server.POLICY_VERSION}" in journal
    assert "TypeError" not in json.dumps(data), "aucun détail interne dans la réponse"
    assert "boom" not in json.dumps(data)
    assert not target.exists(), "un vérificateur en panne ne doit rien exécuter"


def test_an_unusable_digest_refuses_the_run(
    http_server: _Server, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Une empreinte qui n'est pas un sha256 exploitable ne vaut pas un accord."""
    http_server.serve_mode("dev")
    nonce = http_server.approval(params={"code": "print(1)"})
    target = tmp_path / "side-effect.txt"
    _broken(monkeypatch, value="not-a-digest")

    status, data = http_server.post_unapproved(
        "/tools/execute",
        {"code": f"open(r'{target}', 'w').write('x')", "approval_id": nonce},
    )

    assert status == 500
    assert data["error"]["code"] == "approval_check_failed"
    assert not target.exists()


def test_the_nonce_is_burned_even_when_the_check_failed(
    http_server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un échec technique consomme le nonce : sinon il suffirait de réessayer."""
    http_server.serve_mode("dev")
    nonce = http_server.approval(params={"code": "print(1)"})
    real = server.approval_digest
    _broken(monkeypatch, value="zz")

    first = http_server.post_unapproved(
        "/tools/execute", {"code": "print(1)", "approval_id": nonce}
    )
    assert first[0] == 500

    monkeypatch.setattr(server, "approval_digest", real)
    second = http_server.post_unapproved(
        "/tools/execute", {"code": "print(1)", "approval_id": nonce}
    )

    assert second[0] == 403
    assert second[1]["error"]["code"] == "approval_required"


def test_a_crashing_verifier_at_mint_is_refused_with_a_typed_500(
    http_server: _Server, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Le mint calcule aussi l'empreinte : une panne là doit répondre, pas couper."""
    _broken(monkeypatch, error=RuntimeError("cannot hash"))

    status, data = http_server.post_unapproved(
        "/tools/approvals", {"tool": "execute_code", "params": {"code": "print(1)"}}
    )

    journal = capsys.readouterr().out
    assert status == 500
    assert data["error"]["code"] == "approval_check_failed"
    assert f"policy={server.POLICY_VERSION}" in journal
    assert "approval_id" not in data, "aucun nonce n'est émis par un vérificateur cassé"

"""P0-1a v2 : une seule source pour la version de politique d'approbation.

Mesuré le 04/12 : `POLICY_VERSION = 1` vivait dans `uhb/entrypoints/server.py`, et un
second numéro pouvait être ajouté dans `WIRE` sans que rien ne le remarque. Deux
constantes qui divergent, c'est un serveur qui annonce `1` à UH en appliquant autre
chose — exactement le mensonge que la liaison d'approbation doit rendre impossible.

Le contrat testé :

* `APPROVAL_POLICY` vit dans `uhb/core/contract.py`, et vaut `2` (épinglé : un
  changement de sens doit être un acte conscient, pas un effet de bord ; la version 2
  couvre les six outils desktop en plus d'`execute_code`) ;
* `WIRE` le publie sous `approval_policy`, donc `GET /status` aussi ;
* `server.POLICY_VERSION` **est** cette constante (identité d'objet, pas égalité de
  valeur : un `1` recopié passerait une comparaison par valeur) ;
* l'empreinte d'approbation utilise cette constante par défaut.
"""

from __future__ import annotations

import json

from uhb.core import contract
from uhb.entrypoints import server
from uhb.tests.conftest import _Server


def test_the_policy_version_is_pinned_to_two() -> None:
    """Changer le sens d'une approbation doit être un acte, pas une dérive."""
    assert contract.APPROVAL_POLICY == 2


def test_the_wire_contract_keeps_its_shape() -> None:
    """La politique sort à côté du contrat, pas dedans.

    Ajouter une clé à `WIRE` changerait la forme que UH compare ; le contrat de fil
    reste `{name, version, minor}` et la politique voyage en champ de premier niveau de
    `/status`. Ce test empêche de la remettre dans `WIRE` par confort.
    """
    assert contract.WIRE == {"name": "uh-uhb", "version": 1, "minor": 0}
    assert "approval_policy" not in contract.WIRE


def test_the_server_does_not_keep_a_second_copy() -> None:
    """Un `1` recopié dans server.py doit faire échouer ce test.

    Ni `==` ni `is` ne peuvent le prouver : `1 == 1` et même `1 is 1` sont vrais par
    internement des petits entiers. La seule preuve honnête est la source du module :
    l'import du contrat, et aucune affectation littérale.
    """
    import pathlib

    source = pathlib.Path(server.__file__).read_text(encoding="utf-8")
    assert "from ..core.contract import APPROVAL_POLICY" in source
    assert "POLICY_VERSION = APPROVAL_POLICY" in source
    assert "POLICY_VERSION = 1" not in source, "une copie littérale est revenue dans server.py"


def test_the_refusal_journals_reference_the_policy_constant() -> None:
    """Le journal de refus nomme la politique via l'alias, jamais un littéral."""
    import pathlib

    source = pathlib.Path(server.__file__).read_text(encoding="utf-8")
    assert "policy={POLICY_VERSION}" in source
    assert "policy=2" not in source, "la version de politique ne doit pas être recopiée"


def test_the_digest_defaults_to_that_policy() -> None:
    assert server.approval_digest("t", {"x": 1}) == server.approval_digest(
        "t", {"x": 1}, policy=contract.APPROVAL_POLICY
    )


def test_status_serves_the_policy_over_http(http_server: _Server) -> None:
    """Le numéro doit sortir par la route que UH lit vraiment, pas seulement par WIRE."""
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", http_server.port, timeout=10)
    try:
        conn.request("GET", "/status")
        response = conn.getresponse()
        assert response.status == 200
        data = json.loads(response.read().decode())
    finally:
        conn.close()

    assert data["approval_policy"] == contract.APPROVAL_POLICY
    assert data["approval_policy"] == 2
    # et le contrat de fil n'a pas bouge : ajouter une cle la aurait casse UH
    assert data["contract"] == {"name": "uh-uhb", "version": 1, "minor": 0}

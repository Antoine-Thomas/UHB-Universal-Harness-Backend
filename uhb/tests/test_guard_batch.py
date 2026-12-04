"""E1 — the write gate when it fails: nothing half-written, and a decided state.

La porte refuse *avant* d'écrire, et c'est déjà vrai (`preflight` puis `commit`, aucun
appelant ne l'enveloppe dans un `try/except`). Ce que ces tests fixent, c'est le cas où
l'échec arrive **après** la porte :

* un guard qui lève (exception, mode inconnu) n'écrit rien — et l'exception remonte,
  parce qu'une écriture « peut-être faite » est pire qu'une écriture refusée ;
* un échec d'IO au k-ième fichier d'un lot ne laisse pas la moitié du lot sur disque :
  les fichiers déjà remplacés sont restaurés, et l'erreur nomme ce qui a bougé ;
* si la restauration elle-même échoue, l'erreur dit **exactement** ce qui est sur disque
  — l'état reste décidé, jamais « probablement partiel ».

Ces tests échouent sur l'ancien `commit()` : il écrivait fichier par fichier, donc une
IO en échec au 3ᵉ laissait les deux premiers en place.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from uhb.hub import guard
from uhb.hub.guard import WriteBatchError, commit
from uhb.hub.modes import ModeViolation, get_mode


class _GuardCrash(Exception):
    """Le guard qui plante : une exception quelconque, du moment qu'elle sort du guard."""


def _pages(tmp_path: Path, count: int) -> list[Path]:
    return [tmp_path / "uhb" / "pages" / f"p{index}.md" for index in range(1, count + 1)]


def _fail_on(calls: set[int], *, error: OSError | None = None):
    """A replacement for ``os.replace`` that fails on the given 1-based call numbers."""
    real = os.replace
    seen = {"n": 0}

    def replace(src, dst, *args, **kwargs):
        seen["n"] += 1
        if seen["n"] in calls:
            raise error or OSError(errno.EIO, "injected IO failure")
        return real(src, dst, *args, **kwargs)

    return replace


# --------------------------------------------------------------------------- #
# le guard plante → rien n'est écrit
# --------------------------------------------------------------------------- #
def test_a_crashing_guard_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def crash(*_args, **_kwargs):
        raise _GuardCrash("Guard crashed")

    monkeypatch.setattr(guard, "check", crash)
    target = _pages(tmp_path, 1)[0]

    with pytest.raises(_GuardCrash, match="Guard crashed"):
        commit(get_mode("dev"), [(target, "text")], project=tmp_path)

    assert not target.exists(), "un guard qui plante ne doit pas écrire"


def test_a_crashing_guard_leaves_an_existing_file_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _pages(tmp_path, 1)[0]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("ancien\n", encoding="utf-8")

    def crash(*_args, **_kwargs):
        raise _GuardCrash("Guard crashed")

    monkeypatch.setattr(guard, "check", crash)

    with pytest.raises(_GuardCrash, match="Guard crashed"):
        commit(get_mode("dev"), [(target, "ancien remplacé")], project=tmp_path)

    assert target.read_text(encoding="utf-8") == "ancien\n"


# --------------------------------------------------------------------------- #
# une IO échoue au k-ième fichier → le lot est restauré
# --------------------------------------------------------------------------- #
def test_a_failed_third_write_leaves_the_tree_exactly_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = _pages(tmp_path, 5)
    for page in pages[:2]:
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("avant\n", encoding="utf-8")

    monkeypatch.setattr(guard.os, "replace", _fail_on({3}))

    with pytest.raises(WriteBatchError):
        commit(get_mode("dev"), [(page, "après") for page in pages], project=tmp_path)

    for page in pages[:2]:
        assert page.read_text(encoding="utf-8") == "avant\n", f"{page.name} n'a pas été restauré"
    for page in pages[2:]:
        assert not page.exists(), f"{page.name} ne devait pas exister"
    assert list((tmp_path / "uhb" / "pages").glob("*.tmp")) == [], "aucun fichier temporaire"


def test_the_error_names_what_was_written_and_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = _pages(tmp_path, 3)
    for page in pages:  # tous existants : les trois remplacements sont réels
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("avant\n", encoding="utf-8")

    monkeypatch.setattr(guard.os, "replace", _fail_on({3}))

    with pytest.raises(WriteBatchError) as caught:
        commit(get_mode("dev"), [(page, "après") for page in pages], project=tmp_path)

    message = str(caught.value)
    assert "on file 3 of 3" in message, "l'erreur doit dire où le lot s'est arrêté"
    assert "2 restored" in message, "et que les deux premiers sont revenus en place"
    assert list(caught.value.restored) == ["uhb/pages/p2.md", "uhb/pages/p1.md"], (
        "restauration en ordre inverse de l'écriture, et les deux noms sont rendus"
    )
    assert caught.value.left_on_disk == (), "ici la restauration réussit"


def test_a_batch_that_cannot_roll_back_says_what_is_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Le pire cas : la restauration échoue aussi. L'erreur doit nommer le fichier.

    Sans cela, l'appelant reçoit « c'est cassé » et l'humain doit deviner lequel des trois
    fichiers contient désormais autre chose que ce qu'il avait.
    """
    pages = _pages(tmp_path, 3)
    for page in pages:
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("avant\n", encoding="utf-8")

    # 3ᵉ remplacement échoue, puis la première restauration échoue aussi.
    monkeypatch.setattr(guard.os, "replace", _fail_on({3, 4}))

    with pytest.raises(WriteBatchError) as caught:
        commit(get_mode("dev"), [(page, "après") for page in pages], project=tmp_path)

    assert caught.value.left_on_disk, "un état partiel doit être nommé, pas caché"
    stuck = caught.value.left_on_disk[0]
    assert stuck in str(caught.value)
    assert (tmp_path / stuck).read_text(encoding="utf-8") == "après", (
        "le fichier annoncé comme non restauré doit vraiment contenir le nouveau texte"
    )


def test_a_failed_staging_leaves_no_temporary_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Une panne pendant la mise en attente ne doit pas laisser de `.uhb-tmp`.

    Le fichier qui échoue n'est pas encore dans la liste des temporaires à nettoyer :
    sans un `unlink` dans `_stage` lui-même, il restait sur disque, et le prochain lot
    l'aurait écrasé sans que personne ne sache d'où il venait.
    """
    pages = _pages(tmp_path, 2)
    real_fsync = os.fsync
    seen = {"n": 0}

    def flaky_fsync(fd):
        seen["n"] += 1
        if seen["n"] == 2:
            raise OSError(errno.EIO, "injected fsync failure")
        return real_fsync(fd)

    monkeypatch.setattr(guard.os, "fsync", flaky_fsync)

    with pytest.raises(WriteBatchError) as caught:
        commit(get_mode("dev"), [(page, "texte") for page in pages], project=tmp_path)

    assert "nothing was written" in str(caught.value)
    assert caught.value.left_on_disk == ()
    assert list((tmp_path / "uhb" / "pages").glob("*.uhb-tmp")) == []
    for page in pages:
        assert not page.exists(), "aucune cible ne doit exister après une mise en attente ratée"


def test_the_same_path_twice_still_restores_the_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un lot qui nomme deux fois le même fichier : le dernier écrit gagne, puis tout revient.

    Comportement hérité (aucun gate ne refuse les doublons), documenté ici parce que le
    rollback doit rester correct dans ce cas : le second remplacement ne peut pas aboutir
    (son temporaire a déjà été consommé), et la restauration rend le contenu d'avant.
    """
    page = _pages(tmp_path, 1)[0]
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("avant\n", encoding="utf-8")
    monkeypatch.setattr(guard.os, "replace", _fail_on({2}, error=FileNotFoundError(errno.ENOENT, "gone")))

    with pytest.raises(WriteBatchError) as caught:
        commit(get_mode("dev"), [(page, "un"), (page, "deux")], project=tmp_path)

    assert page.read_text(encoding="utf-8") == "avant\n"
    assert caught.value.left_on_disk == ()


# --------------------------------------------------------------------------- #
# le gate lui-même ne bouge pas
# --------------------------------------------------------------------------- #
def test_a_refused_path_still_writes_nothing(tmp_path: Path) -> None:
    page = tmp_path / "uhb" / "pages" / "ok.md"

    with pytest.raises(ModeViolation):
        commit(get_mode("chat"), [(page, "text")], project=tmp_path)

    assert not page.exists()


def test_the_plan_is_returned_only_when_the_whole_batch_landed(tmp_path: Path) -> None:
    pages = _pages(tmp_path, 3)

    written = commit(get_mode("dev"), [(page, "texte") for page in pages], project=tmp_path)

    assert written == ["uhb/pages/p1.md", "uhb/pages/p2.md", "uhb/pages/p3.md"]
    assert all(page.read_text(encoding="utf-8") == "texte" for page in pages)

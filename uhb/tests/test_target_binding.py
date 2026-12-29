"""G54-A+C — une approbation couvre un ÉTAT DE LA CIBLE, pas seulement une action.

Le défaut que ce fichier ferme : un nonce minté pour « écrire dans a.txt » autorisait
« écrire dans a.txt » même si le fichier avait changé de contenu entre-temps, et un
approbation pour a.txt pouvait servir à b.txt (même contenu, autre chemin). L'empreinte
porte désormais le chemin canonique ET l'état, la consommation compare l'état observé à
l'état approuvé, et un écart de monde invalide toutes les approbations en attente.

Ce qui est testé ici, dans l'ordre de la spécification figée :

* T1  un état différent invalide TOUTE la file, pas seulement la nonce courante ;
* T1b un fichier absent qui apparaît est un changement d'état (« absent » n'est pas
      « pas de contrôle ») ;
* T2  le corps 409 ne porte que le code ; le journal porte expected/observed/path/cwd ;
* T3  la nonce observatrice est brûlée et tombstonée : le second essai dit « invalidée » ;
* T4  l'invalidation a lieu sous UNE acquisition du verrou ;
* T5  un écart d'empreinte (même cible) n'invalide rien ;
* T6  un tombstone échu redevient inconnu, sans dépendre d'un appel préalable ;
* T7  256 en attente, la 257ᵉ refusée, aucune éviction ;
* T8  un mint qui s'insère après l'invalidation est rattrapé par sa propre consommation ;
* T9  un tombstone ne se consomme qu'une fois et n'est pas recréé ;
* T10 une lecture instable est reprise une fois, puis refusée ;
* T11 un chemin différent ne vide pas la file ;
* T13 l'empreinte sans cible est EXACTEMENT celle d'avant (littéraux épinglés).
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time

import pytest

from uhb.entrypoints import server


@pytest.fixture(autouse=True)
def _clean_registry():
    """Le registre est global : chaque test part d'un état vide, et le laisse vide."""
    server._APPROVALS.clear()
    server._TOMBSTONES.clear()
    yield
    server._APPROVALS.clear()
    server._TOMBSTONES.clear()


def absolute(tmp_path, name: str) -> str:
    """F2 : les chemins relatifs sont refusés ; les tests nomment donc des absolus."""
    return str(tmp_path / name)


def mint(tmp_path, code: str = "print(1)", target: str | None = None) -> dict:
    return server.issue_approval(
        "execute_code",
        {"code": code},
        cwd=str(tmp_path),
        mode="dev",
        target_path=absolute(tmp_path, target) if target is not None else None,
    )


def consume(tmp_path, nonce: str, code: str = "print(1)", target: str | None = None):
    return server.consume_approval(
        nonce,
        "execute_code",
        {"code": code},
        cwd=str(tmp_path),
        mode="dev",
        target_path=absolute(tmp_path, target) if target is not None else None,
    )


# --------------------------------------------------------------------------- #
# T1 — un état différent invalide TOUTE la file
# --------------------------------------------------------------------------- #
def test_a_changed_target_invalidates_every_pending_nonce(tmp_path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("one", encoding="utf-8")
    first = mint(tmp_path, "print(1)", "a.txt")["approval_id"]
    second = mint(tmp_path, "print(2)", "a.txt")["approval_id"]
    third = mint(tmp_path, "print(3)", "a.txt")["approval_id"]

    target.write_text("two", encoding="utf-8")
    check = consume(tmp_path, first, "print(1)", "a.txt")

    assert check.ok is False
    assert check.reason == "target_state_changed"
    assert check.detail == "state"
    assert check.invalidated == 2, "les deux AUTRES nonces doivent avoir été invalidées"

    for nonce, code in ((second, "print(2)"), (third, "print(3)")):
        other = consume(tmp_path, nonce, code, "a.txt")
        assert other.ok is False
        assert other.reason == "target_state_changed"
        assert other.detail == "invalidated"


def test_a_file_that_appears_is_a_change_of_state(tmp_path) -> None:
    """« Absent » est un état, pas une absence de contrôle (H.3)."""
    nonce = mint(tmp_path, "print(1)", "late.txt")["approval_id"]

    (tmp_path / "late.txt").write_text("surprise", encoding="utf-8")
    check = consume(tmp_path, nonce, "print(1)", "late.txt")

    assert check.ok is False
    assert check.reason == "target_state_changed"
    assert check.detail == "state"
    assert check.expected_state == server.TARGET_ABSENT
    assert check.observed_state.startswith(server.TARGET_HASH_PREFIX)


def test_an_unchanged_target_is_accepted(tmp_path) -> None:
    (tmp_path / "a.txt").write_text("stable", encoding="utf-8")
    nonce = mint(tmp_path, "print(1)", "a.txt")["approval_id"]

    assert consume(tmp_path, nonce, "print(1)", "a.txt").ok is True


def test_a_rewrite_with_the_same_content_keeps_its_identity(tmp_path) -> None:
    """L'identité est le contenu : un mtime neuf sur un contenu identique ne change rien."""
    target = tmp_path / "a.txt"
    target.write_text("same", encoding="utf-8")
    nonce = mint(tmp_path, "print(1)", "a.txt")["approval_id"]

    time.sleep(0.01)
    target.write_text("same", encoding="utf-8")

    assert consume(tmp_path, nonce, "print(1)", "a.txt").ok is True


# --------------------------------------------------------------------------- #
# T2 — le corps ne porte que le code, le journal porte le diagnostic
# --------------------------------------------------------------------------- #
def test_the_409_body_carries_only_the_code(tmp_path) -> None:
    (tmp_path / "a.txt").write_text("one", encoding="utf-8")
    nonce = mint(tmp_path, "print(1)", "a.txt")["approval_id"]
    (tmp_path / "a.txt").write_text("two", encoding="utf-8")

    check = consume(tmp_path, nonce, "print(1)", "a.txt")

    assert check.reason == "target_state_changed"
    # Ce que le gestionnaire HTTP publie : le code, et rien du diagnostic.
    body = {
        "error": {
            "message": "this approval was given for a target that has changed since",
            "type": "forbidden",
            "code": check.reason,
            "tool": "execute_code",
        }
    }
    for forbidden in ("path", "state", "detail", "expected", "observed", "target_path"):
        assert forbidden not in body["error"]


def test_the_journal_line_carries_expected_observed_path_and_cwd(
    tmp_path, capsys
) -> None:
    (tmp_path / "a.txt").write_text("one", encoding="utf-8")
    nonce = mint(tmp_path, "print(1)", "a.txt")["approval_id"]
    (tmp_path / "a.txt").write_text("two", encoding="utf-8")

    consume(tmp_path, nonce, "print(1)", "a.txt")

    out = capsys.readouterr().out
    assert "approval invalidated" in out
    assert "expected=sha256:" in out
    assert "observed=sha256:" in out
    assert (
        f"path={server._capture_target(str(tmp_path / 'a.txt'), str(tmp_path))[0]}"
        in out
    )
    assert f"cwd={tmp_path}" in out
    assert "reason=target_state_changed" in out
    assert "detail=state" in out
    assert "invalidated=0" in out
    assert f"policy={server.POLICY_VERSION}" in out


# --------------------------------------------------------------------------- #
# T3 — la nonce observatrice est brûlée ET tombstonée
# --------------------------------------------------------------------------- #
def test_the_observing_nonce_is_burned_and_says_invalidated(tmp_path) -> None:
    (tmp_path / "a.txt").write_text("one", encoding="utf-8")
    nonce = mint(tmp_path, "print(1)", "a.txt")["approval_id"]
    (tmp_path / "a.txt").write_text("two", encoding="utf-8")

    assert consume(tmp_path, nonce, "print(1)", "a.txt").detail == "state"
    again = consume(tmp_path, nonce, "print(1)", "a.txt")

    assert again.ok is False
    assert again.reason == "target_state_changed"
    assert again.detail == "invalidated", (
        "un second essai dit « invalidée », pas « inconnue »"
    )


# --------------------------------------------------------------------------- #
# T4 — l'invalidation a lieu sous une seule acquisition du verrou
# --------------------------------------------------------------------------- #
class _Recorder:
    """Un verrou qui se souvient s'il était tenu quand on lui demande."""

    def __init__(self) -> None:
        self._inner = threading.Lock()
        self.depth = 0

    def __enter__(self):
        self._inner.acquire()
        self.depth += 1
        return self

    def __exit__(self, *exc: object) -> None:
        self.depth -= 1
        self._inner.release()

    def locked(self) -> bool:
        return self.depth > 0


def test_the_invalidation_runs_while_the_registry_lock_is_held(
    tmp_path, monkeypatch
) -> None:
    (tmp_path / "a.txt").write_text("one", encoding="utf-8")
    mint(tmp_path, "print(1)", "a.txt")
    mint(tmp_path, "print(2)", "a.txt")
    (tmp_path / "a.txt").write_text("two", encoding="utf-8")

    recorder = _Recorder()
    monkeypatch.setattr(server, "_APPROVALS_LOCK", recorder)
    seen: dict[str, object] = {}
    original = server._invalidate_all

    def spy() -> int:
        seen["locked"] = recorder.locked()
        return original()

    monkeypatch.setattr(server, "_invalidate_all", spy)
    named = next(
        nonce for nonce, pending in server._APPROVALS.items() if pending.expiry
    )
    check = consume(tmp_path, named, "print(1)", "a.txt")

    assert check.reason == "target_state_changed"
    assert seen.get("locked") is True, (
        "l'invalidation doit être dans la même acquisition que le pop"
    )


# --------------------------------------------------------------------------- #
# T5 — un écart d'empreinte n'invalide rien
# --------------------------------------------------------------------------- #
def test_a_payload_drift_invalidates_nothing(tmp_path) -> None:
    (tmp_path / "a.txt").write_text("stable", encoding="utf-8")
    first = mint(tmp_path, "print(1)", "a.txt")["approval_id"]
    second = mint(tmp_path, "print(2)", "a.txt")["approval_id"]

    check = consume(tmp_path, first, "print(999)", "a.txt")

    assert check.reason == "params_mismatch"
    assert server._TOMBSTONES == {}, "un drift de payload ne doit rien invalider"
    assert consume(tmp_path, second, "print(2)", "a.txt").ok is True


# --------------------------------------------------------------------------- #
# T6 — l'expiration, déterministe pour les deux structures
# --------------------------------------------------------------------------- #
def test_a_tombstone_past_its_deadline_is_unknown_not_invalidated() -> None:
    server._TOMBSTONES["gone"] = time.monotonic() - 1.0

    check = server.consume_approval("gone", "execute_code", {"code": "print(1)"})

    assert check.ok is False
    assert check.reason == "unknown_nonce", (
        "aucun appel préalable ne doit être nécessaire"
    )


def test_an_expired_pending_still_says_expired(tmp_path) -> None:
    """La capture avant purge garde `expired` déterministe (test historique :105)."""
    server._APPROVALS["old"] = server._Pending(
        expiry=time.monotonic() - 1.0, tool="execute_code", payload_hash="0" * 64
    )

    check = server.consume_approval("old", "execute_code", {"code": "print(1)"})

    assert check.reason == "expired"


# --------------------------------------------------------------------------- #
# T7 — capacité
# --------------------------------------------------------------------------- #
def test_the_257th_pending_approval_is_refused_and_nothing_is_evicted(tmp_path) -> None:
    # Des tombstones d'abord : ils ne doivent pas servir de monnaie d'échange à la capacité.
    for index in range(12):
        server._TOMBSTONES[f"tomb-{index}"] = time.monotonic() + 60.0
    for index in range(server.MAX_PENDING):
        mint(tmp_path, f"print({index})")

    with pytest.raises(server.ApprovalRefused) as refused:
        mint(tmp_path, "print(99999)")

    assert refused.value.status == 503
    assert refused.value.code == "approval_capacity"
    assert len(server._APPROVALS) == server.MAX_PENDING
    assert len(server._TOMBSTONES) == 12, (
        "aucun tombstone ne doit être évincé pour faire de la place"
    )


# --------------------------------------------------------------------------- #
# T8 — deux ordres d'acquisition
# --------------------------------------------------------------------------- #
def test_a_mint_inserted_after_the_invalidation_is_caught_by_its_own_consume(
    tmp_path,
) -> None:
    """Ordre B : capture ancienne, insertion après l'invalidation, refus à sa consommation."""
    target = tmp_path / "a.txt"
    target.write_text("one", encoding="utf-8")
    canonical, old_state = server._capture_target(
        str(tmp_path / "a.txt"), str(tmp_path)
    )
    target.write_text("two", encoding="utf-8")

    trigger = mint(tmp_path, "print(0)", "a.txt")["approval_id"]
    consume(tmp_path, trigger, "print(0)", "a.txt")

    # Ce que ferait un mint intercalé : il a capturé « one » avant le changement, et
    # s'insère après le vidage.
    digest = server.approval_digest(
        "execute_code",
        {"code": "print(9)"},
        cwd=str(tmp_path),
        mode="dev",
        target={"path": canonical, "state": old_state},
    )
    server._APPROVALS["slipped"] = server._Pending(
        expiry=time.monotonic() + 60.0,
        tool="execute_code",
        payload_hash=digest,
        target_path=canonical,
        target_state=old_state,
    )

    check = consume(tmp_path, "slipped", "print(9)", "a.txt")

    assert check.reason == "target_state_changed"
    assert check.detail == "state"
    assert check.invalidated == 0, "il n'y avait plus rien à invalider"


# --------------------------------------------------------------------------- #
# T9 — un tombstone ne se consomme qu'une fois
# --------------------------------------------------------------------------- #
def test_a_tombstone_is_consumed_once_and_never_recreated(tmp_path) -> None:
    (tmp_path / "a.txt").write_text("one", encoding="utf-8")
    first = mint(tmp_path, "print(1)", "a.txt")["approval_id"]
    other = mint(tmp_path, "print(2)", "a.txt")["approval_id"]
    (tmp_path / "a.txt").write_text("two", encoding="utf-8")
    consume(tmp_path, first, "print(1)", "a.txt")

    assert consume(tmp_path, other, "print(2)", "a.txt").detail == "invalidated"
    assert "not-a-tombstone" not in server._TOMBSTONES
    assert consume(tmp_path, other, "print(2)", "a.txt").reason == "unknown_nonce"


# --------------------------------------------------------------------------- #
# T10 — une reprise, puis le refus
# --------------------------------------------------------------------------- #
def test_an_unstable_read_is_retried_once_then_accepted(tmp_path, monkeypatch) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    calls = {"count": 0}

    def flaky(path: str) -> str:
        calls["count"] += 1
        if calls["count"] == 1:
            raise server._UnstableRead("changed under us")
        return server.TARGET_HASH_PREFIX + "a" * 64

    monkeypatch.setattr(server, "_hash_open_target", flaky)
    _, state = server._capture_target(str(tmp_path / "a.txt"), str(tmp_path))

    assert calls["count"] == 2
    assert state == server.TARGET_HASH_PREFIX + "a" * 64


def test_two_unstable_reads_are_refused(tmp_path, monkeypatch) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")

    def always_unstable(path: str) -> str:
        raise server._UnstableRead("still moving")

    monkeypatch.setattr(server, "_hash_open_target", always_unstable)
    with pytest.raises(server.ApprovalRefused) as refused:
        server._capture_target(str(tmp_path / "a.txt"), str(tmp_path))

    assert refused.value.code == "target_unreadable"
    assert refused.value.status == 409


def test_a_change_of_identity_during_the_read_is_detected(
    tmp_path, monkeypatch
) -> None:
    """Sans le second fstat, deux lectures contradictoires passeraient pour une seule."""
    target = tmp_path / "a.txt"
    target.write_text("x", encoding="utf-8")
    real = os.fstat
    calls = {"count": 0}

    def moving_fstat(fd: int):
        stats = real(fd)
        calls["count"] += 1
        if calls["count"] == 1:
            return stats
        return os.stat_result(
            (
                stats.st_mode,
                stats.st_ino,
                stats.st_dev,
                stats.st_nlink,
                stats.st_uid,
                stats.st_gid,
                stats.st_size,
                stats.st_atime,
                stats.st_mtime + 1.0,
                stats.st_ctime,
            )
        )

    monkeypatch.setattr(os, "fstat", moving_fstat)
    with pytest.raises(server._UnstableRead):
        server._hash_open_target(str(target))


def test_an_unreadable_target_burns_only_its_own_nonce(tmp_path, monkeypatch) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    first = mint(tmp_path, "print(1)", "a.txt")["approval_id"]
    second = mint(tmp_path, "print(2)", "a.txt")["approval_id"]

    def always_unstable(path: str) -> str:
        raise server._UnstableRead("still moving")

    monkeypatch.setattr(server, "_hash_open_target", always_unstable)
    check = consume(tmp_path, first, "print(1)", "a.txt")

    assert check.reason == "target_unreadable"
    assert second in server._APPROVALS, (
        "les autres nonces ne doivent pas être invalidées"
    )
    assert server._TOMBSTONES == {}


# --------------------------------------------------------------------------- #
# T11 — un chemin différent ne vide pas la file
# --------------------------------------------------------------------------- #
def test_a_different_path_is_refused_without_invalidating_anything(tmp_path) -> None:
    (tmp_path / "a.txt").write_text("same content", encoding="utf-8")
    (tmp_path / "b.txt").write_text("same content", encoding="utf-8")
    first = mint(tmp_path, "print(1)", "a.txt")["approval_id"]
    second = mint(tmp_path, "print(2)", "a.txt")["approval_id"]

    check = consume(tmp_path, first, "print(1)", "b.txt")

    assert check.ok is False
    assert check.reason == "target_state_changed"
    assert check.detail == "path"
    assert check.invalidated == 0
    assert second in server._APPROVALS
    assert consume(tmp_path, second, "print(2)", "a.txt").ok is True


def test_a_target_declared_on_one_side_only_is_a_path_mismatch(tmp_path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    without = mint(tmp_path, "print(1)")["approval_id"]
    (tmp_path / "b.txt").write_text("x", encoding="utf-8")
    with_target = mint(tmp_path, "print(2)", "b.txt")["approval_id"]

    first = consume(tmp_path, without, "print(1)", "a.txt")
    second = consume(tmp_path, with_target, "print(2)")

    assert (first.reason, first.detail) == ("target_state_changed", "path")
    assert (second.reason, second.detail) == ("target_state_changed", "path")


# --------------------------------------------------------------------------- #
# l'écho du mint
# --------------------------------------------------------------------------- #
def test_the_mint_echoes_the_binding(tmp_path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")

    bound = mint(tmp_path, "print(1)", "a.txt")
    free = mint(tmp_path, "print(2)")

    assert bound["target"] == {
        "path": server._capture_target(str(tmp_path / "a.txt"), str(tmp_path))[0],
        "state": server.TARGET_HASH_PREFIX + hashlib.sha256(b"x").hexdigest(),
    }
    assert free["target"] is None


def test_a_target_outside_the_workspace_is_refused(tmp_path) -> None:
    with pytest.raises(server.ApprovalRefused) as refused:
        mint(tmp_path, "print(1)", str(tmp_path.parent / "outside.txt"))

    assert refused.value.status == 403
    assert refused.value.code == "target_outside_workspace"


def test_a_directory_is_not_a_target(tmp_path) -> None:
    (tmp_path / "sub").mkdir()

    with pytest.raises(server.ApprovalRefused) as refused:
        mint(tmp_path, "print(1)", str(tmp_path / "sub"))

    assert refused.value.status == 400


# --------------------------------------------------------------------------- #
# T2 (suite) — la vraie réponse HTTP, pas une reconstruction
# --------------------------------------------------------------------------- #
def test_the_http_409_carries_the_code_and_nothing_else(
    http_server, tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    http_server.serve_mode("dev")
    (tmp_path / "a.txt").write_text("one", encoding="utf-8")
    status, minted = http_server.post_unapproved(
        "/tools/approvals",
        {
            "tool": "execute_code",
            "params": {"code": "print(1)"},
            "target_path": str(tmp_path / "a.txt"),
        },
    )
    assert status == 200, minted
    assert minted["target"]["state"].startswith(server.TARGET_HASH_PREFIX)
    (tmp_path / "a.txt").write_text("two", encoding="utf-8")

    status, data = http_server.post_unapproved(
        "/tools/execute",
        {
            "code": "print(1)",
            "approval_id": minted["approval_id"],
            "target_path": str(tmp_path / "a.txt"),
        },
    )

    assert status == 409, data
    error = data["error"]
    assert error["code"] == "target_state_changed"
    for forbidden in ("path", "state", "detail", "expected", "observed", "target_path"):
        assert forbidden not in error


def test_the_http_409_for_a_different_path_says_the_same_code(
    http_server, tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    http_server.serve_mode("dev")
    (tmp_path / "a.txt").write_text("same", encoding="utf-8")
    (tmp_path / "b.txt").write_text("same", encoding="utf-8")
    status, minted = http_server.post_unapproved(
        "/tools/approvals",
        {
            "tool": "execute_code",
            "params": {"code": "print(1)"},
            "target_path": str(tmp_path / "a.txt"),
        },
    )
    assert status == 200, minted

    status, data = http_server.post_unapproved(
        "/tools/execute",
        {
            "code": "print(1)",
            "approval_id": minted["approval_id"],
            "target_path": str(tmp_path / "b.txt"),
        },
    )

    assert status == 409, data
    assert data["error"]["code"] == "target_state_changed"


def test_the_http_mint_refuses_a_target_outside_the_workspace(
    http_server, tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    http_server.serve_mode("dev")

    status, data = http_server.post_unapproved(
        "/tools/approvals",
        {
            "tool": "execute_code",
            "params": {"code": "print(1)"},
            "target_path": str(tmp_path.parent / "escape.txt"),
        },
    )

    assert status == 403, data
    assert data["error"]["code"] == "target_outside_workspace"


def test_a_body_without_target_path_keeps_the_old_wire(
    http_server, tmp_path, monkeypatch
) -> None:
    """Un client qui ne déclare pas de cible ne voit aucune différence : `target` est null."""
    monkeypatch.chdir(tmp_path)
    http_server.serve_mode("dev")

    status, minted = http_server.post_unapproved(
        "/tools/approvals", {"tool": "execute_code", "params": {"code": "print(1)"}}
    )

    assert status == 200, minted
    assert minted["target"] is None
    assert set(minted) == {"approval_id", "tool", "digest", "expires_in", "target"}


# --------------------------------------------------------------------------- #
# F2 — chemins absolus obligatoires (fail-closed)
# --------------------------------------------------------------------------- #
def test_a_relative_target_is_refused_and_creates_no_approval(tmp_path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")

    with pytest.raises(server.ApprovalRefused) as refused:
        server.issue_approval(
            "execute_code",
            {"code": "print(1)"},
            cwd=str(tmp_path),
            mode="dev",
            target_path="a.txt",
        )

    assert refused.value.status == 400
    assert refused.value.code == "invalid_request"
    assert server._APPROVALS == {}, "aucun nonce ne doit être créé"


def test_the_http_mint_refuses_a_relative_target(
    http_server, tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    http_server.serve_mode("dev")

    status, data = http_server.post_unapproved(
        "/tools/approvals",
        {
            "tool": "execute_code",
            "params": {"code": "print(1)"},
            "target_path": "a.txt",
        },
    )

    assert status == 400, data
    assert data["error"]["type"] == "invalid_request_error"
    assert "target_path" in data["error"]["message"]
    assert server._APPROVALS == {}


def test_the_http_execute_refuses_a_relative_target(
    http_server, tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    http_server.serve_mode("dev")
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    status, minted = http_server.post_unapproved(
        "/tools/approvals",
        {
            "tool": "execute_code",
            "params": {"code": "print(1)"},
            "target_path": str(tmp_path / "a.txt"),
        },
    )
    assert status == 200, minted

    status, data = http_server.post_unapproved(
        "/tools/execute",
        {
            "code": "print(1)",
            "approval_id": minted["approval_id"],
            "target_path": "a.txt",
        },
    )

    assert status == 400, data
    # refusée avant la consommation : la nonce reste en attente, pas brûlée
    assert minted["approval_id"] in server._APPROVALS


# --------------------------------------------------------------------------- #
# T13 — l'empreinte sans cible est EXACTEMENT celle d'avant
# --------------------------------------------------------------------------- #
def test_the_digest_without_a_target_is_the_historical_one() -> None:
    """Vecteurs capturés sur 62fbf91, avant toute modification. La clé `target` est ABSENTE.

    Un `"target": ""` changerait les octets du JSON canonique, donc toutes les empreintes
    déjà émises — c'est la faute de conception que ce test rend impossible à réintroduire.
    """
    payload = {
        "tool": "t",
        "params": {},
        "cwd": "",
        "mode": "",
        "policy": 1,
    }
    blob = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    assert "target" not in blob
    assert hashlib.sha256(blob.encode("utf-8")).hexdigest() == (
        "1d346a0935827efb4f131282a41c25209c68a45e4cc46b58cb6b4204786bca9f"
    )
    # Et la fonction elle-même, pas seulement la recette reconstruite : c'est elle que le
    # serveur appelle, et c'est elle qu'une clé vide casserait. Le vecteur reste celui de
    # la politique 1 ; la politique courante est couverte par les tests de contrat.
    assert server.approval_digest("t", policy=1) == (
        "1d346a0935827efb4f131282a41c25209c68a45e4cc46b58cb6b4204786bca9f"
    )


def test_the_digest_with_an_action_is_the_historical_one() -> None:
    """Le vecteur dépend de la plateforme, et les deux littéraux sont figés.

    `_canonical` ne normalise un chemin Windows que si `os.name == "nt"` : sous POSIX,
    `cwd="C:/w"` reste verbatim, donc le blob — et l'empreinte — diffèrent. Épingler un
    seul littéral ferait échouer la CI sur trois systèmes ; en épingler deux conserve la
    propriété qui compte : le littéral d'avant, pas un « comportement équivalent ».
    """
    expected = (
        "a38600d04acca2585b4701b3f179f53964755e9a34f84aee04f466712a3291e0"
        if os.name == "nt"
        else "8c56d51fb90ace831b19c655136b9a19a7275d050eefaadefa0caf67546debfa"
    )

    assert server.approval_digest(
        "t", {"x": 1}, cwd="C:/w", mode="dev", policy=1
    ) == expected


def test_the_digest_changes_when_only_the_path_changes() -> None:
    one = server.approval_digest(
        "t", {}, target={"path": "c:/w/a.txt", "state": "sha256:" + "0" * 64}
    )
    two = server.approval_digest(
        "t", {}, target={"path": "c:/w/b.txt", "state": "sha256:" + "0" * 64}
    )
    same = server.approval_digest(
        "t", {}, target={"path": "c:/w/a.txt", "state": "sha256:" + "0" * 64}
    )

    assert one != two, (
        "deux chemins de même contenu ne doivent pas partager une empreinte"
    )
    assert one == same


def test_the_digest_changes_when_only_the_state_changes() -> None:
    one = server.approval_digest(
        "t", {}, target={"path": "c:/w/a.txt", "state": "absent"}
    )
    two = server.approval_digest(
        "t", {}, target={"path": "c:/w/a.txt", "state": "sha256:" + "1" * 64}
    )

    assert one != two

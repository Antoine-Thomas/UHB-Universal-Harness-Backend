"""G19 — la machine est mesurée, le catalogue est une politique, l'accord est un clic.

Ce que ces tests prouvent, et rien de plus :

* le profil ne devine rien (``unknown`` nomme ce qui manque) ;
* ``recommend`` est une fonction pure : quatre profils, quatre réponses différentes,
  et jamais une entrée qui ne tient pas ;
* le MoE déchargé en RAM est proposé **avec** son avertissement et **jamais**
  coché d'avance ;
* aucun téléchargement ne part sans ``accept: true`` (compteur d'appels à zéro) ;
* les routes ``/machine/*`` et ``/models/*`` passent par le vrai serveur.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import sys
from typing import Any
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from uhb.core import machine


def _wait_done(run_id: str, timeout: float = 10.0) -> dict:
    """Attend l'état final ; sous charge, un fil peut mettre plus de 2 s."""
    deadline = time.monotonic() + timeout
    state = machine.pull_status(run_id)
    while state["state"] not in {"done", "failed", "state_lost"} and time.monotonic() < deadline:
        time.sleep(0.02)
        state = machine.pull_status(run_id)
    return state


def profile(
    vram: float | None = 8.0,
    ram_free: float | None = 46.0,
    ram_total: float | None = 64.0,
) -> dict:
    gpu = (
        None
        if vram is None
        else {
            "vendor": "nvidia",
            "name": "RTX 3070 Ti",
            "vram_total_gb": 8.0,
            "vram_free_gb": vram,
            "source": "test",
        }
    )
    return {
        "os": "Windows",
        "arch": "AMD64",
        "python": "3.10.0",
        "cpu": {"model": "test", "cores": 16},
        "ram": {"total_gb": ram_total, "free_gb": ram_free, "source": "test"},
        "disk": {"home_free_gb": 800.0},
        "gpu": gpu,
        "unknown": [] if gpu else ["gpu"],
    }


CATALOG = machine.load_catalog()


# --- le catalogue ---------------------------------------------------------- #


def test_the_catalog_refuses_an_incomplete_entry(tmp_path: Path) -> None:
    broken = tmp_path / "catalog.json"
    broken.write_text(
        json.dumps({"version": "0", "entries": [{"id": "x", "engine": "ollama"}]}),
        encoding="utf-8",
    )

    with pytest.raises(machine.MachineError, match="entrée incomplète"):
        machine.load_catalog(broken)


def test_inkling_is_present_but_not_presented_as_safe() -> None:
    entry = next(e for e in CATALOG["entries"] if e["id"].startswith("inkling-2-mini"))

    assert entry["file_gb"] == 18.0
    assert entry["needs"]["vram_gb"] == 19.3
    assert entry["moe"] is True and entry["offloadable"] is True
    assert entry["verified"] is False, "aucun hash publié, aucune mesure locale"
    assert entry["license"] == "Apache-2.0"
    assert "ne tient pas en 8 Go" in entry["notes"]


# --- recommandation -------------------------------------------------------- #


def test_eight_gigabytes_gets_the_biggest_that_really_fits() -> None:
    verdict = machine.recommend(profile(8.0, 46.0), CATALOG)

    assert verdict["entry"]["id"] == "qwen2.5:7b"
    assert verdict["entry"]["mode"] == "vram"
    assert verdict["entry"]["default_checked"] is True
    inkling = next(a for a in verdict["alternatives"] if a["id"].startswith("inkling"))
    assert inkling["mode"] == "offload"
    assert inkling["default_checked"] is False
    assert "ne tient pas en 8 Go de VRAM" in inkling["warning"]


def test_four_gigabytes_descends_instead_of_pretending() -> None:
    verdict = machine.recommend(profile(4.0, 46.0), CATALOG)

    assert verdict["entry"]["id"] == "lfm3"
    assert verdict["entry"]["needs"]["vram_gb"] <= 4.0


def test_twenty_four_gigabytes_reaches_the_mini() -> None:
    verdict = machine.recommend(profile(24.0, 200.0), CATALOG)

    assert verdict["entry"]["id"].startswith("inkling-2-mini")
    assert verdict["entry"]["mode"] == "vram"
    assert verdict["entry"]["verified"] is False


def test_a_small_machine_cannot_offload_the_mini() -> None:
    """8 Go de VRAM + 8 Go de RAM ne couvrent pas 19,3 + 0,8 : refus, pas espoir."""
    verdict = machine.recommend(profile(8.0, 8.0, 16.0), CATALOG)

    assert verdict["entry"]["id"] == "qwen2.5:7b"
    assert verdict["alternatives"] == []


def test_a_dense_model_is_never_offloaded() -> None:
    """Le déchargement RAM ne se justifie que pour des experts : pas pour qwen3.5."""
    verdict = machine.recommend(profile(4.0, 400.0), CATALOG)

    assert verdict["entry"]["id"] == "lfm3"
    assert all(a["id"] != "qwen3.5:9b" for a in verdict["alternatives"])


def test_an_unmeasured_gpu_gets_the_prudent_tier() -> None:
    verdict = machine.recommend(profile(None), CATALOG)

    assert verdict["entry"]["mode"] == "cpu"
    assert verdict["entry"]["needs"]["vram_gb"] <= machine.CPU_ONLY_MAX_GB
    assert any("VRAM non mesurée" in reason for reason in verdict["reasons"])


def test_recommend_is_pure() -> None:
    measured = profile(8.0, 46.0)

    first = machine.recommend(measured, CATALOG)
    second = machine.recommend(measured, CATALOG)

    assert first == second


def test_a_running_engine_explains_the_missing_vram() -> None:
    """Mesuré le 12/12 : 0,4 Go libres et « aucun modèle ne tient », alors qu'un
    modèle tournait. La phrase doit nommer le moteur, pas la carte."""
    measured = profile(0.4, 46.0)
    measured["engines"] = {
        "any": True,
        "running": [{"kind": "llama.cpp", "url": "http://127.0.0.1:8000"}],
    }

    verdict = machine.recommend(measured, CATALOG)

    joined = " ".join(verdict["reasons"])
    assert verdict["entry"] is None
    assert "un moteur local tourne déjà" in joined
    assert "llama.cpp sur http://127.0.0.1:8000" in joined
    assert "l'arrêter libère sa VRAM" in joined


def test_without_an_engine_the_old_sentence_stays() -> None:
    verdict = machine.recommend(profile(0.4, 46.0), CATALOG)

    joined = " ".join(verdict["reasons"])
    assert "aucun modèle du catalogue ne tient" in joined
    assert "moteur local tourne" not in joined, "aucun moteur ne répond : ne rien inventer"


def test_measure_engines_names_only_what_answers(monkeypatch) -> None:
    monkeypatch.setattr(machine, "_engine_answers", lambda url, path: url.endswith(":11434"))

    engines = machine.measure_engines()

    assert engines["any"] is True
    assert engines["running"] == [{"kind": "ollama", "url": "http://127.0.0.1:11434"}]


def test_measure_profile_carries_the_engines_block(monkeypatch) -> None:
    monkeypatch.setattr(machine, "measure_gpu", lambda: None)
    monkeypatch.setattr(
        machine, "_ram", lambda: {"total_gb": 64.0, "free_gb": 40.0, "source": "test"}
    )
    monkeypatch.setattr(
        machine,
        "measure_engines",
        lambda: {"any": True, "running": [{"kind": "ollama", "url": "u"}]},
    )

    assert machine.measure_profile()["engines"] == {
        "any": True,
        "running": [{"kind": "ollama", "url": "u"}],
    }


# --- profil mesuré --------------------------------------------------------- #


def test_a_missing_probe_becomes_unknown_not_a_number(monkeypatch) -> None:
    monkeypatch.setattr(machine, "measure_gpu", lambda: None)
    monkeypatch.setattr(
        machine, "_ram", lambda: {"total_gb": None, "free_gb": None, "source": None}
    )
    # Aucune sonde réseau dans un test : les deux moteurs connus répondent « non ».
    monkeypatch.setattr(machine, "measure_engines", lambda: {"any": False, "running": []})

    measured = machine.measure_profile()

    assert measured["gpu"] is None
    assert "gpu" in measured["unknown"]
    assert "ram_free_gb" in measured["unknown"]


def test_the_real_profile_measures_something_here() -> None:
    measured = machine.measure_profile()

    assert measured["os"] in {"Windows", "Linux", "Darwin"}
    assert measured["cpu"]["cores"] and measured["cpu"]["cores"] > 0
    # La VRAM est lue par nvidia-smi sur ce poste ; ailleurs elle reste inconnue,
    # et c'est `unknown` qui le dit.
    assert measured["gpu"] is None or measured["gpu"]["source"]


# --- la porte d'accord ----------------------------------------------------- #


def test_no_accept_means_no_download(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("UHB_MODELS_STATUS_DIR", str(tmp_path))
    calls: list[str] = []

    def fake_pull(tag: str, progress: Any = None) -> dict[str, Any]:
        calls.append(tag)
        return {}

    monkeypatch.setattr(machine, "_ollama_pull", fake_pull)

    with pytest.raises(machine.MachineError) as refusal:
        machine.start_pull(
            "qwen2.5:7b", accept=False, profile=profile(8.0), catalog=CATALOG
        )

    assert refusal.value.status == 403
    assert "accord explicite" in str(refusal.value)
    assert calls == [], "aucun appel à Ollama sans accord"
    assert list(tmp_path.glob("pull-*.json")) == [], "aucun fichier de suivi non plus"


def test_accepting_starts_one_pull_and_records_it(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("UHB_MODELS_STATUS_DIR", str(tmp_path))
    seen: list[str] = []

    def fake_pull(tag: str, progress=None):
        seen.append(tag)
        if progress:
            progress({"status": "pulling manifest"})
        return {"status": "success"}

    monkeypatch.setattr(machine, "_ollama_pull", fake_pull)

    started = machine.start_pull(
        "qwen2.5:7b", accept=True, profile=profile(8.0), catalog=CATALOG
    )
    assert started["started"] is True
    assert started["mode"] == "vram"

    final = _wait_done(started["id"])

    assert seen == ["qwen2.5:7b"]
    assert final["state"] == "done", final


def test_a_model_that_does_not_fit_is_refused_even_with_accept() -> None:
    entry = next(e for e in CATALOG["entries"] if e["id"].startswith("inkling-2-mini"))

    with pytest.raises(machine.MachineError) as refusal:
        machine.authorise_pull(entry, profile(8.0, 8.0, 16.0), accept=True)

    assert refusal.value.status == 409
    assert "19.3 Go" in str(refusal.value)


def test_the_offload_mode_is_named_when_it_is_the_one_used() -> None:
    entry = next(e for e in CATALOG["entries"] if e["id"].startswith("inkling-2-mini"))

    assert (
        machine.authorise_pull(entry, profile(8.0, 46.0, 64.0), accept=True)
        == "offload"
    )


# --- les routes réelles ---------------------------------------------------- #


@pytest.fixture()
def server(monkeypatch, tmp_path: Path):
    from uhb.entrypoints import server as server_module

    monkeypatch.setenv("UHB_MODELS_STATUS_DIR", str(tmp_path))
    monkeypatch.setattr(machine, "measure_profile", lambda: profile(8.0, 46.0))
    httpd = server_module.make_server(0, "127.0.0.1")
    threading.Thread(
        target=lambda: httpd.serve_forever(poll_interval=0.01), daemon=True
    ).start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


def _call(port: int, method: str, path: str, payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"} if body else {}
    conn.request(method, path, body=body, headers=headers)
    response = conn.getresponse()
    data = json.loads(response.read().decode() or "null")
    conn.close()
    return response.status, data


def test_the_catalog_is_readable_through_the_api(server) -> None:
    status, data = _call(server, "GET", "/models/catalog")

    assert status == 200
    assert data["version"] == "1"


def test_the_profile_route_answers_with_the_measured_shape(server) -> None:
    status, data = _call(server, "GET", "/machine/profile")

    assert status == 200
    assert data["gpu"]["vram_free_gb"] == 8.0
    assert "unknown" in data


def test_the_scan_route_recommends_and_counts_nothing(server, tmp_path: Path) -> None:
    status, data = _call(server, "POST", "/machine/scan", {})

    assert status == 200
    assert data["entry"]["id"] == "qwen2.5:7b"
    assert list(tmp_path.glob("pull-*.json")) == [], "un scan ne télécharge rien"


def test_the_pull_route_refuses_without_accept(server) -> None:
    status, data = _call(server, "POST", "/models/pull", {"entry_id": "qwen2.5:7b"})

    assert status == 403
    assert "accord explicite" in data["error"]["message"]


def test_the_pull_route_starts_with_accept(server, monkeypatch, tmp_path: Path) -> None:
    seen: list[str] = []

    def fake_pull(tag: str, progress: Any = None) -> dict[str, Any]:
        seen.append(tag)
        return {"status": "success"}

    monkeypatch.setattr(machine, "_ollama_pull", fake_pull)

    status, data = _call(
        server, "POST", "/models/pull", {"entry_id": "qwen2.5:7b", "accept": True}
    )

    assert status == 202
    assert data["started"] is True
    assert _wait_done(data["id"])["state"] == "done"
    assert seen == ["qwen2.5:7b"]
    follow_status, follow = _call(server, "GET", data["status_url"])
    assert follow_status == 200 and follow["state"] == "done"


def test_a_refused_replacement_does_not_lose_the_final_state(
    tmp_path: Path, monkeypatch,
) -> None:
    """Un refus passager du remplacement ne doit pas perdre un succès.

    Mesuré le 29/11 sous Windows : `os.replace` échoue avec WinError 5 tant qu'un
    autre handle lit la cible ; le worker publiait `failed` alors que le
    téléchargement avait réussi.

    Le refus est SIMULE, pas provoqué par un vrai handle : sous POSIX `rename()`
    réussit sur un fichier ouvert, donc un test à vrai handle passe là-bas même
    SANS le correctif et ne prouve rien. Le même scénario (trois refus, puis
    succès) est ici éprouvé sur les trois OS.
    """
    monkeypatch.setenv("UHB_MODELS_STATUS_DIR", str(tmp_path))
    monkeypatch.setattr(machine, "measure_profile", lambda: profile(8.0, 46.0))
    monkeypatch.setattr(machine, "STATE_WRITE_BUDGET", 2.0, raising=False)
    real_replace = os.replace
    refusals = {"left": 0}

    def refuse_three_times(src, dst):
        if refusals["left"] > 0:
            refusals["left"] -= 1
            raise PermissionError(13, "la cible est tenue par un lecteur")
        return real_replace(src, dst)

    monkeypatch.setattr(machine.os, "replace", refuse_three_times)

    def pull(tag: str, progress=None) -> dict:
        refusals["left"] = 3  # l'écriture finale sera refusée trois fois
        return {"status": "success"}

    machine.start_pull("qwen2.5:7b", True, token="lecteur", pull_fn=pull)

    assert _wait_done("lecteur")["state"] == "done"


def test_a_file_that_stays_locked_names_a_lost_state_not_a_failed_download(
    tmp_path: Path, monkeypatch,
) -> None:
    """Écriture impossible = état perdu, pas « téléchargement échoué ».

    Le pull a réussi ; c'est l'état qui n'a pas pu être écrit. Nommer l'échec du
    pull ferait relancer un téléchargement d'un modèle déjà présent, et la cause
    (un verrou sur un fichier) disparaîtrait derrière un faux diagnostic.

    Refus simulé (voir le test précédent) : sous POSIX un handle ouvert ne bloque
    pas `os.replace`, donc un verrou « réel » n'y produirait jamais cet état.
    """
    monkeypatch.setenv("UHB_MODELS_STATUS_DIR", str(tmp_path))
    monkeypatch.setattr(machine, "measure_profile", lambda: profile(8.0, 46.0))
    monkeypatch.setattr(machine, "STATE_WRITE_BUDGET", 0.1, raising=False)
    real_replace = os.replace
    calls = {"n": 0}

    def refuse_after_start(src, dst):
        calls["n"] += 1
        if calls["n"] > 1:  # le premier remplacement (« starting ») passe
            raise PermissionError(13, "la cible est tenue par un lecteur")
        return real_replace(src, dst)

    monkeypatch.setattr(machine.os, "replace", refuse_after_start)

    def fake_pull(tag: str, progress: Any = None) -> dict[str, Any]:
        return {"status": "success"}

    machine.start_pull(
        "qwen2.5:7b", True, token="verrou",
        pull_fn=fake_pull,
    )

    state = _wait_done("verrou")

    assert state["state"] == "state_lost", state
    assert "état" in state["error"] and "a réussi" in state["error"], state["error"]


def test_a_read_during_a_replacement_waits_instead_of_failing(tmp_path: Path, monkeypatch) -> None:
    """Une lecture qui tombe pendant le remplacement attend, elle n'échoue pas.

    Mesuré le 29/11 sur la suite UHB : `test_the_pull_route_starts_with_accept` a
    échoué en `PermissionError: [Errno 13]` sur `read_text`, pendant qu'un worker
    remplaçait le fichier d'état. Le fichier n'avait pas disparu : il changeait.
    """
    target = tmp_path / "pull-course.json"
    target.write_text('{"state": "done"}', encoding="utf-8")
    original = Path.read_text
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        if self == target and calls["n"] == 0:
            calls["n"] += 1
            raise PermissionError(13, "en cours de remplacement")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky)
    read = getattr(machine, "_read_status", lambda path: json.loads(path.read_text(encoding="utf-8")))

    assert read(target)["state"] == "done", "une course de lecture ne doit pas remonter"


def test_a_locked_progress_update_does_not_abort_the_download(
    tmp_path: Path, monkeypatch,
) -> None:
    """Une mise à jour d'affichage perdue ne doit pas tuer le téléchargement.

    `progress()` passe par `write()` : si l'écriture échoue, l'exception remonte
    DANS le pull (`_ollama_pull` appelle `on_progress` sans try) et interrompt le
    téléchargement pour une simple écriture d'affichage. La progression est au
    mieux-effort : seule l'écriture finale fait foi.

    Refus simulé pendant les seules écritures de progression, succès pour l'état
    final : le scénario tient sur les trois OS, là où un handle réel ne bloque
    que sous Windows.
    """
    monkeypatch.setenv("UHB_MODELS_STATUS_DIR", str(tmp_path))
    monkeypatch.setattr(machine, "measure_profile", lambda: profile(8.0, 46.0))
    monkeypatch.setattr(machine, "STATE_WRITE_BUDGET", 0.05, raising=False)
    real_replace = os.replace
    refusing = {"on": False}

    def refuse_while_on(src, dst):
        if refusing["on"]:
            raise PermissionError(13, "la cible est tenue par un lecteur")
        return real_replace(src, dst)

    monkeypatch.setattr(machine.os, "replace", refuse_while_on)

    def pull(tag: str, progress=None) -> dict:
        refusing["on"] = True  # l'écriture de progression est refusée…
        progress({"completed": 1, "total": 2})
        refusing["on"] = False  # …l'état final, lui, passe
        return {"status": "success"}

    machine.start_pull("qwen2.5:7b", True, token="progression", pull_fn=pull)

    assert _wait_done("progression")["state"] == "done"


@pytest.mark.skipif(
    sys.platform != "win32",
    reason=(
        "un handle ouvert ne bloque `os.replace` que sous Windows : c'est le "
        "mécanisme réel du défaut, et `rename()` réussit sur un fichier ouvert "
        "sous POSIX. Ce test ne prouve rien ailleurs, il est donc sauté là-bas "
        "plutôt que compté vert."
    ),
)
def test_windows_a_real_open_handle_still_lets_the_final_state_land(
    tmp_path: Path, monkeypatch,
) -> None:
    """Le mécanisme réel, sans simulation : un handle Windows bloque le remplacement.

    Les autres tests simulent le refus pour être portables ; celui-ci tient
    réellement le fichier ouvert, comme le panneau le fait en interrogeant l'état
    toutes les 20 ms. Il resterait vrai même si la simulation changeait de forme.
    """
    monkeypatch.setenv("UHB_MODELS_STATUS_DIR", str(tmp_path))
    monkeypatch.setattr(machine, "measure_profile", lambda: profile(8.0, 46.0))
    monkeypatch.setattr(machine, "STATE_WRITE_BUDGET", 2.0, raising=False)
    release = threading.Event()

    def pull(tag: str, progress=None) -> dict:
        def hold() -> None:
            handle = open(  # noqa: SIM115 - le handle doit rester ouvert
                tmp_path / "pull-handle.json", encoding="utf-8"
            )
            handle.read()
            release.wait(3.0)
            handle.close()

        threading.Thread(target=hold, daemon=True).start()
        time.sleep(0.15)  # le lecteur a le temps d'ouvrir le fichier
        threading.Timer(0.3, release.set).start()
        return {"status": "success"}

    machine.start_pull("qwen2.5:7b", True, token="handle", pull_fn=pull)

    assert _wait_done("handle")["state"] == "done"


def test_a_lost_state_leaves_no_temporary_behind(tmp_path: Path, monkeypatch) -> None:
    """Un état perdu ne laisse pas de `.tmp` orphelin derrière lui."""
    monkeypatch.setenv("UHB_MODELS_STATUS_DIR", str(tmp_path))
    monkeypatch.setattr(machine, "measure_profile", lambda: profile(8.0, 46.0))
    monkeypatch.setattr(machine, "STATE_WRITE_BUDGET", 0.05, raising=False)
    real_replace = os.replace
    calls = {"n": 0}

    def refuse_later(src, dst):
        calls["n"] += 1
        if calls["n"] > 1:  # le premier remplacement (« starting ») passe
            raise PermissionError(13, "remplacement refusé")
        return real_replace(src, dst)

    monkeypatch.setattr(machine.os, "replace", refuse_later)

    def fake_pull(tag: str, progress: Any = None) -> dict[str, Any]:
        return {"status": "success"}

    machine.start_pull(
        "qwen2.5:7b", True, token="restes",
        pull_fn=fake_pull,
    )

    assert _wait_done("restes")["state"] == "state_lost"
    assert [path.name for path in tmp_path.glob("*.tmp")] == []


class _FrozenClock:
    """Une horloge figée pour `machine.time`, monotonic laissée réelle.

    Sans elle, deux POST dans la même seconde ne sont pas reproductibles : le test
    dépendrait de la chance de tomber sur le même tick.
    """

    def __init__(self, fixed: float) -> None:
        self._fixed = fixed

    def time(self) -> float:
        return self._fixed

    def time_ns(self) -> int:
        return int(self._fixed * 1_000_000_000)

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def strftime(self, *args, **kwargs) -> str:
        return time.strftime(*args, **kwargs)


def test_a_second_pull_of_the_same_entry_is_refused_with_the_running_id(
    server, monkeypatch,
) -> None:
    """Deux clics sur le même modèle : un seul téléchargement.

    Mesuré le 30/11 : deux `start_pull` de la même entrée dans la même seconde
    donnaient le même `run_id` et le même fichier d'état — le second écrasait le
    suivi du premier. Un refus 409 qui NOMME le run en cours vaut mieux qu'un
    second téléchargement silencieux.
    """
    release = threading.Event()

    def slow_pull(tag: str, progress=None) -> dict:
        release.wait(5.0)
        return {"status": "success"}

    monkeypatch.setattr(machine, "_ollama_pull", slow_pull)

    first_status, first = _call(
        server, "POST", "/models/pull", {"entry_id": "qwen2.5:7b", "accept": True}
    )
    second_status, second = _call(
        server, "POST", "/models/pull", {"entry_id": "qwen2.5:7b", "accept": True}
    )
    release.set()

    assert first_status == 202, first
    assert second_status == 409, (second_status, second)
    assert first["id"] in json.dumps(second, ensure_ascii=False), second


def test_two_simultaneous_posts_cannot_both_start_the_same_model(
    server, monkeypatch,
) -> None:
    """Deux POST au même instant : un seul démarre, l'autre reçoit 409.

    Le serveur est un `ThreadingHTTPServer` : sans verrou, `_active_pull` peut rendre
    None aux DEUX fils avant que le premier ait écrit « starting », et deux
    téléchargements partent pour la même entrée.

    Le sommeil est injecté dans cette fenêtre précise (entre la vérification et
    l'écriture de l'état) pour rendre la course reproductible : il ne change aucune
    décision, il élargit un intervalle qui existe déjà.
    """
    release = threading.Event()

    def slow_pull(tag: str, progress=None) -> dict:
        release.wait(5.0)
        return {"status": "success"}

    real_sanitise = machine._sanitise_run_id

    def slow_sanitise(raw: str) -> str:
        time.sleep(0.15)
        return real_sanitise(raw)

    monkeypatch.setattr(machine, "_ollama_pull", slow_pull)
    monkeypatch.setattr(machine, "_sanitise_run_id", slow_sanitise)

    results: list[tuple[int, dict]] = []
    barrier = threading.Barrier(2)

    def fire() -> None:
        barrier.wait()
        results.append(
            _call(server, "POST", "/models/pull", {"entry_id": "qwen2.5:7b", "accept": True})
        )

    threads = [threading.Thread(target=fire) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    release.set()

    codes = sorted(status for status, _ in results)
    assert codes == [202, 409], (codes, results)


def test_an_old_state_file_does_not_block_a_new_pull(server, tmp_path: Path, monkeypatch) -> None:
    """Un « downloading » d'hier n'est pas un pull en cours."""
    state = tmp_path / "state"
    state.mkdir()
    old = state / "pull-1795000000-qwen2.5-7b.json"
    old.write_text(
        '{"id": "1795000000-qwen2.5-7b", "entry_id": "qwen2.5:7b", "state": "downloading"}',
        encoding="utf-8",
    )
    stale = time.time() - 2 * 24 * 3600
    os.utime(old, (stale, stale))
    monkeypatch.setenv("UHB_MODELS_STATUS_DIR", str(state))
    monkeypatch.setattr(machine, "_ollama_pull", lambda tag, progress=None: {"status": "success"})

    status, data = _call(
        server, "POST", "/models/pull", {"entry_id": "qwen2.5:7b", "accept": True}
    )

    assert status == 202, (status, data)


def test_two_successive_pulls_of_the_same_entry_get_distinct_ids(server, monkeypatch) -> None:
    """Une horloge à la seconde ne suffit pas : deux pulls complets la même seconde."""
    monkeypatch.setattr(machine, "time", _FrozenClock(1796000000.0))
    monkeypatch.setattr(machine, "_ollama_pull", lambda tag, progress=None: {"status": "success"})

    first_status, first = _call(
        server, "POST", "/models/pull", {"entry_id": "qwen2.5:7b", "accept": True}
    )
    assert first_status == 202, first
    _wait_done(first["id"])

    second_status, second = _call(
        server, "POST", "/models/pull", {"entry_id": "qwen2.5:7b", "accept": True}
    )

    assert second_status == 202, second
    assert first["id"] != second["id"], "deux pulls ne peuvent pas partager un fichier d'état"


_SEEN: dict[str, str] = {}


class _FakeOllama(BaseHTTPRequestHandler):
    """Un Ollama qui envoie une ligne, se tait, puis termine."""

    silence = 2.0

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        _SEEN["path"] = self.path
        self.wfile.write(b'{"status":"pulling"}\n')
        self.wfile.flush()
        time.sleep(self.silence)
        self.wfile.write(b'{"status":"success"}\n')
        self.wfile.flush()

    def log_message(self, *args) -> None:
        pass


@contextlib.contextmanager
def fake_ollama(silence: float):
    handler = type("Handler", (_FakeOllama,), {"silence": silence})
    httpd = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_an_https_url_is_contacted_over_tls(monkeypatch) -> None:
    """`https://` ne doit pas être dégradé en clair.

    Mesuré le 30/11 : après le passage à `http.client`, une URL `https://127.0.0.1:…`
    envoyait une requête EN CLAIR — le faux serveur sans TLS a répondu 200. `urlopen`
    faisait du TLS ; `HTTPConnection` n'en fait pas.
    """
    used: dict = {}

    class Recorder:
        def __init__(self, host, port, timeout=None):
            used.update({"class": "https", "host": host, "port": port})

        def connect(self):
            raise OSError("arrêt du test avant toute requête")

        def close(self):
            pass

    monkeypatch.setattr(machine.http.client, "HTTPSConnection", Recorder)
    monkeypatch.setattr(machine, "OLLAMA_URL", "https://ollama.example:8443/v1")

    with pytest.raises(machine.MachineError):
        machine._ollama_pull("modele")

    assert used.get("class") == "https" and used.get("port") == 8443, used


def test_a_prefixed_url_keeps_its_path(monkeypatch) -> None:
    """`UHB_OLLAMA_URL` avec un préfixe : le chemin d'avant doit survivre."""
    with fake_ollama(silence=0.01) as url:
        monkeypatch.setattr(machine, "OLLAMA_URL", f"{url}/v1")
        machine._ollama_pull("modele")

    assert _SEEN.get("path") == "/v1/api/pull", _SEEN


def test_a_non_http_scheme_is_refused_by_name(monkeypatch) -> None:
    """Un schéma qui n'est pas http(s) est refusé, pas tenté."""
    monkeypatch.setattr(machine, "OLLAMA_URL", "ftp://127.0.0.1:2121")

    with pytest.raises(machine.MachineError) as caught:
        machine._ollama_pull("modele")

    assert caught.value.status == 503
    assert "http(s)" in str(caught.value)


def test_a_proxy_environment_is_refused_with_its_reason(monkeypatch) -> None:
    """`urlopen` lisait HTTP_PROXY ; `http.client` non. Le dire, pas l'ignorer."""
    monkeypatch.setattr(machine, "OLLAMA_URL", "http://ollama.example:11434")
    monkeypatch.setattr(
        machine.urllib.request, "getproxies", lambda: {"http": "http://proxy.local:3128"}
    )
    monkeypatch.setattr(machine.urllib.request, "proxy_bypass", lambda host: False)

    with pytest.raises(machine.MachineError) as caught:
        machine._ollama_pull("modele")

    assert caught.value.status == 503
    assert "proxy" in str(caught.value)


def test_a_host_exempted_from_the_proxy_is_still_pulled(monkeypatch) -> None:
    """NO_PROXY couvre l'hôte distant : le pull passe, sans tunnel."""
    monkeypatch.setattr(
        machine.urllib.request, "getproxies", lambda: {"http": "http://proxy.local:3128"}
    )
    monkeypatch.setattr(machine.urllib.request, "proxy_bypass", lambda host: True)
    with fake_ollama(silence=0.01) as url:
        monkeypatch.setattr(machine, "OLLAMA_URL", url.replace("127.0.0.1", "localhost"))
        last = machine._ollama_pull("modele")

    assert last["status"] == "success"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_a_loopback_host_never_goes_through_a_proxy(monkeypatch, host: str) -> None:
    """Un Ollama local derrière le proxy d'entreprise n'a aucun sens.

    Mesuré sur ce poste : `proxy_bypass("127.0.0.1")` rend False. Refuser le pull
    dans ce cas casserait le cas d'usage normal (Ollama sur la boucle locale) sur
    tout poste où `HTTP_PROXY` est défini.
    """
    monkeypatch.setattr(
        machine.urllib.request, "getproxies", lambda: {"http": "http://proxy.local:3128"}
    )
    monkeypatch.setattr(machine.urllib.request, "proxy_bypass", lambda name: False)
    with fake_ollama(silence=0.01) as url:
        port = url.rsplit(":", 1)[1]
        monkeypatch.setattr(machine, "OLLAMA_URL", f"http://{host}:{port}")
        last = machine._ollama_pull("modele")

    assert last["status"] == "success"


def test_an_ipv6_loopback_host_is_not_sent_through_a_proxy(monkeypatch) -> None:
    """`::1` est de la boucle locale : le proxy ne s'y applique pas non plus.

    Le serveur factice n'écoute qu'en IPv4, donc la connexion échoue — mais elle doit
    échouer en « injoignable » (502), jamais en « passerait par le proxy » (503).
    """
    monkeypatch.setattr(
        machine.urllib.request, "getproxies", lambda: {"http": "http://proxy.local:3128"}
    )
    monkeypatch.setattr(machine.urllib.request, "proxy_bypass", lambda name: False)
    monkeypatch.setattr(machine, "OLLAMA_URL", "http://[::1]:1")
    monkeypatch.setattr(machine, "PULL_CONNECT_TIMEOUT", 2.0, raising=False)

    with pytest.raises(machine.MachineError) as caught:
        machine._ollama_pull("modele")

    assert caught.value.status == 502, caught.value
    assert "proxy" not in str(caught.value)


def test_a_silent_stream_names_the_inactivity_not_an_unreachable_host(monkeypatch) -> None:
    """Un flux muet n'est pas un Ollama injoignable.

    Mesuré le 30/11 : `urlopen(timeout=60)` vaut ENTRE DEUX LIGNES. Avec une lecture
    ramenée à 1 s, un serveur qui se tait 2 s après la première ligne produit
    `MachineError 502 « Ollama injoignable … timed out »`, alors que la progression
    était déjà reçue et que le téléchargement continuait côté Ollama. Un 502 dit
    « relance le pull » ; ici il faut dire « le suivi est perdu ».
    """
    with fake_ollama(silence=2.0) as url:
        monkeypatch.setattr(machine, "OLLAMA_URL", url)
        monkeypatch.setattr(machine, "PULL_READ_TIMEOUT", 1.0, raising=False)
        monkeypatch.setattr(machine, "PULL_CONNECT_TIMEOUT", 5.0, raising=False)

        with pytest.raises(machine.MachineError) as caught:
            machine._ollama_pull("gros-modele")

    assert caught.value.status == 504, caught.value.status
    assert "n'a rien envoyé" in str(caught.value)
    assert "injoignable" not in str(caught.value)


def test_a_stream_that_resumes_inside_the_budget_completes(monkeypatch) -> None:
    """Le silence toléré ne doit pas casser un pull qui reprend à temps."""
    with fake_ollama(silence=0.3) as url:
        monkeypatch.setattr(machine, "OLLAMA_URL", url)
        monkeypatch.setattr(machine, "PULL_READ_TIMEOUT", 10.0, raising=False)
        monkeypatch.setattr(machine, "PULL_CONNECT_TIMEOUT", 5.0, raising=False)

        seen: list[dict] = []
        last = machine._ollama_pull("gros-modele", seen.append)

    assert last["status"] == "success"
    assert [item["status"] for item in seen] == ["pulling", "success"]


def test_an_unreachable_ollama_stays_a_502(monkeypatch) -> None:
    """Connexion refusée reste « injoignable » : c'est bien un 502."""
    monkeypatch.setattr(machine, "OLLAMA_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(machine, "PULL_CONNECT_TIMEOUT", 1.0, raising=False)

    with pytest.raises(machine.MachineError) as caught:
        machine._ollama_pull("gros-modele")

    assert caught.value.status == 502
    assert "injoignable" in str(caught.value)


@pytest.mark.parametrize(
    "run_id",
    [
        "a/../../secret",
        "..\\secret",
        "../secret",
        "x/y",
        "/etc/passwd",
        "C:/x",
        "",
        "..",
        "a/..",
        "%2e%2e/secret",
        "n" * 10_000,
    ],
)
def test_the_pull_route_refuses_a_run_id_that_is_a_path(
    server, tmp_path: Path, monkeypatch, run_id: str,
) -> None:
    """Le run_id vient de l'URL : il ne doit jamais devenir un chemin.

    Mesuré le 30/11 : `pull_status("a/../../secret")` rendait le contenu d'un
    `secret.json` situé dans le PARENT du dossier d'état, sans que le dossier
    `pull-a` existe — Windows normalise `..` lexicalement. `fail-closed` veut dire
    qu'un identifiant qui n'est pas un nom de fichier est refusé, pas interprété.
    """
    state = tmp_path / "state"
    state.mkdir()
    (state / "pull-reel.json").write_text('{"state": "done"}', encoding="utf-8")
    secret = tmp_path / "secret.json"  # parent du dossier d'état, hors périmètre
    secret.write_text('{"secret": "hors du dossier"}', encoding="utf-8")
    monkeypatch.setenv("UHB_MODELS_STATUS_DIR", str(state))

    status, data = _call(server, "GET", f"/models/pull/{run_id}")

    assert status == 404, (status, data)
    assert "hors du dossier" not in json.dumps(data, ensure_ascii=False), data


def test_a_legitimate_run_id_still_reads_its_state(server, tmp_path: Path, monkeypatch) -> None:
    """La validation ne doit pas casser l'identifiant que le produit fabrique."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "pull-1795989148-qwen2.5-7b.json").write_text(
        '{"state": "done", "id": "1795989148-qwen2.5-7b"}', encoding="utf-8"
    )
    monkeypatch.setenv("UHB_MODELS_STATUS_DIR", str(state))

    status, data = _call(server, "GET", "/models/pull/1795989148-qwen2.5-7b")

    assert status == 200, (status, data)
    assert data["state"] == "done"


def test_the_catalog_lives_inside_the_package_so_it_ships() -> None:
    """Une politique absente du wheel, c'est un produit qui démarre sans catalogue."""
    assert machine.CATALOG_PATH.is_file()
    assert machine.CATALOG_PATH.parent == Path(machine.__file__).parent


def _mini_book() -> dict:
    return {
        "version": "t",
        "entries": [
            {
                "id": "petit:1b",
                "engine": "ollama",
                "categories": ["chat"],
                "file_gb": 1.1,
                "needs": {"vram_gb": 2.1, "ram_gb": 0.0, "disk_gb": 1.1},
                "license": "Apache-2.0",
                "verified": True,
            },
            {
                "id": "moyen:7b",
                "engine": "ollama",
                "categories": ["chat"],
                "file_gb": 4.7,
                "needs": {"vram_gb": 5.7, "ram_gb": 0.0, "disk_gb": 4.7},
                "license": "Apache-2.0",
                "verified": True,
            },
            {
                "id": "geant:26b",
                "engine": "ollama",
                "categories": ["chat"],
                "moe": True,
                "offloadable": True,
                "file_gb": 18.0,
                "needs": {"vram_gb": 19.3, "ram_gb": 62.0, "disk_gb": 18.0},
                "license": "Apache-2.0",
                "verified": False,
            },
        ],
    }


def _profile_with(vram_free: float, vram_total: float) -> dict:
    return {
        "ram": {"free_gb": 27.5},
        "gpu": {"vendor": "nvidia", "vram_total_gb": vram_total, "vram_free_gb": vram_free},
        "engines": {"any": True, "running": [{"kind": "ollama", "url": "http://127.0.0.1:11434"}]},
        "unknown": [],
    }


def test_a_full_card_says_what_would_fit_once_it_is_freed() -> None:
    """Mesuré le 12/12 : 0,6 Go libres (Ollama garde son modèle) → « rien ne tient ».

    L'utilisateur doit lire ce qui tiendrait, pas seulement ce qui ne tient pas.
    """
    verdict = machine.recommend(_profile_with(0.6, 8.0), _mini_book())

    assert verdict["entry"] is None
    joined = " | ".join(verdict["reasons"])
    assert "carte libérée (8 Go)" in joined
    assert "moyen:7b" in joined, joined
    assert "petit:1b" not in joined.split("carte libérée")[1].split("|")[0]


def test_a_small_card_promises_nothing() -> None:
    """2 Go de carte : même vide, rien ne tient — donc aucune phrase ne l'affirme."""
    verdict = machine.recommend(_profile_with(0.2, 2.0), _mini_book())

    assert verdict["entry"] is None
    assert not any("carte libérée" in r for r in verdict["reasons"]), verdict["reasons"]


def test_an_offload_only_model_is_never_offered_as_fitting() -> None:
    """Le 26B MoE tient en RAM, pas en VRAM : il ne doit pas passer pour « tiendrait »."""
    verdict = machine.recommend(_profile_with(0.6, 32.0), _mini_book())

    joined = " | ".join(verdict["reasons"])
    assert "geant:26b" not in joined.split("carte libérée")[1].split("—")[0]
    assert any(a["id"] == "geant:26b" for a in verdict["alternatives"])


def test_an_unmeasured_card_says_nothing_about_freeing_it() -> None:
    profile = _profile_with(0.6, 8.0)
    profile["gpu"]["vram_total_gb"] = None

    verdict = machine.recommend(profile, _mini_book())

    assert not any("carte libérée" in r for r in verdict["reasons"])

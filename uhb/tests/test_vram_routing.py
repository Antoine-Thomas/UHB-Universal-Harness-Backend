"""Routage conscient de la VRAM : la sonde, l'enveloppe, et le déclassement.

Ancrages mesurés le 2026-12-13 sur une RTX 3070 Ti 8 Go :

* ``qwen3:8b`` : 10,32 Go de fichiers, 5,89 Go réservés en VRAM à 32 768 tokens,
  ``tg = 2.34 t/s`` dans ``server.log`` d'Ollama (débordement sur la RAM) ;
* ``qwen2.5:7b`` : chargement 3,99 s, 13 tokens en 0,231 s = **56,3 tok/s**.

Aucun test ici n'appelle de GPU : la sonde est mockée ou son absence est simulée,
pour que la CI Linux/macOS/Windows donne le même résultat.
"""

from __future__ import annotations

import subprocess

import pytest

from uhb.core import machine
from uhb.core import memory_envelope as env

FREE_8GB = 6_960  # Mo libres sur une carte de 8 Go, marge comprise


def test_the_envelope_adds_the_context_cache_to_the_weights() -> None:
    at_24k = env.estimate_required_vram_mb(4_700, 24_000)
    at_8k = env.estimate_required_vram_mb(4_700, 8_000)

    assert at_24k > at_8k
    assert at_24k == 4_700 + 1_500 + 819, at_24k


def test_an_absent_nvidia_smi_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(env.shutil, "which", lambda name: None)

    assert env.detect_free_vram_mb() is None


def test_a_failing_probe_is_not_an_error_either(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(env.shutil, "which", lambda name: "/usr/bin/nvidia-smi")

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="nvidia-smi", timeout=1.5)

    monkeypatch.setattr(env.subprocess, "run", boom)

    assert env.detect_free_vram_mb() is None


def test_the_probe_never_uses_a_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    class Done:
        returncode = 0
        stdout = "6971\n"

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return Done()

    monkeypatch.setattr(env.shutil, "which", lambda name: "/usr/bin/nvidia-smi")
    monkeypatch.setattr(env.subprocess, "run", fake_run)

    assert env.detect_free_vram_mb() == 6971
    assert seen["argv"][0] == "/usr/bin/nvidia-smi"
    assert seen["kwargs"]["timeout"] <= 1.5
    assert not seen["kwargs"].get("shell", False)


def test_qwen3_eight_b_is_declassed_on_an_eight_gigabyte_card() -> None:
    """Le 8B mesuré à 2,34 tok/s ne doit pas être recommandé sur 6,96 Go libres."""
    answer = env.audit({"file_gb": 9.6}, FREE_8GB / 1024, 8.0)

    assert answer["state"] == "offload"
    assert env.offload_annotation(answer) == {
        "vram_status": "offload_risk",
        "estimated_tps": 2.34,
    }


def test_the_seven_b_wins_the_same_card() -> None:
    answer = env.audit({"file_gb": 4.7}, FREE_8GB / 1024, 8.0)

    assert answer["state"] == "gpu"
    assert env.offload_annotation(answer)["estimated_tps"] == pytest.approx(56.3)


def test_a_forced_model_carries_the_warning_before_execution() -> None:
    entry = {
        "id": "qwen3:8b",
        "engine": "ollama",
        "license": "Apache-2.0",
        "file_gb": 9.6,
        "needs": {"vram_gb": 6.7, "ram_gb": 0.0, "disk_gb": 9.6},
        "verified": True,
    }
    published = machine._public(
        entry, "offload", "forcé", vram_free_gb=6.8, vram_total_gb=8.0
    )

    assert published["vram_status"] == "offload_risk"
    assert published["estimated_tps"] <= 5.0


def test_the_routing_still_recommends_something_when_the_probe_is_silent() -> None:
    entry = {
        "id": "qwen2.5:0.5b",
        "engine": "ollama",
        "license": "Apache-2.0",
        "file_gb": 0.4,
        "needs": {"vram_gb": 1.4, "ram_gb": 0.0, "disk_gb": 0.4},
        "verified": True,
    }
    published = machine._public(entry, "cpu", None, vram_free_gb=None)

    assert published["vram_status"] == "unknown"
    assert published["estimated_tps"] is None


def test_the_same_model_changes_verdict_with_the_context() -> None:
    """Le chiffre transmis change la réponse : 7B à 8 000 tient, à 24 000 déborde.

    Mesuré le 13/12 : `qwen2.5:7b` fait 56,3 tok/s sur cette carte. Annoncer
    « débordement » sans savoir la fenêtre du tour serait donc un mensonge — et
    c'est exactement ce que UH corrige en transmettant `context_tokens`.
    """
    entry = {"file_gb": 4.7}

    assert env.audit(entry, 6.5, 8.0, 8_000)["state"] == "gpu"
    assert env.audit(entry, 6.5, 8.0, 24_000)["state"] == "offload"


def test_the_scan_carries_the_session_window_into_the_envelope() -> None:
    profile = {"gpu": {"vram_total_gb": 8.0, "vram_free_gb": 6.5}, "ram": {"free_gb": 40.0}}

    answer = machine.scan(profile=profile, catalog=machine.load_catalog(), context_tokens=24_000)

    assert answer["entry"]["memory"]["envelope"]["context_tokens"] == 24_000


def test_without_a_window_the_estimate_falls_back_on_its_default() -> None:
    profile = {"gpu": {"vram_total_gb": 8.0, "vram_free_gb": 6.5}, "ram": {"free_gb": 40.0}}

    answer = machine.scan(profile=profile, catalog=machine.load_catalog())

    assert answer["entry"]["memory"]["envelope"]["context_tokens"] == env.DEFAULT_CONTEXT_TOKENS

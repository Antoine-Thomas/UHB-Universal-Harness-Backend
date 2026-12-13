"""L'enveloppe mémoire décide ce qu'on annonce avant le clic.

Ancrages mesurés le 13/12 sur la machine de l'opérateur (RTX 3070 Ti, 8 Go) :

* ``qwen2.5:7b`` : 4,7 Go de poids, chargement 3,99 s, **56,3 tok/s** ;
* ``qwen3:8b`` : fichier de 10,32 Go, 5,89 Go réservés en VRAM à 32 768 tokens,
  ``tg = 2.34 t/s`` dans ``server.log`` d'Ollama — il déborde sur la RAM.

Le catalogue disait « file_gb + KV + tampons » sans jamais dire pour quel contexte :
c'est cette omission qui a laissé passer un 8B sur une carte de 8 Go.
"""

from __future__ import annotations

import json
from pathlib import Path

from uhb.core import machine
from uhb.core import memory_envelope as env


def test_the_kv_cache_grows_with_the_context() -> None:
    assert env.kv_gb(4.7, 8_000) < env.kv_gb(4.7, 32_000)
    assert env.kv_gb(4.7, 24_000) == 1.34
    assert env.kv_gb(4.7, 32_768) == 1.82


def test_a_small_model_costs_more_weights_than_context() -> None:
    small = env.envelope({"file_gb": 0.4}, 24_000)
    large = env.envelope({"file_gb": 20.0}, 24_000)

    assert small["kv_gb"] < large["kv_gb"], "un gros modèle paie un plus gros cache"
    assert small["total_gb"] == round(
        small["weights_gb"] + small["kv_gb"] + env.MARGIN_GB, 2
    )


def test_the_measured_winner_fits_a_small_card() -> None:
    answer = env.audit({"file_gb": 4.7}, 6.8, 8.0)

    assert answer["state"] == "gpu"
    assert answer["expected_tok_s"] == env.MEASURED_GPU_TOK_S


def test_an_eight_b_at_full_context_overflows_on_eight_gigabytes() -> None:
    answer = env.audit({"file_gb": 9.6}, 6.8, 8.0)

    assert answer["state"] == "offload"
    assert answer["expected_tok_s"] == env.MEASURED_OFFLOAD_TOK_S
    assert "débordement" in answer["sentence"]


def test_no_measurement_means_no_prediction() -> None:
    assert env.audit({"file_gb": 4.7}, None)["state"] == "unknown"


def test_the_public_entry_carries_its_envelope() -> None:
    entry = {
        "id": "x",
        "engine": "ollama",
        "license": "MIT",
        "file_gb": 4.7,
        "needs": {"vram_gb": 5.7, "ram_gb": 0.0, "disk_gb": 4.7},
        "verified": True,
    }

    published = machine._public(
        entry, "vram", None, vram_free_gb=6.8, vram_total_gb=8.0
    )

    assert (
        published["memory"]["envelope"]["context_tokens"] == env.DEFAULT_CONTEXT_TOKENS
    )
    assert published["memory"]["state"] == "gpu"


def test_qwen3_eight_b_is_now_in_the_catalogue_and_does_not_fit_eight_gb() -> None:
    catalog = json.loads(
        (Path(machine.__file__).parent / "model_catalog.json").read_text(
            encoding="utf-8"
        )
    )
    entry = next(e for e in catalog["entries"] if e["id"] == "qwen3:8b")

    assert entry["needs"]["vram_gb"] + machine.MARGIN_GB > 6.8, (
        "un 8B mesuré à 5,89 Go de VRAM ne doit pas être recommandé sur 6,8 Go libres"
    )


def test_an_overflowing_alternative_quotes_a_measured_rate() -> None:
    profile = {
        "gpu": {"vram_total_gb": 8.0, "vram_free_gb": 6.8},
        "ram": {"free_gb": 40.0},
    }
    catalog = json.loads(
        (Path(machine.__file__).parent / "model_catalog.json").read_text(
            encoding="utf-8"
        )
    )

    answer = machine.recommend(profile, catalog, "chat")
    warnings = [a.get("warning") or "" for a in answer["alternatives"]]

    assert answer["entry"] is not None
    assert any("tok/s" in text for text in warnings), warnings

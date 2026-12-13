"""Enveloppe mémoire d'un modèle : poids + cache de contexte, et le verdict qui suit.

Le catalogue d'UHB portait déjà « file_gb + KV + tampons » dans `needs.vram_gb`,
mais pour **une** longueur de contexte implicite. Mesuré le 13/12 sur la machine de
l'opérateur (RTX 3070 Ti, 8 Go) :

* ``qwen2.5:7b`` (4,7 Go de poids) : chargement 3,99 s, puis **56,3 tok/s** — il tient ;
* ``qwen3:8b`` chargé par Ollama à 5,89 Go de VRAM pour un fichier de 10,3 Go :
  ``server.log`` donnait ``tg = 2.34 t/s`` — il déborde et travaille en RAM.

Ce que le catalogue ne savait pas dire, c'est que le cache de contexte n'est pas
gratuit : à 32 000 tokens, un 8B ajoute ~2 Go qui n'existent pas sur une carte de
8 Go. Ce module rend l'addition visible *avant* le clic.

Les coefficients sont des estimations, pas des mesures par modèle : ils sont
volontairement prudents et l'appelant doit les présenter comme une estimation.
"""

from __future__ import annotations

import shutil
import subprocess
from typing import Any

#: Longueur de contexte retenue quand l'appelant n'en donne pas : 8 000, le défaut
#: de conversation. Ce n'est pas un choix esthétique — mesuré le 13/12, les 56,3 tok/s
#: de `qwen2.5:7b` ont été obtenus à ce contexte ; à 24 000 tokens la même carte
#: demande 6,84 Go pour 6,8 Go libres, et l'estimation bascule en débordement. Un
#: appelant qui connaît la vraie fenêtre du tour doit la passer.
DEFAULT_CONTEXT_TOKENS = 8_000

#: Méga-octets de cache KV par token, par classe de modèle. Un cache KV grossit avec
#: le nombre de couches et de têtes KV, presque indépendamment des poids : un 7-8B
#: tourne autour de 0,057 Mo/token (28 couches, 4 têtes KV, 128 de dimension, fp16 →
#: 57 Ko), un 13-14B autour de 0,090 Mo, un 30B+ autour de 0,140 Mo.
KV_MB_PER_TOKEN = (
    (10.0, 0.057),  # jusqu'à ~10 Go de poids
    (20.0, 0.090),
    (float("inf"), 0.140),
)

#: Marge gardée pour le bureau, le pilote et les tampons (même valeur que le
#: catalogue : `policy.margin_gb`).
MARGIN_GB = 0.8

#: Débits mesurés sur une 8 Go, qui servent de bornes honnêtes plutôt que d'un
#: « rapide / lent » sans chiffre.
MEASURED_GPU_TOK_S = 56.3  # qwen2.5:7b, 13 tokens en 0,231 s
MEASURED_OFFLOAD_TOK_S = 2.34  # qwen3:8b débordant, server.log d'Ollama


def kv_mb_per_token(weights_gb: float) -> float:
    """Méga-octets de cache KV par token pour un modèle de cette taille."""
    for ceiling, rate in KV_MB_PER_TOKEN:
        if weights_gb <= ceiling:
            return rate
    return KV_MB_PER_TOKEN[-1][1]


def kv_gb(weights_gb: float, context_tokens: int = DEFAULT_CONTEXT_TOKENS) -> float:
    """Cache de contexte estimé, en Go, pour cette longueur de contexte."""
    if context_tokens <= 0:
        return 0.0
    return round(context_tokens * kv_mb_per_token(weights_gb) / 1024, 2)


def envelope(
    entry: dict[str, Any], context_tokens: int = DEFAULT_CONTEXT_TOKENS
) -> dict:
    """Poids + cache estimé + marge : ce que le modèle demande vraiment."""
    weights = float(entry.get("file_gb") or 0.0)
    cache = kv_gb(weights, context_tokens)
    total = round(weights + cache + MARGIN_GB, 2)
    return {
        "weights_gb": round(weights, 2),
        "kv_gb": cache,
        "margin_gb": MARGIN_GB,
        "total_gb": total,
        "context_tokens": int(context_tokens),
        "estimated": True,
    }


def verdict(
    env: dict, vram_free_gb: float | None, vram_total_gb: float | None = None
) -> dict:
    """Le modèle tient-il ? Et à quel débit peut-on s'attendre ?

    Trois issues, nommées :

    * ``gpu`` — l'enveloppe tient dans la VRAM libre ; on cite le débit mesuré ;
    * ``offload`` — elle tient seulement en débordant sur la RAM ; on cite l'autre
      débit mesuré, et la phrase dit que c'est un débordement, pas une panne ;
    * ``unknown`` — pas de mesure de VRAM : on ne prédit rien.
    """
    if vram_free_gb is None:
        return {"state": "unknown", "expected_tok_s": None, "sentence": ""}
    total = float(env.get("total_gb") or 0.0)
    if total <= vram_free_gb:
        return {
            "state": "gpu",
            "expected_tok_s": MEASURED_GPU_TOK_S,
            "sentence": (
                f"{total:g} Go estimés pour {vram_free_gb:g} Go libres : "
                f"tient en VRAM (~{MEASURED_GPU_TOK_S:g} tok/s mesurés sur une 8 Go)"
            ),
        }
    if vram_total_gb is not None and total <= vram_total_gb + 8.0:
        return {
            "state": "offload",
            "expected_tok_s": MEASURED_OFFLOAD_TOK_S,
            "sentence": (
                f"{total:g} Go estimés pour {vram_free_gb:g} Go libres : "
                f"débordement sur la RAM, ~{MEASURED_OFFLOAD_TOK_S:g} tok/s mesurés — "
                "ce n'est pas une panne, c'est le modèle qui ne tient pas"
            ),
        }
    return {
        "state": "offload",
        "expected_tok_s": MEASURED_OFFLOAD_TOK_S,
        "sentence": (
            f"{total:g} Go estimés pour {vram_free_gb:g} Go libres : "
            "le modèle ne tiendra pas sur cette carte"
        ),
    }


def audit(
    entry: dict[str, Any],
    vram_free_gb: float | None,
    vram_total_gb: float | None = None,
    context_tokens: int = DEFAULT_CONTEXT_TOKENS,
) -> dict:
    """L'enveloppe et le verdict d'une entrée, tels qu'un panneau peut les afficher."""
    env = envelope(entry, context_tokens)
    return {"envelope": env, **verdict(env, vram_free_gb, vram_total_gb)}


# --------------------------------------------------------------------------- #
# la sonde, et l'API demandée par la matrice de validation
# --------------------------------------------------------------------------- #
#: Budget de contexte par défaut pour `estimate_required_vram_mb` : 24 000 tokens,
#: la valeur de la spécification de validation (`docs/VALIDATION_MATRIX.md`).
ESTIMATE_CONTEXT_TOKENS = 24_000

#: Octets de cache KV par token, taux plat et prudent (64 Kio), quand l'appelant ne
#: connaît pas l'architecture du modèle.
KV_BYTES_PER_TOKEN = 65_536

#: Une sonde de pilote qui traîne ne doit pas retarder une décision de routage.
PROBE_TIMEOUT_S = 1.5


def detect_free_vram_mb(timeout: float = PROBE_TIMEOUT_S) -> int | None:
    """VRAM libre en Mo, ou ``None`` si aucun `nvidia-smi` ne répond.

    `shutil.which` d'abord (pas de `shell=True`, donc pas d'interprétation), puis une
    commande bornée à 1,5 s. Un poste sans NVIDIA, macOS ou une CI renvoie ``None`` :
    le routeur garde alors son comportement nominal, il ne lève rien.
    """
    binary = shutil.which("nvidia-smi")
    if not binary:
        return None
    try:
        done = subprocess.run(
            [binary, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    first = (done.stdout or "").strip().splitlines()
    if not first:
        return None
    try:
        return int(float(first[0].strip()))
    except ValueError:
        return None


def estimate_required_vram_mb(
    weights_mb: int,
    context_tokens: int = ESTIMATE_CONTEXT_TOKENS,
    kv_bytes_per_token: int = KV_BYTES_PER_TOKEN,
) -> int:
    """Poids + cache de contexte, en Mo : l'enveloppe d'une décision de routage."""
    cache_mb = int(context_tokens * max(0, kv_bytes_per_token) / (1024 * 1024))
    return int(weights_mb) + cache_mb + int(MARGIN_GB * 1024)


def offload_annotation(answer: dict) -> dict:
    """Les deux champs que la matrice de validation attend, dérivés du verdict."""
    state = answer.get("state")
    return {
        "vram_status": "offload_risk" if state == "offload" else (state or "unknown"),
        "estimated_tps": answer.get("expected_tok_s"),
    }

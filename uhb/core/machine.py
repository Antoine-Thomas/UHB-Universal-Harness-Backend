"""Machine profile, model catalogue and recommendation.

Three questions, three answers, and none of them is guessed:

* **What is this machine?** :func:`measure_profile` asks the operating system and
  the GPU driver. Anything it cannot measure is ``null`` and named in ``unknown``
  — a machine whose VRAM is unknown is not a machine with 24 GB of VRAM.
* **What could run here?** :func:`recommend` is a pure function over the profile
  and the catalogue: same inputs, same answer, no subprocess, no network.
* **Does anything leave without a click?** :func:`authorise_pull` is the only
  gate, and it refuses without an explicit ``accept``.

The catalogue lives here (policy), the interface reads it through the API. The
values in ``uhb/data/model_catalog.json`` carry ``verified``: an entry that no
local measurement or published digest backs stays ``false`` and is shown with its
warning instead of being presented as safe.
"""

from __future__ import annotations

import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .memory_envelope import (
    DEFAULT_CONTEXT_TOKENS,
    MEASURED_OFFLOAD_TOK_S,
    audit,
    offload_annotation,
)

#: Free VRAM kept aside for the desktop, the KV cache and the driver.
MARGIN_GB = 0.8

#: A machine without a measurable GPU gets the smallest entries only.
CPU_ONLY_MAX_GB = 4.0

#: Every probe is bounded: a driver that hangs must not hang the harness.
PROBE_TIMEOUT = 10.0

#: Les moteurs locaux qu'un utilisateur laisse tourner sans le savoir. Deux ports
#: connus, une sonde courte : la mesure ne doit jamais ralentir un scan, et un
#: service qui met plus d'une seconde à répondre ne répond pas.
ENGINE_PROBES = (
    ("llama.cpp", "http://127.0.0.1:8000", ("/health", "/v1/models")),
    ("ollama", "http://127.0.0.1:11434", ("/api/tags",)),
)
ENGINE_TIMEOUT = 0.8

CATALOG_PATH = Path(__file__).with_name("model_catalog.json")

GIB = 1024**3


class MachineError(RuntimeError):
    """Refusal carrying the HTTP status the caller should use."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# --- measurement ----------------------------------------------------------- #


def _run(command: list[str]) -> str | None:
    """Run a probe command, or return ``None``. Never raises, never hangs."""
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _gpu_from_nvidia() -> dict[str, Any] | None:
    out = _run(
        [
            "nvidia-smi",
            "--query-gpu=name,memory.total,memory.free",
            "--format=csv,noheader,nounits",
        ]
    )
    if not out:
        return None
    line = out.strip().splitlines()[0]
    parts = [part.strip() for part in line.split(",")]
    if len(parts) < 3:
        return None
    try:
        total = round(int(float(parts[1])) / 1024, 1)
        free = round(int(float(parts[2])) / 1024, 1)
    except ValueError:
        return None
    return {
        "vendor": "nvidia",
        "name": parts[0],
        "vram_total_gb": total,
        "vram_free_gb": free,
        "source": "nvidia-smi",
    }


def _gpu_from_rocm() -> dict[str, Any] | None:
    """AMD, best effort.

    ``rocm-smi --showmeminfo vram`` prints one block per card with ``Total Used``
    lines; the shape differs between ROCm releases, so anything unexpected
    becomes ``None`` rather than a made-up number. This path is **not exercised
    on this workstation** (no AMD card) — it is written from the documented
    output and tested only through its fallback.
    """
    out = _run(["rocm-smi", "--showmeminfo", "vram"])
    if not out:
        return None
    numbers = [int(value) for value in re.findall(r"(\d{6,})", out)]
    if len(numbers) < 2:
        return None
    total = round(numbers[0] / GIB, 1)
    free = round((numbers[0] - numbers[1]) / GIB, 1)
    if total <= 0:
        return None
    return {
        "vendor": "amd",
        "name": "AMD GPU",
        "vram_total_gb": total,
        "vram_free_gb": free,
        "source": "rocm-smi (non vérifié sur ce poste)",
    }


def _gpu_from_system_profiler() -> dict[str, Any] | None:
    """Apple Silicon, best effort, same rule: parse or admit nothing."""
    out = _run(["system_profiler", "SPDisplaysDataType"])
    if not out:
        return None
    name = re.search(r"Chipset Model:\s*(.+)", out)
    vram = re.search(r"VRAM \(Total\):\s*(\d+)\s*MB", out)
    if not name:
        return None
    total = round(int(vram.group(1)) / 1024, 1) if vram else None
    return {
        "vendor": "apple",
        "name": name.group(1).strip(),
        "vram_total_gb": total,
        "vram_free_gb": None,
        "source": "system_profiler",
    }


def measure_gpu() -> dict[str, Any] | None:
    for probe in (_gpu_from_nvidia, _gpu_from_rocm, _gpu_from_system_profiler):
        found = probe()
        if found:
            return found
    return None


def _windows_memory() -> tuple[float | None, float | None]:
    import ctypes

    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = MemoryStatusEx()
    status.dwLength = ctypes.sizeof(MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None, None
    return round(status.ullTotalPhys / GIB, 1), round(status.ullAvailPhys / GIB, 1)


def _ram() -> dict[str, Any]:
    try:
        if sys.platform.startswith("win"):
            total, free = _windows_memory()
        elif sys.platform == "darwin":
            out = _run(["sysctl", "-n", "hw.memsize"])
            total = (
                round(int(out.strip()) / GIB, 1)
                if out and out.strip().isdigit()
                else None
            )
            free = None  # macOS exposes no simple free figure without vm_stat maths
        else:
            total = free = None
            with open("/proc/meminfo", encoding="ascii") as handle:
                for line in handle:
                    if line.startswith("MemTotal:"):
                        total = round(int(line.split()[1]) * 1024 / GIB, 1)
                    elif line.startswith("MemAvailable:"):
                        free = round(int(line.split()[1]) * 1024 / GIB, 1)
    except Exception:  # noqa: BLE001 - a probe must never break the scan
        return {"total_gb": None, "free_gb": None, "source": None}
    return {
        "total_gb": total,
        "free_gb": free,
        "source": {
            "win32": "GlobalMemoryStatusEx",
            "darwin": "sysctl",
            "linux": "/proc/meminfo",
        }.get(sys.platform, "inconnu"),
    }


def _engine_answers(url: str, path: str) -> bool:
    """Un port local répond-il sur ce chemin ? Une connexion refusée est un « non »."""
    try:
        with urllib.request.urlopen(f"{url}{path}", timeout=ENGINE_TIMEOUT) as response:
            return int(getattr(response, "status", 0) or 0) == 200
    except Exception:  # noqa: BLE001 - une sonde ne casse jamais le scan
        return False


def measure_engines() -> dict[str, Any]:
    """Quel moteur local tourne déjà, et sur quel port.

    Mesuré le 12/12 : la carte affichait 0,4 Go libres sur 8, ``nvidia-smi``
    disait vrai, et le scan concluait « aucun modèle ne tient » alors que la
    mémoire était tenue par le modèle de l'utilisateur. Un moteur qui répond
    explique la pénurie ; il ne la crée pas.
    """
    running = [
        {"kind": kind, "url": url}
        for kind, url, paths in ENGINE_PROBES
        if any(_engine_answers(url, path) for path in paths)
    ]
    return {"any": bool(running), "running": running}


def measure_profile() -> dict[str, Any]:
    """Describe this machine. ``unknown`` names everything that could not be read."""
    gpu = measure_gpu()
    ram = _ram()
    engines = measure_engines()
    try:
        disk = round(shutil.disk_usage(Path.home()).free / GIB, 1)
    except OSError:
        disk = None
    cpu_name = platform.processor() or platform.machine() or None
    profile: dict[str, Any] = {
        "os": platform.system(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "cpu": {"model": cpu_name, "cores": os.cpu_count()},
        "ram": ram,
        "disk": {"home_free_gb": disk},
        "gpu": gpu,
        # Un moteur qui tourne explique une VRAM libre minuscule : sans ce bloc,
        # le scan conclut « aucun modèle ne tient » alors que la mémoire est
        # simplement occupée par le modèle de l'utilisateur (mesuré le 12/12).
        "engines": engines,
    }
    unknown = []
    if not gpu:
        unknown.append("gpu")
    elif gpu.get("vram_free_gb") is None:
        unknown.append("vram_free_gb")
    if ram.get("free_gb") is None:
        unknown.append("ram_free_gb")
    if disk is None:
        unknown.append("disk_home_free_gb")
    profile["unknown"] = unknown
    return profile


# --- catalogue ------------------------------------------------------------- #


def load_catalog(path: Path | None = None) -> dict[str, Any]:
    """Read and validate the catalogue. A malformed entry is an error, not a skip."""
    target = Path(path) if path else CATALOG_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        raise MachineError(f"catalogue vide ou mal formé : {target}", status=500)
    for entry in entries:
        for key in ("id", "engine", "file_gb", "needs", "license", "verified"):
            if key not in entry:
                raise MachineError(
                    f"entrée incomplète ({key}) : {entry.get('id')!r}", status=500
                )
        for key in ("vram_gb", "ram_gb", "disk_gb"):
            if key not in entry["needs"]:
                raise MachineError(
                    f"besoins incomplets ({key}) : {entry['id']!r}", status=500
                )
    return data


def _entry_by_id(catalog: dict[str, Any], entry_id: str) -> dict[str, Any]:
    for entry in catalog["entries"]:
        if entry["id"] == entry_id:
            return entry
    raise MachineError(f"modèle inconnu du catalogue : {entry_id}", status=404)


def _fits_vram(entry: dict[str, Any], vram_free: float | None) -> bool:
    return vram_free is not None and vram_free >= entry["needs"]["vram_gb"] + MARGIN_GB


def _on_an_empty_card(
    entries: list[dict[str, Any]], vram_total: float | None
) -> dict[str, Any] | None:
    """Le plus gros modèle qui tiendrait si la carte était vide.

    Mesuré le 12/12 : la carte affichait 0,6 Go libres parce qu'Ollama gardait son
    modèle chargé ; le catalogue répondait « aucun modèle ne tient » sans jamais
    dire qu'un 7B tiendrait une fois la VRAM libérée. On ne promet rien : on lit
    la VRAM **totale** du pilote, et seulement si elle est mesurée.
    """
    if vram_total is None:
        return None
    fits = [
        e
        for e in entries
        if e["needs"]["vram_gb"] + MARGIN_GB <= vram_total and not e.get("offloadable")
    ]
    return max(fits, key=lambda e: e["file_gb"]) if fits else None


def _fits_offload(
    entry: dict[str, Any], vram_free: float | None, ram_free: float | None
) -> bool:
    """A mixture-of-experts entry may exceed VRAM if the experts can sit in RAM."""
    if not entry.get("moe") or not entry.get("offloadable"):
        return False
    if vram_free is None or ram_free is None:
        return False
    return vram_free + ram_free >= entry["needs"]["vram_gb"] + MARGIN_GB


def _public(
    entry: dict[str, Any],
    mode: str,
    warning: str | None,
    *,
    vram_free_gb: float | None = None,
    vram_total_gb: float | None = None,
    context_tokens: int | None = None,
) -> dict[str, Any]:
    """Une entrée rendue publique, avec son enveloppe mémoire et son verdict.

    `needs.vram_gb` du catalogue suppose une longueur de contexte implicite ; le
    13/12, `qwen3:8b` tenait « presque » et générait à 2,34 tok/s parce que le cache
    de 32 k ne rentrait pas. L'enveloppe le dit avant le clic, et le verdict cite un
    débit mesuré au lieu d'un adjectif.
    """
    memory = audit(entry, vram_free_gb, vram_total_gb, context_tokens or DEFAULT_CONTEXT_TOKENS)
    return {
        "id": entry["id"],
        "engine": entry["engine"],
        "license": entry["license"],
        "file_gb": entry["file_gb"],
        "needs": dict(entry["needs"]),
        "params_total_b": entry.get("params_total_b"),
        "params_active_b": entry.get("params_active_b"),
        "verified": bool(entry["verified"]),
        "source_url": entry.get("source_url"),
        "notes": entry.get("notes"),
        "mode": mode,
        "warning": warning,
        "memory": memory,
        # Les deux champs que la matrice de validation nomme : `vram_status` dit le
        # risque, `estimated_tps` cite un débit mesuré, jamais un adjectif.
        **offload_annotation(memory),
        # A warning means a human decided, not a default: never pre-ticked.
        "default_checked": warning is None,
    }


def _engine_reason(profile: dict[str, Any], vram_free: float | None) -> str:
    """La phrase qui explique une VRAM libre minuscule, quand un moteur la tient.

    Rien quand aucun moteur ne répond : une phrase qui parle d'un moteur absent
    serait inventée, et c'est exactement ce que ce module s'interdit.
    """
    running = ((profile.get("engines") or {}).get("running")) or []
    if not running:
        return ""
    where = ", ".join(f"{item.get('kind')} sur {item.get('url')}" for item in running)
    if vram_free is None:
        return f"un moteur local tourne déjà ({where}) : la VRAM n'est pas mesurée"
    return (
        f"un moteur local tourne déjà ({where}) et occupe la carte : "
        f"{vram_free:g} Go libres seulement — l'arrêter libère sa VRAM, "
        "sans changer de modèle"
    )


def recommend(
    profile: dict[str, Any],
    catalog: dict[str, Any],
    category: str = "chat",
    context_tokens: int | None = None,
) -> dict[str, Any]:
    """Pick what this machine can run, best first. Pure function."""
    gpu = profile.get("gpu") or {}
    vram = gpu.get("vram_free_gb")
    ram = (profile.get("ram") or {}).get("free_gb")
    entries = [
        e for e in catalog["entries"] if category in e.get("categories", ["chat"])
    ]
    if not entries:
        raise MachineError(f"aucun modèle pour la catégorie {category}", status=404)

    reasons: list[str] = []
    if vram is None:
        reasons.append("VRAM non mesurée : seuls les petits modèles sont proposés")
        small = sorted(
            (e for e in entries if e["needs"]["vram_gb"] <= CPU_ONLY_MAX_GB),
            key=lambda e: -e["file_gb"],
        )
        if not small:
            engine = _engine_reason(profile, vram)
            if engine:
                reasons.append(engine)
            return {"entry": None, "alternatives": [], "reasons": reasons}
        chosen = small[0]
        alternatives = [
            {
                **_public(
                    e,
                    "offload",
                    "lenteur non mesurée : experts en RAM",
                    vram_free_gb=vram,
                ),
                "default_checked": False,
            }
            for e in sorted(entries, key=lambda e: -e["file_gb"])
            if e is not chosen and _fits_offload(e, vram, ram)
        ]
        return {
            "entry": _public(chosen, "cpu", None, vram_free_gb=vram, context_tokens=context_tokens),
            "alternatives": alternatives,
            "reasons": reasons,
        }

    fits = sorted(
        (e for e in entries if _fits_vram(e, vram)),
        key=lambda e: -e["file_gb"],
    )
    offload = sorted(
        (e for e in entries if not _fits_vram(e, vram) and _fits_offload(e, vram, ram)),
        key=lambda e: -e["file_gb"],
    )
    alternatives = [
        {
            **_public(
                e,
                "offload",
                # Le débit n'est plus « non mesuré » : le 13/12, un 8B débordant a
                # donné 2,34 tok/s dans `server.log` d'Ollama, sur cette carte.
                f"ne tient pas en {vram:g} Go de VRAM : débordement RAM, "
                f"~{MEASURED_OFFLOAD_TOK_S:g} tok/s mesurés",
                vram_free_gb=vram,
                vram_total_gb=gpu.get("vram_total_gb"),
                context_tokens=context_tokens,
            ),
            "default_checked": False,
        }
        for e in offload
    ]
    if fits:
        reasons.append(
            f"{vram:g} Go de VRAM libres : {fits[0]['id']} tient avec la marge de "
            f"{MARGIN_GB:g} Go"
        )
        return {
            "entry": _public(
                fits[0],
                "vram",
                None,
                vram_free_gb=vram,
                vram_total_gb=gpu.get("vram_total_gb"),
                context_tokens=context_tokens,
            ),
            "alternatives": alternatives,
            "reasons": reasons,
        }
    reasons.append(f"aucun modèle du catalogue ne tient dans {vram:g} Go de VRAM")
    free_me = _on_an_empty_card(entries, gpu.get("vram_total_gb"))
    if free_me:
        reasons.append(
            f"carte libérée ({gpu['vram_total_gb']:g} Go) : {free_me['id']} "
            f"({free_me['needs']['vram_gb']:g} Go avec la marge de {MARGIN_GB:g} Go) "
            "tiendrait — libérer la VRAM d'abord"
        )
    engine = _engine_reason(profile, vram)
    if engine:
        reasons.append(engine)
    return {"entry": None, "alternatives": alternatives, "reasons": reasons}


def scan(
    profile: dict[str, Any] | None = None,
    catalog: dict[str, Any] | None = None,
    category: str = "chat",
    context_tokens: int | None = None,
) -> dict[str, Any]:
    """Profile + catalogue + recommendation, with the reasons that led there.

    `context_tokens` est la fenêtre que le poste demandera : elle change le cache de
    contexte, donc le verdict. Sans elle, l'estimation retombe sur son défaut.
    """
    measured = profile if profile is not None else measure_profile()
    book = catalog if catalog is not None else load_catalog()
    verdict = recommend(measured, book, category, context_tokens=context_tokens)
    return {
        "profile": measured,
        "catalog": {
            "version": book.get("version"),
            "updated": book.get("updated"),
            "count": len(book["entries"]),
        },
        **verdict,
    }


# --- consent gate ---------------------------------------------------------- #

OLLAMA_URL = os.environ.get("UHB_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")


#: Connexion : court. Un Ollama éteint doit se voir vite, pas faire attendre le CLI.
PULL_CONNECT_TIMEOUT = 10.0
#: Silence toléré ENTRE DEUX LIGNES du flux. Une vérification de fichier peut durer
#: des minutes sans rien envoyer (17 Go à relire) : ce n'est pas une panne, et le
#: téléchargement, lui, continue côté Ollama.
PULL_READ_TIMEOUT = 300.0


def _ollama_endpoint(url: str) -> tuple[str, str, int, str]:
    """Découpe `UHB_OLLAMA_URL` en ce que `http.client` attend, ou refuse.

    Trois exigences, mesurées : un schéma `http(s)` (un `https://` ne doit pas
    repartir en clair — vu le 30/11 : le faux serveur sans TLS a répondu 200), un
    préfixe de chemin conservé (`/v1` → `/v1/api/pull`, comme le faisait `urlopen`),
    et un port explicite.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in {"http", "https"}:
        raise MachineError(
            f"UHB_OLLAMA_URL doit être http(s) : {url or '(vide)'}", status=503
        )
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = (parts.path.rstrip("/") or "") + "/api/pull"
    return parts.scheme, host, port, path


#: Boucle locale : on s'y connecte DIRECTEMENT, même quand `HTTP_PROXY` est posé.
#: Mesuré sur ce poste : `proxy_bypass("127.0.0.1")` rend False, donc un poste
#: d'entreprise refuserait son propre Ollama — le cas d'usage normal.
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _proxy_for(host: str) -> str | None:
    """Le proxy qui s'appliquerait à cet hôte DISTANT, ou None.

    `urlopen` lisait `HTTP_PROXY`/`NO_PROXY` ; `http.client` ne lit rien. On ne
    laisse pas ce changement passer en silence : si un proxy s'applique à un hôte
    distant, le pull est refusé avec sa raison plutôt que de contourner la
    configuration de l'opérateur. La boucle locale, elle, n'est jamais concernée :
    un Ollama local derrière un proxy d'entreprise n'a pas de sens.
    """
    name = (host or "").lower().strip("[]")
    if name in LOCAL_HOSTS or name.startswith("127."):
        return None
    proxies = urllib.request.getproxies()
    if not proxies or urllib.request.proxy_bypass(host):
        return None
    return proxies.get("http") or proxies.get("https")


def _ollama_pull(
    tag: str, on_progress: Callable[[dict[str, Any]], None] | None = None
) -> dict[str, Any]:
    """Ask Ollama to pull a model, streaming its NDJSON progress.

    Deux délais distincts, parce que les confondre ment : le premier juge la
    connectabilité, le second la patience. Mesuré le 30/11 : avec un seul
    `urlopen(timeout=…)`, un flux muet 2 s après la première ligne rendait
    « Ollama injoignable » (502) alors que la progression était reçue et que le
    téléchargement continuait — un 502 dit « relance le pull », ce qui est faux ici.

    Ce qui est pris en charge : `http`, `https` (TLS), un préfixe de chemin.
    Ce qui ne l'est pas : passer par un proxy — refusé nommément (503), parce que
    `urlopen` le faisait et que `http.client` non. Ollama est un service local ;
    un tunnel vers un Ollama distant n'est pas éprouvé ici.
    """
    scheme, host, port, path = _ollama_endpoint(OLLAMA_URL)
    proxy = _proxy_for(host)
    if proxy:
        raise MachineError(
            f"UHB_OLLAMA_URL={OLLAMA_URL} passerait par le proxy {proxy} : non pris en "
            "charge. Ollama doit être joignable directement — retirer HTTP_PROXY / "
            "HTTPS_PROXY, ou ajouter l'hôte à NO_PROXY.",
            status=503,
        )
    factory = (
        http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    )
    connection = factory(host, port, timeout=PULL_CONNECT_TIMEOUT)
    last: dict[str, Any] = {}
    try:
        try:
            connection.connect()
        except TimeoutError as exc:
            raise MachineError(
                f"Ollama injoignable sur {OLLAMA_URL} : connexion sans réponse après "
                f"{PULL_CONNECT_TIMEOUT:g} s",
                status=502,
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise MachineError(
                f"Ollama injoignable sur {OLLAMA_URL} : {exc}", status=502
            ) from exc
        # À partir d'ici la connectivité est prouvée : seule la patience compte.
        if connection.sock is not None:
            connection.sock.settimeout(PULL_READ_TIMEOUT)
        connection.request(
            "POST",
            path,
            body=json.dumps({"model": tag, "stream": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        if response.status >= 400:
            raise MachineError(
                f"Ollama a répondu {response.status} au pull de {tag}", status=502
            )
        for raw in response:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                last = json.loads(line)
            except json.JSONDecodeError:
                continue
            if on_progress:
                on_progress(last)
    except TimeoutError as exc:
        raise MachineError(
            f"Ollama n'a rien envoyé pendant {PULL_READ_TIMEOUT:g} s : le suivi de "
            "l'état est perdu, le téléchargement peut continuer côté Ollama. "
            "Relancer le suivi, pas le pull.",
            status=504,
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise MachineError(
            f"Ollama injoignable sur {OLLAMA_URL} : {exc}", status=502
        ) from exc
    finally:
        connection.close()
    return last


def authorise_pull(entry: dict[str, Any], profile: dict[str, Any], accept: bool) -> str:
    """Return the allowed mode, or raise. Nothing downloads without this."""
    if not accept:
        raise MachineError(
            "téléchargement refusé : l'accord explicite (accept: true) est obligatoire",
            status=403,
        )
    gpu = profile.get("gpu") or {}
    vram = gpu.get("vram_free_gb")
    ram = (profile.get("ram") or {}).get("free_gb")
    if _fits_vram(entry, vram):
        return "vram"
    if _fits_offload(entry, vram, ram):
        return "offload"
    raise MachineError(
        f"{entry['id']} ne tient pas ici : {entry['needs']['vram_gb']:g} Go de VRAM requis "
        f"(+ {MARGIN_GB:g} Go de marge), VRAM libre mesurée : "
        f"{'inconnue' if vram is None else f'{vram:g} Go'}",
        status=409,
    )


#: Un `run_id` vient de l'URL (`/models/pull/<run_id>`) : c'est un NOM, jamais un
#: chemin. Liste blanche stricte, et 128 caractères — au-delà, ce n'est pas un
#: identifiant que le produit fabrique.
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _safe_run_id(run_id: Any) -> str:
    """Rend un `run_id` utilisable comme nom de fichier, ou refuse.

    Mesuré le 30/11 : `pull_status("a/../../secret")` rendait le contenu d'un
    `secret.json` situé dans le PARENT du dossier d'état. Sous Windows, `..` est
    normalisé lexicalement, donc `pull-a/..` annule le préfixe sans que `pull-a`
    existe ; sous POSIX il suffit qu'un tel dossier existe. La construction
    `directory / f"pull-{run_id}.json"` ne protège de rien : elle recopie.

    Un identifiant qui n'est pas un nom est refusé AVANT toute construction de
    chemin, et le message ne le répète pas — un run_id de 10 000 caractères n'a
    rien à faire dans une réponse ni dans un journal.
    """
    if (
        not isinstance(run_id, str)
        or ".." in run_id
        or not RUN_ID_PATTERN.fullmatch(run_id)
    ):
        raise MachineError("téléchargement inconnu", status=404)
    return run_id


def _sanitise_run_id(raw: str) -> str:
    """Fabrique un identifiant sur : ce que le produit écrit, il doit le relire."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
    return (cleaned or "pull")[:128]


def status_directory(status_dir: Path | None = None) -> Path:
    """Where pull progress lives. Overridable so tests never touch the real home."""
    if status_dir is not None:
        return Path(status_dir)
    configured = os.environ.get("UHB_MODELS_STATUS_DIR")
    if configured:
        return Path(configured)
    return Path.home() / ".uhb" / "models"


#: Combien de temps une écriture d'état peut attendre un lecteur qui tient le
#: fichier. Borné par le TEMPS, pas par un nombre d'essais : un antivirus ou
#: l'indexeur Windows peut tenir un handle bien plus longtemps qu'un lecteur de
#: test, et 10 essais de 20 ms (200 ms) ne couvrent pas ce cas. Attente croissante
#: pour ne pas marteler le disque pendant deux secondes.
STATE_WRITE_BUDGET = 2.0
STATE_WRITE_FIRST_DELAY = 0.01
STATE_WRITE_MAX_DELAY = 0.2


class StateWriteLost(RuntimeError):
    """L'état d'un téléchargement n'a pas pu être écrit, alors que le pull a tourné.

    Distinct d'un échec de téléchargement : sur Windows, ``os.replace`` échoue
    (WinError 5) tant qu'un autre handle lit le fichier — un panneau qui interroge
    l'état toutes les 20 ms suffit. Confondre les deux fait afficher « échec » pour
    un modèle déjà téléchargé, et pousse à relancer un pull inutile.
    """


#: États perdus, gardés en mémoire pour être servis même quand le fichier ne peut
#: pas être remplacé : un état perdu doit rester LISIBLE, sinon le panneau voit un
#: « starting » éternel et ne sait rien.
_LOST_STATES: dict[str, dict[str, Any]] = {}
_LOST_LOCK = threading.Lock()
#: Vérifier « déjà en cours ? » puis écrire « starting » n'est pas atomique dans un
#: serveur threadé : sans ce verrou, deux POST simultanés démarrent deux pulls.
#: Il ne couvre PAS le téléchargement, qui dure des minutes.
_PULL_START_LOCK = threading.Lock()


def _discard(path: Path) -> None:
    """Supprime un temporaire, sans masquer l'échec qui a mené ici.

    Sous Windows, le verrou qui empêche ``os.replace`` empêche souvent ``unlink`` :
    le temporaire survit alors, sans conséquence — les lecteurs ne lisent que le
    fichier d'état, et l'écriture suivante le réécrit. Un ``unlink`` en échec ne
    doit jamais remplacer l'erreur d'origine.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _record_lost(
    run_id: str,
    entry_id: str,
    mode: str,
    *,
    pull_succeeded: bool,
    error: str,
    pull_error: str | None = None,
) -> None:
    if pull_succeeded:
        message = (
            "état perdu : le téléchargement a réussi, mais l'état n'a pas pu être "
            f"écrit ({error}). Le modèle est probablement présent ; ne pas relancer "
            "un téléchargement."
        )
    else:
        message = f"état perdu : l'état n'a pas pu être écrit ({error})."
        if pull_error:
            message += f" Téléchargement en échec par ailleurs : {pull_error}."
    with _LOST_LOCK:
        _LOST_STATES[run_id] = {
            "id": run_id,
            "entry_id": entry_id,
            "mode": mode,
            "state": "state_lost",
            "error": message,
            "persisted": False,
        }
        while len(_LOST_STATES) > 50:
            _LOST_STATES.pop(next(iter(_LOST_STATES)))


#: Fenêtre pendant laquelle un état `starting`/`downloading` compte comme « en cours ».
#: Le worker réécrit l'état à chaque ligne du flux, et le budget de lecture vaut 300 s :
#: au-delà de dix minutes sans écriture, le fichier est un vestige, pas un pull vivant.
ACTIVE_PULL_WINDOW = 600.0


def _write_status_file(status_file: Path, payload: dict[str, Any]) -> None:
    """Écrit l'état, en attendant un lecteur qui tient le fichier.

    L'écriture reste atomique (tmp + ``os.replace``). Sur Windows, ``os.replace``
    échoue avec WinError 5 tant qu'un autre handle lit la cible : un lecteur qui
    interroge l'état toutes les 20 ms suffisait à transformer un succès en
    « échec ». On réessaie donc jusqu'à ``STATE_WRITE_BUDGET``, attente croissante,
    puis on lève : l'appelant doit alors dire « état perdu », pas « téléchargement
    échoué ».
    """

    temporary = status_file.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    deadline = time.monotonic() + STATE_WRITE_BUDGET
    delay = STATE_WRITE_FIRST_DELAY
    while True:
        try:
            os.replace(temporary, status_file)
            return
        except PermissionError as exc:
            if time.monotonic() >= deadline:
                _discard(temporary)
                raise StateWriteLost(
                    f"{status_file.name} est tenu par un autre lecteur : {exc}"
                ) from exc
            time.sleep(delay)
            delay = min(delay * 2, STATE_WRITE_MAX_DELAY)


def _active_pull(directory: Path, entry_id: str) -> str | None:
    """Le run_id d'un pull DÉJÀ EN COURS pour cette entrée, s'il y en a un.

    « En cours » = état `starting`/`downloading` ET fichier récent. L'ancienneté
    compte autant que l'état : un worker tué laisse un `downloading` pour toujours,
    et un fichier d'hier ne doit pas empêcher un téléchargement d'aujourd'hui. Un
    état illisible n'est pas un pull en cours — on ne bloque pas sur un JSON tronqué.
    """
    now = time.time()
    for path in sorted(directory.glob("pull-*.json")):
        try:
            if now - path.stat().st_mtime > ACTIVE_PULL_WINDOW:
                continue
            state = _read_status(path)
        except (OSError, ValueError):
            continue
        if state.get("entry_id") != entry_id:
            continue
        if state.get("state") in {"starting", "downloading"}:
            return str(state.get("id") or path.name[len("pull-") : -len(".json")])
    return None


def start_pull(
    entry_id: str,
    accept: bool,
    profile: dict[str, Any] | None = None,
    catalog: dict[str, Any] | None = None,
    pull_fn: Callable[[str, Callable[[dict[str, Any]], None] | None], dict[str, Any]]
    | None = None,
    token: str | None = None,
    status_dir: Path | None = None,
) -> dict[str, Any]:
    """Authorise, then run the pull in the background and report where to watch it."""
    book = catalog if catalog is not None else load_catalog()
    entry = _entry_by_id(book, entry_id)
    measured = profile if profile is not None else measure_profile()
    mode = authorise_pull(entry, measured, accept)

    directory = status_directory(status_dir)
    directory.mkdir(parents=True, exist_ok=True)
    # Vérifier puis réserver n'est pas atomique : deux POST simultanés peuvent passer
    # la vérification avant que le premier ait écrit « starting ». Le verrou couvre la
    # vérification ET la création de l'état ; le téléchargement, lui, reste dehors.
    with _PULL_START_LOCK:
        running = _active_pull(directory, entry_id)
        if running is not None:
            raise MachineError(f"téléchargement déjà en cours : {running}", status=409)
        # Un identifiant à la seconde collisionne : deux clics, ou deux pulls successifs
        # dans la même seconde, écrasaient le même fichier d'état. Nanosecondes + 3 octets
        # aléatoires, et tout reste dans la liste blanche des noms de fichier.
        run_id = _sanitise_run_id(
            token
            or f"{time.time_ns()}-{entry_id.replace(':', '-').replace('/', '-')}"
            f"-{os.urandom(3).hex()}"
        )
        status_file = directory / f"pull-{run_id}.json"
        _write_status_file(
            status_file,
            {
                "id": run_id,
                "entry_id": entry_id,
                "mode": mode,
                "state": "starting",
                "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
            },
        )

    def write(payload: dict[str, Any]) -> None:
        _write_status_file(status_file, payload)

    def worker() -> None:
        succeeded = False
        try:

            def progress(update: dict[str, Any]) -> None:
                """Met à jour l'affichage, au mieux.

                `_ollama_pull` appelle ce rappel sans try : une ``StateWriteLost``
                levée ici remonterait DANS le pull et couperait le flux. Un tick
                d'affichage perdu se rattrape au suivant ; seule l'écriture finale
                fait foi, et c'est elle qui décide entre « done » et « état perdu ».
                """
                try:
                    write(
                        {
                            "id": run_id,
                            "entry_id": entry_id,
                            "mode": mode,
                            "state": "downloading",
                            **update,
                        }
                    )
                except StateWriteLost:
                    pass

            last = (pull_fn or _ollama_pull)(entry_id, progress)
            succeeded = True
            write(
                {
                    "id": run_id,
                    "entry_id": entry_id,
                    "mode": mode,
                    "state": "done",
                    "result": last,
                }
            )
        except StateWriteLost as exc:
            _record_lost(
                run_id, entry_id, mode, pull_succeeded=succeeded, error=str(exc)
            )
        except Exception as exc:  # noqa: BLE001 - the worker must record its failure
            try:
                write(
                    {
                        "id": run_id,
                        "entry_id": entry_id,
                        "mode": mode,
                        "state": "failed",
                        "error": str(exc),
                    }
                )
            except StateWriteLost as lost:
                _record_lost(
                    run_id,
                    entry_id,
                    mode,
                    pull_succeeded=False,
                    error=str(lost),
                    pull_error=str(exc),
                )

    threading.Thread(target=worker, name=f"uhb-pull-{run_id}", daemon=True).start()
    return {
        "started": True,
        "id": run_id,
        "mode": mode,
        "status_url": f"/models/pull/{run_id}",
        "entry": _public(entry, mode, None),
    }


def _read_status(target: Path) -> dict[str, Any]:
    """Lit l'état, en réessayant quand le remplacement est en cours.

    Sur Windows, une lecture qui tombe pendant ``os.replace`` peut échouer avec
    ``PermissionError`` : mesuré le 29/11 sur la suite UHB elle-même
    (``test_the_pull_route_starts_with_accept``, `read_text` → Errno 13). Le
    fichier n'a pas disparu : il est en train d'être remplacé. Une absence réelle
    reste une absence (404), une lecture en course attend.
    """
    deadline = time.monotonic() + STATE_WRITE_BUDGET
    delay = STATE_WRITE_FIRST_DELAY
    while True:
        try:
            return json.loads(target.read_text(encoding="utf-8"))
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, STATE_WRITE_MAX_DELAY)


def pull_status(run_id: str, status_dir: Path | None = None) -> dict[str, Any]:
    """L'état d'un pull : la mémoire d'abord, le fichier ensuite.

    Un état perdu (fichier impossible à remplacer) n'existe QUE en mémoire : le
    chercher sur disque rendrait l'ancien « starting » pour toujours, et le panneau
    n'aurait aucun moyen de savoir que le téléchargement est terminé.
    """
    with _LOST_LOCK:
        lost = _LOST_STATES.get(run_id)
    if lost is not None:
        return dict(lost)
    run_id = _safe_run_id(run_id)
    directory = status_directory(status_dir)
    target = (directory / f"pull-{run_id}.json").resolve()
    # Ceinture et bretelles : même si la liste blanche évoluait, le fichier lu doit
    # rester dans le dossier d'état. Un `..` qui passe malgré tout ne sort pas d'ici.
    if target.parent != directory.resolve():
        raise MachineError("téléchargement inconnu", status=404)
    if not target.is_file():
        raise MachineError("téléchargement inconnu", status=404)
    return _read_status(target)


def uninstall_command(entry_id: str) -> str:
    """Documented removal: what the interface shows next to a downloaded model."""
    return f"ollama rm {entry_id}"

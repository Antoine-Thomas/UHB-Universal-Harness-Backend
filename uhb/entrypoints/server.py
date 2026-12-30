"""HTTP entrypoint: Anthropic ``/v1/messages`` and OpenAI ``/v1/chat/completions``.

This is the shape UHB takes for a control plane that only knows how to call an
API — OpenClaw's CLI backend can point here, and so can any product that sets a
base URL. Loopback only by default: a translator is an execution surface, and
``0.0.0.0`` is a mistake, not a convenience.

Two routes let a client decide *before* it spends: ``GET /modes`` says what each
mode may read, write and call, and ``POST /route`` returns the plan — the chain
of models and the reason for it — without running a turn. Neither touches an
adapter, so both are safe to call on every keystroke.

Loopback is not a boundary against the browser. Any page the user has open can
POST to ``127.0.0.1`` without a preflight (a ``text/plain`` body is a simple
request), so a turn could be spent on someone else's page: the response stays
unreadable cross-origin, the tokens do not. Two checks close that: a POST whose
``Origin`` is present but not loopback — including the opaque ``null`` of a
sandboxed iframe — is refused with 403, and a POST whose ``Content-Type`` is not
``application/json`` is refused with 415. A request with no ``Origin`` at all is
a non-browser client — curl, a harness — and is allowed, because the policy is
loopback-first, not browser-first. The ``Host`` header is held to loopback names
too: DNS rebinding makes a foreign name reach this port, and ``/status``,
``/runs`` and ``/machine/profile`` must not answer it.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse
from uuid import uuid4

from .. import __version__
from ..adapters.hermes import HermesAdapter
from ..core.contract import APPROVAL_POLICY
from ..core.executor import Executor
from ..core.health import Health
from ..core.router import Router
from ..core.types import StreamEvent, TaskContext
from ..hub.modes import (
    ModeRequired,
    ModesError,
    ModeViolation,
    UnknownMode,
    get_mode,
    load_modes,
)
from ..hub.router import (
    COMPLEXITIES,
    InvalidCatalog,
    UnroutableRequest,
    route,
    select_model,
)
from ..tools import catalog, desktop
from ..tools.execute import DEFAULT_TIMEOUT as TOOL_DEFAULT_TIMEOUT
from ..tools.execute import CodeExecutionError, execute_code, execute_facts
from . import memory_routes
from . import shutdown as shutdown_routes
from .panel import manual_path, status_payload
from .panel import render as render_panel
from .status import providers_facts

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8101

#: POST routes. They share the visitor checks (Origin, Content-Type) and
#: nothing else: `/route` plans a turn, it does not run one.
POST_ROUTES = ("/v1/chat/completions", "/v1/messages", "/route", "/rag/reindex",
               "/tools/execute", "/tools/approvals", "/runs", "/shutdown",
               "/machine/scan", "/models/pull")

#: How long an approval stays usable, and why a nonce rather than a boolean: a body
#: carrying `approved: true` proves nothing, since any client can send it. UHB issues
#: the nonce, keeps it in memory, accepts it once, and forgets it on expiry. An
#: interface can then only *carry* the operator's decision, never manufacture one.
APPROVAL_TTL = 120.0
#: La version de politique vient du contrat, jamais d'une copie locale : deux numéros
#: pourraient diverger, et le serveur annoncerait `1` en appliquant autre chose. L'alias
#: garde le nom historique pour les appelants existants.
POLICY_VERSION = APPROVAL_POLICY
#: `{nonce: _Pending}`. In memory on purpose: a restart asks again, and no permission
#: decision is ever written to disk. The payload hash is what makes an approval cover
#: *one action*: a nonce minted for `print(1)` cannot authorise anything else, which is
#: the hole measured on 2026-12-02. The target path and state are what make it cover
#: *one state of the world* (G54): an approval for a file that has since changed is a
#: permission over a world that no longer exists.
_APPROVALS: dict[str, _Pending] = {}
#: `{nonce: échéance d'origine}` des approbations invalidées. Deux scalaires seulement :
#: un tombstone n'a pas à savoir pourquoi il existe, la ligne de journal d'invalidation
#: l'a déjà dit, et un refus qui se rejoue ne doit pas pouvoir le reconstituer.
#: Aucune éviction en nombre : la borne est l'échéance, sinon une nonce invalidée
#: redeviendrait « inconnue » avant l'heure et la distinction serait perdue.
_TOMBSTONES: dict[str, float] = {}
_APPROVALS_LOCK = threading.Lock()
#: Serialises the OS accessibility calls behind the desktop tools. It lives here,
#: around the outer call, rather than in desktop.py: desktop.find() calls snapshot()
#: internally and a non-reentrant lock there would deadlock itself. The lock is only
#: taken after consume_approval() has released _APPROVALS_LOCK.
_DESKTOP_EXEC_LOCK = threading.Lock()
#: 256, arbitré par l'opérateur : constante de module, sans variable d'environnement ni
#: entrée de configuration. Au-delà on refuse une NOUVELLE approbation ; on n'évince
#: jamais une nonce vivante pour faire de la place.
MAX_PENDING = 256

# --- the operator's secret -------------------------------------------------
#: A secret the *operator* creates, distinct from the shutdown token on purpose: being
#: allowed to stop the stack must not imply being allowed to run code inside it. One
#: leaked token should cost one capability, not three.
OPERATOR_TOKEN_ENV = "UHB_OPERATOR_TOKEN"
OPERATOR_TOKEN_FILE_ENV = "UHB_OPERATOR_TOKEN_FILE"
#: The same header as /shutdown — one convention, two secrets. Sending the shutdown
#: token here is a 403, not a silent pass.
OPERATOR_TOKEN_HEADER = "X-UHB-Token"
#: Said in every refusal: a boundary documented only in a README is a boundary nobody
#: reads at the moment it matters.
OPERATOR_LIMIT = (
    "A process running under the same Windows account and able to read the secret "
    "file can reproduce these calls."
)


def operator_token_path() -> Path:
    """Where the operator keeps the secret: ``$UHB_OPERATOR_TOKEN_FILE`` or ``~/.uhb``."""
    configured = os.environ.get(OPERATOR_TOKEN_FILE_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".uhb" / "operator-token"


def operator_secret() -> str:
    """The operator secret, or "" when there is none. Never created, never logged.

    Unlike the shutdown token, this one is never generated on first use: a secret a
    program writes for itself protects nobody. Absent means refuse.
    """
    from_env = os.environ.get(OPERATOR_TOKEN_ENV, "").strip()
    if from_env:
        return from_env
    try:
        return operator_token_path().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        # Un fichier présent mais pas en UTF-8 vaut « pas de secret » : le refus typé
        # est le comportement voulu, et `UnicodeDecodeError` n'est pas un `OSError` —
        # sans ce cas, l'exception remontait jusqu'au handler, ou jusqu'au démarrage.
        return ""


def operator_token_hint() -> str:
    """The command that makes the failure reparable in one paste.

    Le chemin est injecté par ``repr``, jamais dans une chaîne brute : un profil nommé
    ``o'brien`` produisait un chemin inséré entre ``r'…'``, où l'apostrophe fermait la
    chaîne. La commande avait l'air valide et levait une SyntaxError à l'exécution —
    c'est-à-dire au moment précis où l'utilisateur cherchait à se dépanner.
    """
    path = operator_token_path()
    command = (
        'python -c "import pathlib,secrets; '
        f"p=pathlib.Path({str(path)!r}); "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        'p.write_text(secrets.token_urlsafe(32)+chr(10))"'
    )
    return (
        f"no operator secret is configured: {OPERATOR_TOKEN_ENV} is unset and {path} "
        f"does not exist. Create it with:\n    {command}"
    )


@dataclass(frozen=True, slots=True)
class OperatorCheck:
    """Whether the caller holds the operator secret, and the refusal when it does not."""

    ok: bool
    status: int = 200
    code: str = ""
    message: str = ""


def check_operator(given: str | None) -> OperatorCheck:
    """Three refusals, because they are three different problems to fix."""
    secret = operator_secret()
    if not secret:
        return OperatorCheck(
            False, 403, "operator_token_not_configured",
            operator_token_hint() + "\n" + OPERATOR_LIMIT,
        )
    value = (given or "").strip()
    if not value:
        return OperatorCheck(
            False, 403, "operator_token_missing",
            f"this route needs the operator secret in the {OPERATOR_TOKEN_HEADER} header "
            f"(the operator's copy is {operator_token_path()}). " + OPERATOR_LIMIT,
        )
    if not hmac.compare_digest(value.encode("utf-8"), secret.encode("utf-8")):
        return OperatorCheck(
            False, 403, "operator_token_invalid",
            f"{OPERATOR_TOKEN_HEADER} does not match this server's operator secret "
            f"({operator_token_path()}). " + OPERATOR_LIMIT,
        )
    return OperatorCheck(True)


#: An absolute Windows path, `C:\...` or `C:/...`. Only those are normalised: an
#: ordinary string — a shell command, a snippet — stays verbatim.
_WINDOWS_PATH = re.compile(r"^[A-Za-z]:[\\/]")


def _canonical(value: Any) -> Any:
    """Canonical form of one parameter, so that two equal actions hash equally.

    Resolved: absolute Windows paths (case and separators). Verbatim: everything else,
    and in particular a shell command — spaces, quotes and operators change its meaning,
    so normalising them would approve something other than what the operator was shown.
    """
    if isinstance(value, Mapping):
        return {
            str(key): _canonical(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if isinstance(value, str) and os.name == "nt" and _WINDOWS_PATH.match(value):
        try:
            return os.path.normcase(str(Path(value).resolve()))
        except OSError:  # a path we cannot resolve is compared as written
            return value
    return value


def approval_digest(
    tool: str,
    params: Mapping[str, Any] | None = None,
    *,
    cwd: str | None = None,
    mode: str | None = None,
    policy: int = POLICY_VERSION,
    target: Mapping[str, str] | None = None,
) -> str:
    """The fingerprint of one action: what it is, and the context it would run in.

    Covers `params` (the body actually executed), the working directory, the mode and
    the policy version. It does **not** cover the envelope (``timeout``,
    ``include_base64``): binding those would break an approval on a setting change and
    teach everyone to re-ask without reading.
    """
    payload = {
        "tool": str(tool),
        "params": _canonical(dict(params or {})),
        "cwd": _canonical(str(cwd)) if cwd else "",
        "mode": str(mode or ""),
        "policy": int(policy),
    }
    if target is not None:
        # G54 : la cible est liée par son CHEMIN et son ÉTAT, ensemble. Le chemin seul ne
        # suffit pas (deux fichiers de même contenu partageraient une empreinte) et l'état
        # seul non plus (on pourrait approuver A pour exécuter B). La clé est ABSENTE quand
        # aucune cible n'est déclarée : une clé vide changerait les octets, donc toutes les
        # empreintes historiques (vecteurs a38600d0… et 1d346a09…).
        payload["target"] = {
            "path": str(target.get("path", "")),
            "state": str(target.get("state", "")),
        }
    # `allow_nan=False` : NaN et Infinity ne sont pas du JSON. Les accepter produirait
    # une empreinte calculable côté UHB et refusée côté UH (``_action_digest`` rend
    # "") ; un refus net ici vaut mieux qu'un accord signé sur du non-JSON.
    blob = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ApprovalCheck:
    """The answer — and why — with a boolean face.

    ``if not consume_approval(...)`` keeps meaning what it always meant, so a caller
    that only wants the verdict cannot accidentally treat a refusal as a pass while a
    caller that needs the reason (the 409) can read it.
    """

    ok: bool
    reason: str = ""
    #: Diagnostic du refus. Va au JOURNAL, jamais au corps HTTP (spec G54 §5) : le client
    #: ne reçoit que le code, la distinction `path` / `state` reste côté serveur.
    detail: str = ""
    expected_state: str = ""
    observed_state: str = ""
    target_path: str = ""
    cwd: str = ""
    invalidated: int = 0

    def __bool__(self) -> bool:
        return self.ok


class ApprovalCheckFailed(RuntimeError):
    """The verifier itself failed. Nothing runs, and the client is told which gate.

    Distinct d'un refus métier : un nonce qui ne correspond pas est un `409`, une
    empreinte qu'on ne peut ni calculer ni lire est une panne du serveur. Les deux
    refusent l'exécution ; seul le premier est la faute de l'appelant.
    """


#: Une empreinte de `approval_digest` : sha256 en hexadécimal minuscule, et rien d'autre.
_DIGEST_LENGTH = 64
_DIGEST_ALPHABET = frozenset("0123456789abcdef")


def _checked_digest(value: object) -> str:
    """Validate a digest, or refuse: an unusable fingerprint is not an approval."""
    if not isinstance(value, str) or len(value) != _DIGEST_LENGTH:
        raise ApprovalCheckFailed("the approval digest is not a sha256 fingerprint")
    lowered = value.lower()
    if not set(lowered) <= _DIGEST_ALPHABET:
        raise ApprovalCheckFailed("the approval digest is not hexadecimal")
    return lowered


class ApprovalRefused(RuntimeError):
    """Un refus du MINT : la requête est comprise et rejetée, ce n'est pas une panne.

    Porte son statut et son code pour que le gestionnaire HTTP n'ait pas à deviner, et
    pour qu'un refus d'approbation ne se confonde jamais avec un 500 de vérificateur.
    """

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


#: Un état de cible est une VALEUR ÉTIQUETÉE, jamais un hash nu : « absent » n'est pas
#: « aucun contrôle », c'est un état qui doit rester égal à lui-même. Un fichier qui
#: apparaît entre l'approbation et l'exécution est un changement d'état.
TARGET_ABSENT = "absent"
TARGET_HASH_PREFIX = "sha256:"


class _UnstableRead(RuntimeError):
    """Le fichier a changé d'identité pendant qu'on le lisait."""


@dataclass(frozen=True, slots=True)
class _Pending:
    """Une approbation minta, et l'état du monde contre lequel elle l'a été."""

    expiry: float
    tool: str
    payload_hash: str
    target_path: str | None = None
    target_state: str | None = None


def _canonical_target_path(target_path: str, cwd: str | None) -> str:
    """Le chemin canonique d'une cible : joint à `cwd`, résolu, normalisé.

    `realpath` résout les liens, `normcase` normalise casse et séparateurs là où le
    système en a (Windows). Calculé ici, jamais laissé à `_canonical` : son heuristique
    ne reconnaît que les chemins Windows absolus et laisserait un chemin POSIX verbatim.
    """
    base = cwd or os.getcwd()
    joined = target_path if os.path.isabs(target_path) else os.path.join(base, target_path)
    return os.path.normcase(os.path.realpath(joined))


def _inside(path: str, root: str) -> bool:
    """Vrai si `path` est `root` ou vit dessous. `commonpath` lève sur deux volumes."""
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _hash_open_target(path: str) -> str:
    """SHA-256 du contenu d'UN descripteur, en détectant une lecture instable.

    L'identité (dev, ino, taille, mtime_ns) encadre la lecture : elle sert à savoir si
    l'on a lu un fichier stable, jamais à établir l'identité du contenu — la preuve, c'est
    le SHA-256. Ce que ceci ne voit pas, et qu'aucun verrou ne peut voir : une écriture
    suivie d'un retour à l'identité initiale, ou un rename atomique après le dernier
    fstat. Le point de linéarisation est le second fstat, borné par le premier.
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags | nofollow)
    except OSError:
        if not nofollow:
            raise
        # Plateforme sans O_NOFOLLOW (Windows) : l'islink() de `_capture_target` est la
        # seule réduction de fenêtre disponible, et elle n'est pas atomique.
        fd = os.open(path, flags)
    try:
        before = os.fstat(fd)
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            digest.update(chunk)
        after = os.fstat(fd)
    finally:
        os.close(fd)
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise _UnstableRead("the target changed while it was read")
    return TARGET_HASH_PREFIX + digest.hexdigest()


def _capture_target(target_path: str, cwd: str | None) -> tuple[str, str]:
    """Chemin canonique et état d'une cible. Une seule reprise, puis refus fail-closed."""
    text = target_path.strip()
    if not text:
        raise ApprovalRefused(400, "invalid_request", "target_path must be a non-empty string")
    if not os.path.isabs(text):
        # F2 : un chemin relatif se résoudrait contre le cwd du serveur alors que l'extrait
        # tourne dans le dossier du run — deux fichiers différents pour une même écriture.
        raise ApprovalRefused(400, "invalid_request", "target_path must be an absolute path")
    base = cwd or os.getcwd()
    joined = text  # absolu depuis la garde F2 ci-dessus
    if os.name == "nt" and os.path.islink(joined):
        raise ApprovalRefused(400, "invalid_request", "target_path names a symlink")
    canonical = _canonical_target_path(text, cwd)
    root = os.path.normcase(os.path.realpath(base))
    if not _inside(canonical, root):
        raise ApprovalRefused(
            403, "target_outside_workspace", "target_path is outside the workspace this server serves"
        )
    if os.path.isdir(canonical):
        raise ApprovalRefused(400, "invalid_request", "target_path names a directory")
    for attempt in (1, 2):
        try:
            return canonical, _hash_open_target(canonical)
        except FileNotFoundError:
            # Absent n'est pas « pas de contrôle » : c'est un état, qui devra rester égal.
            return canonical, TARGET_ABSENT
        except (_UnstableRead, OSError):
            if attempt == 2:
                raise ApprovalRefused(
                    409, "target_unreadable", "the target could not be read coherently"
                ) from None
    raise ApprovalRefused(409, "target_unreadable", "the target could not be read coherently")


def _verify_digest(
    tool: str,
    params: Mapping[str, Any] | None,
    *,
    cwd: str | None,
    mode: str | None,
    target: Mapping[str, str] | None = None,
) -> str:
    """Compute the digest of the action about to run, fail-closed on any doubt.

    Une exception du vérificateur, une valeur illisible : dans les deux cas rien ne
    s'exécute. Le détail reste dans le journal, jamais dans la réponse — une traceback
    envoyée au client est une fuite, et une connexion coupée est un refus illisible.
    """
    try:
        return _checked_digest(approval_digest(tool, params, cwd=cwd, mode=mode, target=target))
    except ApprovalCheckFailed:
        raise
    except Exception as exc:  # the verifier may fail in any way
        raise ApprovalCheckFailed(f"the approval verifier raised {exc.__class__.__name__}") from exc


def issue_approval(
    tool: str,
    params: Mapping[str, Any] | None = None,
    ttl: float = APPROVAL_TTL,
    *,
    cwd: str | None = None,
    mode: str | None = None,
    target_path: str | None = None,
) -> dict[str, Any]:
    """Mint a single-use approval for one tool call, on one body and one target state.

    La capture de la cible se fait AVANT le verrou : c'est de l'E/S, elle n'a rien à
    faire sous `_APPROVALS_LOCK`. La réponse porte `target` en clair (`null` sans cible) :
    c'est la seule preuve, côté client, que le binding a été accepté — un serveur plus
    ancien ignore `target_path` en silence, et l'interface doit pouvoir le voir.
    """
    target: dict[str, str] | None = None
    if target_path is not None:
        canonical, state = _capture_target(target_path, cwd)
        target = {"path": canonical, "state": state}
    digest = _verify_digest(tool, params, cwd=cwd, mode=mode, target=target)
    nonce = secrets.token_urlsafe(24)
    with _APPROVALS_LOCK:
        now = time.monotonic()
        _purge_expired(now)
        if len(_APPROVALS) >= MAX_PENDING:
            raise ApprovalRefused(
                503,
                "approval_capacity",
                "too many approvals are pending: use or let expire the ones you have, then ask again",
            )
        _APPROVALS[nonce] = _Pending(
            expiry=now + max(1.0, ttl),
            tool=tool,
            payload_hash=digest,
            target_path=target["path"] if target else None,
            target_state=target["state"] if target else None,
        )
    return {
        "approval_id": nonce,
        "tool": tool,
        # The prefix is enough for a human reading a log; the full digest stays server-side.
        "digest": digest[:12],
        "expires_in": max(1.0, ttl),
        "target": target,
    }


def consume_approval(
    nonce: str,
    tool: str,
    params: Mapping[str, Any] | None = None,
    *,
    cwd: str | None = None,
    mode: str | None = None,
    target_path: str | None = None,
) -> ApprovalCheck:
    """True once per nonce, and only for the action — and the world — it was minted for.

    Consumed even when the answer is no: a nonce that could be retried after a refusal
    is a permission that outlives the decision. Ordre imposé (spec G54 §5) : expiration,
    puis outil, puis CIBLE, puis empreinte — la cible avant l'empreinte, parce que
    l'empreinte contient la cible : l'ordre inverse dirait « redemande » là où il faut
    dire « refais le plan ».

    Toutes les comparaisons qui suivent le verrou sont PURES : la capture de la cible et
    le calcul d'empreinte ont eu lieu avant. C'est ce qui permet de tenir le verrou de la
    purge jusqu'à l'invalidation sans jamais faire d'E/S dessous.
    """
    if not nonce:
        return ApprovalCheck(False, "unknown_nonce")
    # Chemin rapide : une nonce que personne n'a mintée ne coûte aucune lecture de fichier.
    # Une nonce expirée mais pas encore purgée est toujours présente, donc elle suit le
    # chemin complet et rend « expired », pas « inconnue ».
    with _APPROVALS_LOCK:
        known = nonce in _APPROVALS or nonce in _TOMBSTONES
    if not known:
        return ApprovalCheck(False, "unknown_nonce")
    target: dict[str, str] | None = None
    if target_path is not None:
        try:
            canonical, state = _capture_target(target_path, cwd)
        except ApprovalRefused as exc:
            # Cible illisible : le nonce est brûlé, personne d'autre n'est invalidé.
            with _APPROVALS_LOCK:
                _APPROVALS.pop(nonce, None)
            return ApprovalCheck(False, "target_unreadable", detail=exc.code)
        target = {"path": canonical, "state": state}
    try:
        expected = _verify_digest(tool, params, cwd=cwd, mode=mode, target=target)
    except ApprovalCheckFailed:
        # Un vérificateur qui lève brûle la nonce : c'est la garantie « nonce brûlé au
        # refus », elle vaut aussi quand la panne est du côté du serveur.
        with _APPROVALS_LOCK:
            _APPROVALS.pop(nonce, None)
        raise

    with _APPROVALS_LOCK:
        now = time.monotonic()
        # Capture AVANT la purge : une nonce pending expirée doit rendre « expired » de
        # façon déterministe, et non dépendre d'un mint qui aurait purgé l'entrée avant
        # nous (uhb/tests/test_approval_binding.py:105 épingle cette raison).
        expired_pending = {name for name, pending in _APPROVALS.items() if pending.expiry < now}
        _purge_expired(now)
        entry = _APPROVALS.pop(nonce, None)
        tombstone = _TOMBSTONES.pop(nonce, None)
        if tombstone is not None:
            return ApprovalCheck(
                False,
                "target_state_changed",
                detail="invalidated",
                observed_state=target["state"] if target else "",
                target_path=target["path"] if target else "",
                cwd=cwd or "",
            )
        if entry is None:
            return ApprovalCheck(False, "expired" if nonce in expired_pending else "unknown_nonce")
        if entry.expiry < now:
            return ApprovalCheck(False, "expired")
        if entry.tool != tool:
            return ApprovalCheck(False, "tool_mismatch")
        # --- cible AVANT l'empreinte -------------------------------------
        requested_path = target["path"] if target else None
        requested_state = target["state"] if target else None
        if entry.target_path != requested_path:
            # D2 (ii) : la demande n'est pas celle qui a été approuvée. La nonce est brûlée
            # et tombstonée, RIEN d'autre n'est invalidé — sinon quiconque possède une nonce
            # viderait la file d'approbations de l'opérateur en nommant un autre fichier.
            _TOMBSTONES[nonce] = entry.expiry
            return ApprovalCheck(
                False,
                "target_state_changed",
                detail="path",
                expected_state=entry.target_state or "",
                observed_state=requested_state or "",
                target_path=requested_path or entry.target_path or "",
                cwd=cwd or "",
            )
        if entry.target_state != requested_state:
            # D2 (i) : le chemin est le même, le monde a bougé. Invalidation globale, sous
            # CE verrou : aucun mint ne peut s'insérer entre le pop et le vidage.
            invalidated = _invalidate_all()
            _TOMBSTONES[nonce] = entry.expiry
            print(
                f"[uhb] approval invalidated — expected={entry.target_state or ''} "
                f"observed={requested_state or ''} path={entry.target_path or ''} "
                f"cwd={cwd or ''} invalidated={invalidated} "
                f"reason=target_state_changed detail=state policy={POLICY_VERSION}",
                flush=True,
            )
            return ApprovalCheck(
                False,
                "target_state_changed",
                detail="state",
                expected_state=entry.target_state or "",
                observed_state=requested_state or "",
                target_path=entry.target_path or "",
                cwd=cwd or "",
                invalidated=invalidated,
            )
        # E1b : l'empreinte stockée ET celle recalculée passent le même contrôle. Un
        # vérificateur qui lève, ou qui rend une valeur inutilisable, remonte en
        # ApprovalCheckFailed — jamais un accord par défaut, jamais un `compare_digest`
        # sur un objet qui n'est pas une chaîne (ce qui levait un TypeError hors réponse).
        stored = _checked_digest(entry.payload_hash)
        if not hmac.compare_digest(stored, expected):
            return ApprovalCheck(False, "params_mismatch")
        return ApprovalCheck(True)


def _purge_expired(now: float | None = None) -> None:
    """Retire les pending ET les tombstones échus, avec UNE SEULE référence temporelle.

    Appelée sous `_APPROVALS_LOCK` (mint et consommation) : elle ne prend pas le verrou
    elle-même, un `threading.Lock` n'étant pas réentrant. La borne des tombstones est leur
    échéance d'origine, jamais un plafond en nombre : une nonce invalidée reste donc
    identifiable comme telle jusqu'à l'heure qu'elle aurait eue de toute façon.
    """
    moment = time.monotonic() if now is None else now
    for nonce in [name for name, pending in _APPROVALS.items() if pending.expiry < moment]:
        _APPROVALS.pop(nonce, None)
    for nonce in [name for name, expiry in _TOMBSTONES.items() if expiry < moment]:
        _TOMBSTONES.pop(nonce, None)


def _invalidate_all() -> int:
    """Déplace TOUS les pending vers les tombstones, et rend le nombre déplacé.

    Appelée sous `_APPROVALS_LOCK`, depuis la branche qui vient de constater qu'un état
    de cible a bougé : chaque approbation en attente portait sur un monde qui n'existe
    plus. Le déni de service est assumé et documenté (spec §10, L4) : une seule détection
    vide la file, c'est le prix d'un état partagé cohérent.
    """
    moved = 0
    for nonce, pending in list(_APPROVALS.items()):
        _TOMBSTONES[nonce] = pending.expiry
        moved += 1
    _APPROVALS.clear()
    return moved


#: Closed list: every desktop tool is gated the same way as execute_code. A new
#: desktop tool must be added here and in TOOL_CALLS; there is no prefix wildcard.
DESKTOP_TOOLS: frozenset[str] = frozenset({
    "desktop_windows",
    "desktop_snapshot",
    "desktop_find",
    "desktop_click",
    "desktop_type",
    "desktop_open_url",
})

#: The implementations behind `POST /tools/<name>`. One table, so the catalogue and
#: the dispatch cannot disagree about what exists; a name in `catalog.TOOLS` with no
#: entry here answers 500 "catalogued but not wired", which is the bug it is.
TOOL_CALLS: dict[str, Callable[..., dict[str, Any]]] = {
    "desktop_windows": desktop.windows,
    "desktop_snapshot": desktop.snapshot,
    "desktop_find": desktop.find,
    "desktop_click": desktop.click,
    "desktop_type": desktop.type_text,
    "desktop_open_url": desktop.open_url,
}


def _validate_tool_parameter(name: str, value: Any, schema: Mapping[str, Any]) -> None:
    """Validate the desktop parameter types the catalogue publishes."""
    expected = schema.get("type")
    if expected == "string" and not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if expected == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer")
        if "minimum" in schema and value < int(schema["minimum"]):
            raise ValueError(f"{name} must be >= {schema['minimum']}")
        if "maximum" in schema and value > int(schema["maximum"]):
            raise ValueError(f"{name} must be <= {schema['maximum']}")
    if expected == "boolean" and not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    allowed = schema.get("enum")
    if allowed is not None and value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(map(str, allowed))}")


def _canonicalize_tool_params(name: str, params: Mapping[str, Any] | None) -> dict[str, Any]:
    """The one canonical argument object shared by mint and execution.

    Only keys declared in the catalogue are kept, schema defaults are filled in, and
    required keys are checked. Extra keys are ignored, so an ``approval_id`` sent in
    the same body never reaches TOOL_CALLS and never changes the fingerprint.
    """
    spec = catalog.get(name)
    if spec is None:
        raise ValueError(f"unknown tool {name!r}")
    if params is None:
        given: Mapping[str, Any] = {}
    elif isinstance(params, Mapping):
        given = params
    else:
        raise ValueError("params must be an object")
    schema = spec.parameters.get("properties") or {}
    required = list(spec.parameters.get("required") or [])
    missing = [key for key in required if key not in given]
    if missing:
        raise ValueError(f"missing required parameter(s): {', '.join(missing)}")
    canonical: dict[str, Any] = {}
    for key, field_schema in schema.items():
        if key in given:
            _validate_tool_parameter(key, given[key], field_schema)
            canonical[key] = given[key]
        elif "default" in field_schema:
            canonical[key] = field_schema["default"]
    return canonical

#: A handled refusal is a status the client can act on, not a 500.
TOOL_REFUSAL_STATUS = {
    "platform_unavailable": 503,
    "backend_missing": 503,
    "backend_failed": 500,
    "stale_ref": 409,
    "target_not_found": 404,
    "action_failed": 502,
    "unsafe_url": 400,
    "invalid_url": 400,
    "invalid_request": 400,
    "unsupported_target": 400,
    "browser_failed": 502,
    "browser_refused": 502,
}


def _post_state(result: dict[str, Any], expect: dict[str, Any]) -> dict[str, Any]:
    """Compare the effect the caller declared with the effect that happened.

    Absent when nothing was declared — an empty "verified: true" would be a claim
    nobody made. A mismatch is not a crash: the code ran, the effect did not, and
    the answer says which check failed.
    """
    run_dir = Path(str(result.get("run_dir") or ""))
    checks: dict[str, bool] = {}
    wanted_file = str(expect.get("file") or "").strip()
    if wanted_file:
        checks["file"] = (run_dir / wanted_file).exists()
    if expect.get("stdout_contains") is not None:
        checks["stdout"] = str(expect["stdout_contains"]) in str(result.get("stdout") or "")
    if not checks:
        return {}
    verified = all(checks.values())
    payload: dict[str, Any] = {"post_state": {"checks": checks, "verified": verified},
                               "verified": verified}
    if not verified:
        payload["ok"] = False
        payload["reason"] = {
            "code": "post_state_mismatch",
            "hint": "the code ran, but the effect you declared did not happen",
            "checks": checks,
        }
    return payload


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages or []):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ).strip()
    return ""


def _run_turn(
    adapter, prompt: str, model_ref: str, workspace: str, mode_name: str = ""
) -> list[StreamEvent]:
    executor = Executor(adapter)

    async def collect() -> list[StreamEvent]:
        events: list[StreamEvent] = []
        async for event in executor.execute_task(
            prompt,
            TaskContext(workspace=workspace, model_ref=model_ref, metadata={"mode": mode_name}),
        ):
            events.append(event)
        return events

    return asyncio.run(collect())


#: Only these origins may read `/status` from a browser. A dashboard on another
#: loopback port (the common case) and a page opened from disk (`null`) qualify;
#: any other website the user visits does not get the header at all.
LOOPBACK_ORIGIN = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$")
#: En-tête Host admis : la boucle locale seule, avec ou sans port (DNS rebinding).
LOOPBACK_HOST = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$", re.IGNORECASE)


class Handler(BaseHTTPRequestHandler):
    adapter = HermesAdapter()
    workspace = ""
    #: The envelope this instance serves. `uhb run --mode` sets it; `chat` is the
    #: read-only default, so a server started without a mode cannot write.
    mode = "chat"
    #: The server this handler serves. `make_server` sets it per instance; the
    #: shutdown route needs it to close the socket it is answering on.
    owner: ThreadingHTTPServer | None = None

    server_version = "uhb/0.1"

    # -- routing --------------------------------------------------------------

    def do_GET(self) -> None:
        if self._host_refused():
            self._json(403, {"error": {"message": "host not allowed", "type": "forbidden"}})
            return
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path in ("/health", "/healthz"):
            checks = asyncio.run(Health(workspace=self.workspace or None).health()).checks
            self._json(200, {"status": "ok", "checks": checks})
            return
        if path == "/v1/models":
            router = Router.from_config()
            self._json(200, {"object": "list", "data": [
                {"id": name, "object": "model"} for name in sorted(router.providers)
            ]})
            return
        if path == "/modes":
            # Permissions, not prose: a client must know what a mode may read,
            # write and call before it picks one. `source` is never exposed - it
            # is a filesystem path, and to_dict() already leaves it out.
            modes = [spec.to_dict() for _name, spec in sorted(load_modes().items())]
            self._json(200, {"modes": modes, "count": len(modes)})
            return
        if path == "/tools" or path.startswith("/tools/"):
            self._tools_catalog(path)
            return
        if path in ("/", "/index.html"):
            self._html(200, render_panel(
                version=__version__, mode=self.mode,
                harness=getattr(self.adapter, "name", type(self.adapter).__name__),
                shutdown_token=self._shutdown_token(),
            ))
            return
        if path == "/status":
            self._json(200, status_payload(
                version=__version__,
                mode=self.mode,
                harness=getattr(self.adapter, "name", type(self.adapter).__name__),
                providers=providers_facts(Router.from_config()),
                modes=sorted(load_modes()),
                execute=execute_facts(),
                approval_policy=APPROVAL_POLICY,
            ))
            return
        if path.startswith("/runs/") and "/artifacts/" in path:
            self._run_artifact(path)
            return
        if path == "/runs":
            # The lifecycle of `~/.uhb/runs`: what exists, what weighs what, and the
            # policy in force. Reads only - closing and pruning are POSTs.
            from .. import runs as lifecycle

            try:
                self._json(200, lifecycle.status())
            except lifecycle.RunsError as exc:
                self._json(409, {"error": {"message": str(exc), "type": "runs_error"}})
            return
        if path == "/models/catalog":
            # The catalogue is policy: UH reads it here and never keeps a copy.
            from ..core import machine as models

            try:
                book = models.load_catalog()
            except models.MachineError as exc:
                self._json(exc.status, {"error": {"message": str(exc), "type": "catalog"}})
                return
            self._json(200, book)
            return
        if path == "/machine/profile":
            # Measured, never guessed: `unknown` names what could not be read.
            from ..core import machine as models

            self._json(200, models.measure_profile())
            return
        if path.startswith("/models/pull/"):
            from ..core import machine as models

            run_id = path.split("/models/pull/", 1)[1]
            try:
                self._json(200, models.pull_status(run_id))
            except models.MachineError as exc:
                self._json(exc.status, {"error": {"message": str(exc), "type": "pull"}})
            return
        if path == "/rag/status":
            # What is on disk, and whether the separate RAG service is up. No
            # index is ever built here: it is compiled from the operator's notes.
            self._json(200, memory_routes.rag_status())
            return
        if path == "/siyuan/blocks":
            query = parse_qs(urlparse(self.path).query)
            limit = (query.get("limit") or [str(memory_routes.DEFAULT_BLOCKS)])[0]
            wanted = (query.get("path") or [""])[0]
            try:
                payload = memory_routes.siyuan_blocks(limit=int(limit), path=wanted)
            except ValueError:
                self._json(400, {"error": {"message": "limit must be an integer",
                                           "type": "invalid_request"}})
                return
            except memory_routes.MemoryRouteError as exc:
                self._json(exc.status, {"error": {"message": str(exc), "type": "memory"}})
                return
            self._json(200, payload)
            return
        if path == "/docs/manuel.pdf":
            self._manual("fr")
            return
        if path == "/docs/manual.pdf":
            self._manual("en")
            return
        self._json(404, {"error": {"message": "not found", "type": "not_found"}})

    def _manual(self, lang: str = "fr") -> None:
        """Serve an embedded manual as a download, or say precisely why it is absent."""
        path = manual_path(lang)
        if lang == "en" and not path.is_file():  # never 404 when only one language shipped
            path = manual_path("fr")
        if not path.is_file():
            self._json(404, {"error": {
                "message": "the manual is not installed with this package: "
                           "reinstall with `pip install -e .` from a checkout, or read "
                           "the markdown next to it",
                "type": "not_found"}})
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", 'attachment; filename="MANUEL_UHB.pdf"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _run_artifact(self, path: str) -> None:
        """GET ``/runs/<run>/artifacts/<relative>``: one image written by a run.

        Lecture seule, boucle locale (la garde Host est déjà passée) : un cockpit peut
        afficher une image même trop grande pour le base64 inline. Tout chemin hors du
        dossier du run, hors images ou hors ``runs_root`` répond 404.
        """
        from ..tools import execute as tool

        match = re.match(r"^/runs/([A-Za-z0-9._-]+)/artifacts/(.+)$", unquote(path))
        if not match:
            self._json(404, {"error": {"message": "not found", "type": "not_found"}})
            return
        run_id, relative = match.groups()
        parts = Path(relative).parts
        if run_id in (".", "..") or ".." in parts or relative.startswith(".mpl/"):
            self._json(404, {"error": {"message": "not found", "type": "not_found"}})
            return
        mime = tool.IMAGE_MIME.get(Path(relative).suffix.lower())
        if not mime or Path(relative).name in tool.HARNESS_FILES:
            self._json(404, {"error": {"message": "not found", "type": "not_found"}})
            return
        root = tool.runs_root().resolve()
        run_dir = (root / run_id).resolve()
        if run_dir.parent != root or not run_dir.is_dir():
            self._json(404, {"error": {"message": "not found", "type": "not_found"}})
            return
        target = (run_dir / relative).resolve()
        if not target.is_relative_to(run_dir) or not target.is_file():
            self._json(404, {"error": {"message": "not found", "type": "not_found"}})
            return
        try:
            size = target.stat().st_size
        except OSError:
            self._json(404, {"error": {"message": "not found", "type": "not_found"}})
            return
        if size > tool.MAX_IMAGE_BYTES:
            self._json(404, {"error": {"message": "not found", "type": "not_found"}})
            return
        try:
            body = target.read_bytes()
        except OSError:
            self._json(404, {"error": {"message": "not found", "type": "not_found"}})
            return
        if len(body) > tool.MAX_IMAGE_BYTES:
            # Ceinture et bretelles : le fichier a pu grandir entre stat et lecture.
            self._json(404, {"error": {"message": "not found", "type": "not_found"}})
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if mime == "image/svg+xml":
            # A vector file is a document: navigating to it on this loopback origin
            # would execute any embedded script. Force the download and forbid every
            # active capability; the bytes are still readable by a client fetch.
            safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(relative).name) or "artifact.svg"
            self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(body)

    def _html(self, status: int, markup: str) -> None:
        body = markup.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self._host_refused():
            self._drain_body()
            self._json(403, {"error": {"message": "host not allowed", "type": "forbidden"}})
            return
        path = self.path.rstrip("/")
        # `/tools/<name>` is the generic call surface for the catalogue: one route
        # per tool would make the API a second registry. `/tools/execute` keeps its
        # own handler because it predates the catalogue and carries a body shape
        # (code, timeout, mode) that is not a parameter object.
        generic_tool = (
            path.startswith("/tools/")
            and path.count("/") == 2
            and path != "/tools/execute"
        )
        if path not in POST_ROUTES and not generic_tool:
            self._json(404, {"error": {"message": "not found", "type": "not_found"}})
            return
        # Refuse before reading a byte of the body: a foreign page cannot spend
        # the operator's tokens, and a non-JSON POST is not a client we serve.
        if self._origin_refused():
            self._drain_body()
            self._json(403, {"error": {"message": "cross-origin POST refused",
                                       "type": "forbidden"}})
            return
        if not self._is_json():
            self._json(415, {"error": {"message": "Content-Type must be application/json",
                                       "type": "unsupported_media_type"}})
            return
        payload = self._body()
        if payload is None:
            return
        if path == "/route":
            self._plan(payload)
        elif path == "/machine/scan":
            from ..core import machine as models

            try:
                asked = payload.get("context_tokens")
                self._json(
                    200,
                    models.scan(
                        category=str(payload.get("category") or "chat"),
                        context_tokens=int(asked) if isinstance(asked, (int, float)) else None,
                    ),
                )
            except models.MachineError as exc:
                self._json(exc.status, {"error": {"message": str(exc), "type": "machine"}})
        elif path == "/models/pull":
            from ..core import machine as models

            try:
                started = models.start_pull(
                    entry_id=str(payload.get("entry_id") or ""),
                    accept=payload.get("accept") is True,
                )
            except models.MachineError as exc:
                self._json(exc.status, {"error": {"message": str(exc), "type": "pull"}})
                return
            self._json(202, started)
        elif path == "/rag/reindex":
            self._rag_reindex(payload)
        elif path == "/tools/execute":
            self._tools_execute(payload)
        elif path == "/tools/approvals":
            self._tools_approvals(payload)
        elif path == "/runs":
            self._runs(payload)
        elif path.startswith("/tools/"):
            self._tools_call(path.split("/", 2)[2], payload)
        elif path == "/shutdown":
            self._shutdown(payload)
        elif path == "/v1/chat/completions":
            self._openai(payload)
        else:
            self._anthropic(payload)

    def _rag_reindex(self, payload: dict[str, Any]) -> None:
        """Serve ``POST /rag/reindex``: ask the RAG service to reload its index.

        The name comes from the client's intent; the body says what happened.
        There is no index builder in this repository, so a reindex from scratch
        would have nothing to run - see ``uhb/services/rag/README.md``.
        """
        service = str(payload.get("service_url") or memory_routes.rag_service_url())
        try:
            result = memory_routes.rag_reload(service_url=service)
        except memory_routes.MemoryRouteError as exc:
            self._json(exc.status, {"error": {"message": str(exc), "type": "memory"}})
            return
        self._json(200, result)

    # -- tools ----------------------------------------------------------------

    def _shutdown_token(self) -> str:
        """The operator token, or nothing: no token means no button on the panel."""
        try:
            return shutdown_routes.resolve_token(create=True)
        except shutdown_routes.ShutdownError:
            return ""

    def _shutdown(self, payload: dict[str, Any]) -> None:
        """Serve ``POST /shutdown``: stop the stack, answer before the server dies.

        Three gates before anything moves. A **token** (``X-UHB-Token``, or
        ``token`` in the body) so a stray page or script cannot kill the stack;
        **``{"confirm": true}``** — exactly true, not truthy — so a fat finger in
        a UI cannot either; and the **target list**, checked against a closed set
        instead of silently ignoring a typo.

        ``dry_run`` stops after describing the plan. Otherwise the response is
        written and flushed first, and a background thread stops Docker and the
        local processes, then the socket this request arrived on — which is why
        the interface reads "stopping" and never a connection reset.
        """
        given = self.headers.get(shutdown_routes.TOKEN_HEADER) or payload.get("token")
        if not shutdown_routes.token_matches(given):
            self._json(401, {"error": {
                "message": "a shutdown token is required: send it in the "
                           f"{shutdown_routes.TOKEN_HEADER} header (the operator's copy "
                           f"is {shutdown_routes.token_path()})",
                "type": "unauthorized",
                "header": shutdown_routes.TOKEN_HEADER,
            }})
            return
        if payload.get("confirm") is not True:
            self._json(403, {"error": {
                "message": 'stopping every service needs {"confirm": true}: an explicit '
                           "confirmation, not a stray click",
                "type": "forbidden"}})
            return
        raw = payload.get("stop")
        if raw is None:
            targets: tuple[str, ...] = shutdown_routes.DEFAULT_TARGETS
        elif isinstance(raw, str) and raw.strip():
            targets = (raw.strip(),)
        elif isinstance(raw, list) and raw and all(isinstance(item, str) for item in raw):
            targets = tuple(item.strip() for item in raw)
        else:
            self._json(400, {"error": {
                "message": f"stop must be one of {', '.join(shutdown_routes.TARGETS)}, "
                           "or a list of them",
                "type": "invalid_request_error"}})
            return
        unknown = [name for name in targets if name not in shutdown_routes.TARGETS]
        if unknown:
            self._json(400, {"error": {
                "message": f"unknown target(s): {', '.join(unknown)}; expected "
                           f"{', '.join(shutdown_routes.TARGETS)}",
                "type": "invalid_request_error"}})
            return
        try:
            state = shutdown_routes.plan(targets=targets)
        except shutdown_routes.ShutdownError as exc:
            self._json(500, {"error": {"message": str(exc), "type": "shutdown"}})
            return
        if payload.get("dry_run"):
            self._json(200, {"dry_run": True, **state.to_dict()})
            return
        self._json(202, {"accepted": True, "plan": state.to_dict(), "self_stops_in_s": 0.5})
        self._stop_in_background(targets)

    def _stop_in_background(self, targets: tuple[str, ...]) -> None:
        """Stop the world from a thread, after the 202 has left the socket."""
        owner = self.owner

        def run() -> None:
            time.sleep(0.5)  # the client must receive its answer first
            try:
                report = shutdown_routes.shutdown(targets=targets)
            except Exception as exc:  # noqa: BLE001 - a failed stop is reported, never raised
                print(f"[uhb] shutdown failed: {type(exc).__name__}: {exc}", flush=True)
                return
            for step in report["steps"]:
                print(
                    f"[uhb] shutdown {step['target']}: {step['detail']}"
                    + ("" if step["ok"] else " (FAILED)"),
                    flush=True,
                )
            if "self" in targets and owner is not None:
                owner.shutdown()
                owner.server_close()

        threading.Thread(target=run, name="uhb-shutdown", daemon=True).start()

    # -- catalogue ------------------------------------------------------------

    def _tools_catalog(self, path: str) -> None:
        """Serve the tool catalogue: read-only, and it can never grant anything.

        ``GET /tools`` lists every tool, ``GET /tools/<name>`` details one. Both
        accept ``?mode=`` — the *default* is the mode this server serves, and an
        explicit value answers a what-if question without changing any permission:
        executing still goes through ``POST /tools/execute``, which re-checks the
        mode it was started with.
        """
        request_id = uuid4().hex[:12]
        query = parse_qs(urlparse(self.path).query)
        requested = (query.get("mode") or [""])[0].strip().lower()
        mode = requested or self.mode
        if mode:
            try:
                get_mode(mode)
            except UnknownMode as exc:
                self._json(404, {
                    "error": {"message": str(exc), "type": "unknown_mode",
                              "hint": "GET /modes lists the modes this build ships"},
                    "request_id": request_id,
                })
                return

        name = path.split("/", 2)[2] if path.startswith("/tools/") else ""
        try:
            payload = catalog.describe(name=name or None, mode=mode or None)
        except catalog.UnknownTool as exc:
            self._json(404, {
                "error": {"message": str(exc), "type": "not_found",
                          "hint": "GET /tools lists every name"},
                "request_id": request_id,
            })
            return

        payload["request_id"] = request_id
        self._json(200, payload)

    def _tools_call(self, name: str, payload: dict[str, Any]) -> None:
        """Call one catalogued tool by name: the mode first, then the tool.

        Same permission check as ``/tools/execute``, and it happens before the
        implementation is looked up: a tool the mode does not allow is refused even
        if it does not exist, so the answer cannot be used to enumerate.
        """
        request_id = uuid4().hex[:12]
        spec = catalog.get(name)
        if spec is None:
            known = ", ".join(sorted(spec.name for spec in catalog.specs()))
            self._json(404, {
                "error": {"message": f"unknown tool {name!r}; known: {known}",
                          "type": "not_found",
                          "hint": "GET /tools lists every name"},
                "request_id": request_id,
            })
            return
        try:
            get_mode(self.mode).check_tool(name)
        except (ModeViolation, ModeRequired, UnknownMode) as exc:
            self._refuse_tool(403, str(exc), {
                "error": {"message": str(exc), "type": "forbidden"},
                "request_id": request_id,
            })
            return
        if name in DESKTOP_TOOLS and not self._require_operator():
            return
        function = TOOL_CALLS.get(name)
        if function is None:
            self._json(500, {
                "error": {"message": f"tool {name!r} is catalogued but not wired",
                          "type": "configuration",
                          "hint": "a catalogue entry without an implementation is a bug"},
                "request_id": request_id,
            })
            return
        if name in DESKTOP_TOOLS:
            if payload.get("target_path") is not None:
                self._json(400, {
                    "error": {"message": "target_path is not supported for desktop tools",
                              "type": "invalid_request_error",
                              "code": "invalid_request"},
                    "request_id": request_id,
                })
                return
            try:
                kwargs = _canonicalize_tool_params(name, payload)
            except ValueError as exc:
                self._json(400, {
                    "error": {"message": f"bad arguments: {exc}",
                              "type": "invalid_request_error"},
                    "request_id": request_id,
                })
                return
            try:
                check = consume_approval(
                    str(payload.get("approval_id") or ""), name, kwargs,
                    cwd=os.getcwd(), mode=self.mode,
                )
            except ApprovalCheckFailed as exc:
                print(
                    f"[uhb] approval verifier failed ({exc}) [mode={self.mode}] policy={POLICY_VERSION}",
                    flush=True,
                )
                reason = ("the approval could not be verified: nothing was executed "
                          "(approval_check_failed); ask for the approval again")
                self._refuse_tool(500, reason, {
                    "error": {"message": reason, "type": "server_error",
                              "code": "approval_check_failed", "tool": name},
                    "request_id": request_id,
                })
                return
            if not check.ok:
                if check.reason == "params_mismatch":
                    reason = ("this approval was given for another action: an approval "
                              "covers one action, not one tool — ask for it again")
                    self._refuse_tool(409, reason, {
                        "error": {"message": reason, "type": "forbidden",
                                  "code": "canonical_payload_drift", "tool": name},
                        "request_id": request_id,
                    })
                    return
                if check.reason == "target_state_changed":
                    reason = ("this approval was invalidated because the state it covered "
                              "changed: ask for a new approval")
                    self._refuse_tool(409, reason, {
                        "error": {"message": reason, "type": "forbidden",
                                  "code": "target_state_changed", "tool": name},
                        "request_id": request_id,
                    })
                    return
                reason = (f"{name} needs an approval: POST /tools/approvals first, "
                          "then send its approval_id with the same parameters "
                          "(single use, 120 s)")
                self._refuse_tool(403, reason, {
                    "error": {"message": reason, "type": "forbidden",
                              "code": "approval_required", "tool": name,
                              "reason": check.reason},
                    "request_id": request_id,
                })
                return
        else:
            kwargs = {key: value for key, value in payload.items()
                      if key in spec.parameters.get("properties", {})}
        try:
            if name in DESKTOP_TOOLS:
                with _DESKTOP_EXEC_LOCK:
                    result = function(**kwargs)
            else:
                result = function(**kwargs)
        except TypeError as exc:
            self._json(400, {
                "error": {"message": f"bad arguments: {exc}", "type": "invalid_request_error"},
                "request_id": request_id,
            })
            return
        except Exception as exc:  # noqa: BLE001 - an unwired tool never takes the server down
            self._json(500, {
                "error": {"message": f"{type(exc).__name__}: {exc}", "type": "tool_error"},
                "request_id": request_id,
            })
            return
        result["request_id"] = request_id
        if result.get("ok"):
            self._json(200, result)
            return
        code = str((result.get("reason") or {}).get("code") or "")
        self._json(TOOL_REFUSAL_STATUS.get(code, 400), result)

    # -- tools ----------------------------------------------------------------

    def _refuse_tool(self, status: int, reason: str, payload: dict[str, Any]) -> None:
        """Answer a refusal, and journal it: a 403 nobody logged is a bug nobody sees.

        Only the reason, the server's mode and the policy version are written - never
        the code, never a secret. The reason is the message the client already receives,
        so the log and the answer cannot drift apart.
        """
        print(
            f"[uhb] tools/execute refused ({status}): {reason} "
            f"[mode={self.mode}] policy={POLICY_VERSION}",
            flush=True,
        )
        self._json(status, payload)

    def _require_operator(self) -> bool:
        """Fail-closed gate for code execution and desktop tools; False = already answered.

        Placed before anything is minted or executed, so a refusal cannot leave a nonce
        behind, and logged by code only — never with the header's value.
        """
        check = check_operator(self.headers.get(OPERATOR_TOKEN_HEADER))
        if check.ok:
            return True
        print(f"[uhb] operator secret refused ({check.code}) [mode={self.mode}]", flush=True)
        self._json(check.status, {"error": {
            "message": check.message,
            "type": "forbidden",
            "code": check.code,
            "header": OPERATOR_TOKEN_HEADER,
        }})
        return False

    def _tools_approvals(self, payload: dict[str, Any]) -> None:
        """Serve ``POST /tools/approvals``: mint the nonce a run must carry.

        The interface asks for this only after the operator clicked. It is not a
        permission on its own — the mode still decides, and the nonce is consumed by
        the run it authorises — but without it ``/tools/execute`` refuses, so a
        client that skips the interface cannot execute anything.
        """
        if not self._require_operator():
            return
        tool = str(payload.get("tool") or "execute_code").strip() or "execute_code"
        if tool != "execute_code" and tool not in DESKTOP_TOOLS:
            self._json(400, {"error": {
                "message": "only execute_code and desktop_* need an approval",
                "type": "invalid_request_error"}})
            return
        params = payload.get("params")
        if params is not None and not isinstance(params, dict):
            self._json(400, {"error": {"message": "params must be an object",
                                       "type": "invalid_request_error"}})
            return
        target_path = payload.get("target_path")
        if tool in DESKTOP_TOOLS:
            if target_path is not None:
                self._json(400, {"error": {
                    "message": "target_path is not supported for desktop tools",
                    "type": "invalid_request_error",
                    "code": "invalid_request"}})
                return
            try:
                params = _canonicalize_tool_params(tool, params)
            except ValueError as exc:
                self._json(400, {"error": {"message": f"bad arguments: {exc}",
                                           "type": "invalid_request_error"}})
                return
        if target_path is not None and not isinstance(target_path, str):
            # Une cible mal typée est refusée, jamais ignorée : ignorer `target_path`
            # silencieusement reviendrait à m'intéresser sans vérifier.
            self._json(400, {"error": {"message": "target_path must be a string",
                                       "type": "invalid_request_error"}})
            return
        if target_path is not None and not os.path.isabs(target_path):
            # F2 : le mint résout le relatif contre le cwd du serveur, l'exécution tourne
            # dans le dossier du run. Deux résolutions pour une même écriture, donc refus.
            self._json(400, {"error": {"message": "target_path must be an absolute path",
                                       "type": "invalid_request_error"}})
            return
        # L'empreinte est calculée ici, avec le répertoire et le mode qui serviront à
        # l'exécution : un nonce minté dans un autre contexte ne vaudra rien là-bas.
        try:
            approval = issue_approval(
                tool, params, cwd=os.getcwd(), mode=self.mode, target_path=target_path
            )
        except ApprovalRefused as exc:
            # Un refus du mint est un refus : statut et code viennent de l'exception,
            # jamais d'une devinette du gestionnaire. Le détail (chemin, état) reste au
            # journal, le message au client n'en porte rien.
            print(
                f"[uhb] approvals refused ({exc.status} {exc.code}) "
                f"[mode={self.mode}] policy={POLICY_VERSION}",
                flush=True,
            )
            self._json(exc.status, {"error": {"message": exc.message,
                                              "type": "forbidden" if exc.status != 400 else "invalid_request_error",
                                              "code": exc.code,
                                              "tool": tool}})
            return
        except ApprovalCheckFailed as exc:
            # E1b : le vérificateur a échoué au mint. Aucun nonce n'est créé, et le
            # client reçoit un refus typé au lieu d'une connexion coupée.
            print(
                f"[uhb] approval verifier failed at mint ({exc}) "
                f"[mode={self.mode}] policy={POLICY_VERSION}",
                flush=True,
            )
            reason = ("the approval could not be issued: the verifier failed and no "
                      "nonce was created (approval_check_failed)")
            self._json(500, {"error": {"message": reason, "type": "server_error",
                                       "code": "approval_check_failed",
                                       "tool": tool}})
            return
        self._json(200, approval)

    def _runs(self, payload: dict[str, Any]) -> None:
        """Serve ``POST /runs``: close a run, sweep the leftovers, restore a kept one.

        The retention *policy* lives in ``uhb.runs``, not here and certainly not in the
        interface: UH only sends the gesture (``close`` at the end of a turn) and shows
        what came back. ``prune`` is a dry run unless the body says ``apply: true`` -
        a route that deletes directories must not do it by default.
        """
        from .. import runs as lifecycle

        action = str(payload.get("action") or "").strip().lower()
        try:
            if action == "close":
                record = lifecycle.close(
                    str(payload.get("run") or ""),
                    keep=None if payload.get("keep") is None else bool(payload.get("keep")),
                    summary=str(payload.get("summary") or ""),
                )
                self._json(200, record)
                return
            if action == "prune":
                report = lifecycle.prune(
                    dry_run=not bool(payload.get("apply")),
                    older_than=None if payload.get("older_than") is None else float(payload["older_than"]),
                )
                self._json(200, report)
                return
            if action == "restore":
                path = lifecycle.restore(str(payload.get("revision") or ""))
                self._json(200, {"restored": str(path)})
                return
            if action == "history":
                self._json(200, {"runs": lifecycle.history(limit=int(payload.get("limit") or 20))})
                return
        except lifecycle.RunsError as exc:
            # A refusal is not a server error: the request was understood and denied.
            self._json(409, {"error": {"message": str(exc), "type": "runs_error"}})
            return
        except (TypeError, ValueError) as exc:
            self._json(400, {"error": {"message": f"invalid payload: {exc}",
                                       "type": "invalid_request_error"}})
            return
        self._json(400, {"error": {"message": "action must be close, prune, restore or history",
                                   "type": "invalid_request_error"}})

    def _tools_execute(self, payload: dict[str, Any]) -> None:
        """Serve ``POST /tools/execute``: run a snippet as the server's own mode.

        Three refusals matter here. The mode is the one the server was started
        with: a body naming another mode gets 403, because otherwise
        ``uhb run --mode chat`` would hand execution to any client that asked for
        ``"mode": "dev"`` and the envelope would mean nothing. A mode whose
        ``tools`` list has no ``execute_code`` (chat, review, observe) gets 403
        from the tool itself, before a byte is written. And the call must carry an
        approval nonce UHB minted and has not consumed yet: that is the check the
        interface cannot skip for us, since a body claiming ``approved: true``
        proves nothing.

        Before all three: the operator's secret (P0-3A). It answers *who may ask*, which
        is a different question from *what may run* — and a process that cannot hold the
        secret cannot mint itself a nonce either.
        """
        if not self._require_operator():
            return
        code = payload.get("code")
        if not isinstance(code, str) or not code.strip():
            self._json(400, {"error": {"message": "code must be a non-empty string",
                                       "type": "invalid_request_error"}})
            return
        requested = str(payload.get("mode") or "").strip()
        if requested and requested != self.mode:
            reason = (f"this server serves mode {self.mode!r}; restart it with "
                      f"--mode {requested} to execute on its behalf")
            self._refuse_tool(403, reason, {"error": {"message": reason, "type": "forbidden"}})
            return
        target_path = payload.get("target_path")
        if target_path is not None and not isinstance(target_path, str):
            self._json(400, {"error": {"message": "target_path must be a string",
                                       "type": "invalid_request_error"}})
            return
        if target_path is not None and not os.path.isabs(target_path):
            self._json(400, {"error": {"message": "target_path must be an absolute path",
                                       "type": "invalid_request_error"}})
            return
        try:
            check = consume_approval(
                str(payload.get("approval_id") or ""),
                "execute_code",
                # Le corps EXÉCUTÉ, et lui seul : `timeout` et `include_base64` sont
                # l'enveloppe, pas l'action (T7).
                {"code": code},
                cwd=os.getcwd(),
                mode=self.mode,
                target_path=target_path,
            )
        except ApprovalCheckFailed as exc:
            # E1b : le nonce est déjà consommé (pop avant le calcul), donc un réessai ne
            # peut pas contourner ce refus. Le détail reste dans le journal.
            print(
                f"[uhb] approval verifier failed ({exc}) [mode={self.mode}] policy={POLICY_VERSION}",
                flush=True,
            )
            reason = ("the approval could not be verified: nothing was executed "
                      "(approval_check_failed); ask for the approval again")
            self._refuse_tool(500, reason, {
                "error": {"message": reason, "type": "server_error",
                          "code": "approval_check_failed", "tool": "execute_code"}})
            return
        if not check.ok:
            # Les deux branches G54 passent AVANT le repli générique : sans elles, un écart
            # de cible sortirait en 403 « aucune approbation envoyée », ce qui est faux et
            # enverrait le modèle redemander au lieu de refaire un plan (spec §5).
            if check.reason == "target_state_changed":
                print(
                    f"[uhb] tools/execute refused (409 target_state_changed "
                    f"detail={check.detail}) [mode={self.mode}] policy={POLICY_VERSION}",
                    flush=True,
                )
                reason = ("this approval was given for a target that has changed since: "
                          "plan the action again, then ask for a new approval")
                self._refuse_tool(
                    409,
                    reason,
                    {"error": {"message": reason, "type": "forbidden",
                               "code": "target_state_changed", "tool": "execute_code"}},
                )
                return
            if check.reason == "target_unreadable":
                reason = ("the target of this action could not be read coherently: nothing "
                          "was executed — check that the file is stable, then ask again")
                self._refuse_tool(
                    409,
                    reason,
                    {"error": {"message": reason, "type": "forbidden",
                               "code": "target_unreadable", "tool": "execute_code"}},
                )
                return
            if check.reason == "params_mismatch":
                reason = ("this approval was given for another snippet: an approval "
                          "covers one action, not one tool — ask for it again")
                # G54 : le code filaire devient `canonical_payload_drift` (payload qui a
                # dérivé, ré-approbable sans nouveau plan). UH connaît les deux, il est
                # livré avant ce lot.
                self._refuse_tool(
                    409,
                    reason,
                    {"error": {"message": reason, "type": "forbidden",
                               "code": "canonical_payload_drift", "tool": "execute_code"}},
                )
                return
            reason = ("execute_code needs an approval: POST /tools/approvals first, "
                      "then send its approval_id with the code (single use, 120 s)")
            self._refuse_tool(
                403,
                reason,
                {"error": {"message": reason, "type": "forbidden",
                           "code": "approval_required", "tool": "execute_code"}},
            )
            return
        try:
            timeout = float(payload.get("timeout") or TOOL_DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            self._json(400, {"error": {"message": "timeout must be a number",
                                       "type": "invalid_request_error"}})
            return
        include_base64 = bool(payload.get("include_base64") or payload.get("base64"))
        try:
            result = execute_code(
                code,
                mode=self.mode or None,
                timeout=timeout,
                include_base64=include_base64,
            )
        except (ModeRequired, ModeViolation, UnknownMode) as exc:
            self._refuse_tool(403, str(exc), {"error": {"message": str(exc), "type": "forbidden"}})
            return
        except CodeExecutionError as exc:
            self._refuse_tool(
                400, str(exc), {"error": {"message": str(exc), "type": "invalid_request_error"}}
            )
            return
        answer = result.to_dict()
        expectation = payload.get("expect")
        if isinstance(expectation, dict) and expectation:
            # `run_dir` is in the answer either way: it is where the effect had to
            # happen, and the caller may legitimately want to look at it.
            answer.update(_post_state(answer, expectation))
        self._json(200, answer)

    # -- planning -------------------------------------------------------------

    def _plan(self, payload: dict[str, Any]) -> None:
        """Serve ``POST /route``: the plan, without running the turn.

        No adapter, no network, no token: ``route()`` classifies the prompt and
        reads the local catalog. The body is ``{"prompt": "...", "mode": "...",
        "complexity": "..."}``; the mode falls back to the envelope this instance
        serves (a server started with ``--mode chat`` plans for chat), and a
        forced complexity skips classification. The response is
        ``RouteDecision.to_dict()`` - complexity, score, signals, the ordered
        chain and the reason - so a caller can show what would be spent before
        spending it.
        """
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            self._json(400, {"error": {"message": "prompt must be a non-empty string",
                                       "type": "invalid_request_error"}})
            return
        forced = str(payload.get("complexity") or "").strip()
        if forced and forced not in COMPLEXITIES:
            self._json(400, {"error": {
                "message": f"unknown complexity {forced!r}; expected one of "
                           f"{', '.join(COMPLEXITIES)}",
                "type": "invalid_request_error"}})
            return
        mode_name = str(payload.get("mode") or self.mode or "").strip()
        try:
            decision = route(prompt, mode_name, complexity=forced or None)
        except UnknownMode as exc:  # the caller named a mode that does not exist
            self._json(400, {"error": {"message": str(exc), "type": "invalid_request_error"}})
            return
        except UnroutableRequest as exc:  # well-formed, but no model may serve it
            self._json(409, {"error": {"message": str(exc), "type": "unroutable"}})
            return
        except (InvalidCatalog, ModesError) as exc:  # the installation, not the caller
            self._json(500, {"error": {"message": f"mode catalog is not usable: {exc}",
                                       "type": "configuration_error"}})
            return
        self._json(200, decision.to_dict())

    # -- providers ------------------------------------------------------------

    def _target(self, payload: dict[str, Any], prompt: str) -> tuple[str, str] | None:
        """``(model_ref, mode_name)``; sends a 400 and returns None on a bad mode.

        An explicit ``model`` in the payload wins. Otherwise the mode decides,
        through the router — the caller never names a model the policy did not
        choose.
        """
        mode_name = str(payload.get("mode") or "").strip()
        model = str(payload.get("model") or "")
        if not mode_name:
            return model, ""
        try:
            spec = get_mode(mode_name)
        except UnknownMode as exc:
            self._json(400, {"error": {"message": str(exc), "type": "invalid_request_error"}})
            return None
        return select_model(prompt, spec, model), mode_name

    def _openai(self, payload: dict[str, Any]) -> None:
        prompt = _last_user_text(payload.get("messages", []))
        target = self._target(payload, prompt)
        if target is None:
            return
        model, mode_name = target
        if payload.get("stream"):
            self._sse_headers()
            for event in _run_turn(self.adapter, prompt, model, self.workspace, mode_name):
                if event.type == "done":
                    self.wfile.write(b"data: [DONE]\n\n")
                    continue
                chunk = {"id": "uhb-" + str(int(time.time())), "object": "chat.completion.chunk",
                         "model": model, "choices": [{"index": 0, "delta": {"content": event.content},
                                                      "finish_reason": None}]}
                self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
            self.wfile.flush()
            return
        events = _run_turn(self.adapter, prompt, model, self.workspace, mode_name)
        text = "".join(e.content for e in events if e.type == "token")
        self._json(200, {
            "id": "uhb-" + str(int(time.time())), "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })

    def _anthropic(self, payload: dict[str, Any]) -> None:
        prompt = _last_user_text(payload.get("messages", []))
        target = self._target(payload, prompt)
        if target is None:
            return
        model, mode_name = target
        if payload.get("stream"):
            self._sse_headers()
            self.wfile.write(b"event: message_start\ndata: " + json.dumps(
                {"type": "message_start", "message": {"id": "uhb", "role": "assistant",
                                                      "content": [], "model": model}}).encode() + b"\n\n")
            for event in _run_turn(self.adapter, prompt, model, self.workspace, mode_name):
                if event.type != "token" or not event.content:
                    continue
                delta = {"type": "content_block_delta", "index": 0,
                         "delta": {"type": "text_delta", "text": event.content}}
                self.wfile.write(b"event: content_block_delta\ndata: " + json.dumps(delta).encode() + b"\n\n")
            self.wfile.write(b"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
            self.wfile.flush()
            return
        events = _run_turn(self.adapter, prompt, model, self.workspace, mode_name)
        text = "".join(e.content for e in events if e.type == "token")
        self._json(200, {"id": "uhb", "type": "message", "role": "assistant", "model": model,
                         "content": [{"type": "text", "text": text}],
                         "stop_reason": "end_turn", "usage": {"input_tokens": 0, "output_tokens": 0}})

    # -- plumbing -------------------------------------------------------------

    def _body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"error": {"message": "invalid JSON body", "type": "invalid_request"}})
            return None

    def _origin_refused(self) -> bool:
        """A POST from a foreign page is refused; no Origin header means a client.

        Browsers send ``Origin`` on every cross-origin POST, including the
        ``text/plain`` simple requests that skip the preflight. An opaque
        ``null`` origin — sandboxed iframe, page opened from disk — is a page
        like any other for a state-changing request: refused. curl, a harness
        and an SDK send no Origin header at all — they are the intended callers.
        """
        origin = self.headers.get("Origin", "")
        if not origin:
            return False
        if origin == "null":
            return True
        return not LOOPBACK_ORIGIN.match(origin)

    def _host_refused(self) -> bool:
        """Refuse a ``Host`` that does not name the loopback interface.

        The server binds loopback only; DNS rebinding makes a foreign name reach
        this port, and ``/status``, ``/runs`` and ``/machine/profile`` must not
        answer it. A missing Host is refused too: HTTP/1.1 requires it and every
        loopback client (curl, http.client, a browser) sends one.
        """
        return not LOOPBACK_HOST.match(self.headers.get("Host", "").strip())

    def _drain_body(self) -> None:
        """Lit le corps déclaré avant de fermer sur un refus précoce.

        Répondre puis fermer avec un corps non lu envoie un RST : sur Windows, le
        client voit « connexion abandonnée » au lieu du 403. Borné pour qu'un corps
        démesuré n'immobilise pas le fil du serveur.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return
        if 0 < length <= 1_048_576:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _is_json(self) -> bool:
        """``application/json`` optionally followed by parameters; nothing else."""
        media = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        return media == "application/json"

    def _cors_origin(self) -> str:
        """Echo the Origin only when it is local. Never `*`: `/status` is readable
        by any page the user happens to have open, and it names their providers."""
        origin = self.headers.get("Origin", "")
        if origin == "null" or LOOPBACK_ORIGIN.match(origin):
            return origin
        return ""

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        """Preflight for the embedded widget, still local-only.

        ``POST`` and the shutdown token header are allowed because an interface on
        another loopback port (the common case) has to preflight before it can ask
        ``/shutdown``: without them the browser blocks the request and the UI would
        report a network failure for a route that is fine. What authorises the stop
        is the token, not this answer — a foreign origin gets no CORS header at all.
        """
        if self._host_refused():
            self._json(403, {"error": {"message": "host not allowed", "type": "forbidden"}})
            return
        self.send_response(204)
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "accept, content-type, x-uhb-token")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Vary", "Origin")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _sse_headers(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

    def log_message(self, fmt: str, *args: Any) -> None:  # never log headers or bodies
        return None


def make_server(port: int = DEFAULT_PORT, host: str = DEFAULT_HOST) -> ThreadingHTTPServer:
    # One handler subclass per server: `owner` must point at *this* instance, and a
    # shared class attribute would make every server in a process point at the last
    # one created — the test suite builds several.
    handler = type("BoundHandler", (Handler,), {"owner": None})
    server = ThreadingHTTPServer((host, port), handler)
    setattr(handler, "owner", server)
    return server


def serve(port: int = DEFAULT_PORT, host: str = DEFAULT_HOST) -> None:
    server = make_server(port, host)
    print(f"uhb server on http://{host}:{port} (loopback by default)")
    if not operator_secret():
        # At startup, not at the first refusal: fail-closed is only fair if the way out
        # is printed before it bites.
        print("[uhb] execute_code and desktop tools will refuse every call until the operator secret exists.")
        print(operator_token_hint(), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    serve()

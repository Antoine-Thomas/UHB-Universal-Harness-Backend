"""Write gate — the permission layer, applied before anything reaches the disk.

Every HUB write goes through :func:`commit`: it checks *all* planned paths
against the mode first, then writes. A denial therefore leaves the tree exactly
as it was — no half-compiled wiki, no catalogue pointing at a page that was
never written.

    from uhb.hub.guard import commit
    from uhb.hub.modes import get_mode

    commit(get_mode("review"), [(path, text)])   # raises ModeViolation, writes nothing
    commit(get_mode("dev"), [(path, text)], project=repo_root)

``mode`` is mandatory. There is no "no envelope" path: a write that cannot name
the mode it acts for is a hole, so it raises :class:`ModeRequired` before touching
anything. Callers that genuinely want a looser policy write their own profile —
one JSON file, validated like every other.

A batch is staged, then swapped, and a failure after the gate ends in a *decided*
state: either every file is back to its previous content, or
:class:`WriteBatchError` names the ones that still hold the new text. Nothing here
says "probably partial".

Ce que cette garantie n'est pas : une atomicité du système de fichiers. C'est une
**restauration applicative** — si le processus ou la machine s'arrête entre deux
remplacements, l'état intermédiaire reste sur disque et aucun journal ne le rejoue.
Pour un wiki, la prochaine ingestion repart de la source ; pour une écriture qu'on ne
peut pas rejouer, il faut une transaction côté base, pas cette porte.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from .modes import ModeRequired, ModeSpec, ModeViolation, get_mode


@dataclass(frozen=True, slots=True)
class PlannedWrite:
    """One write that has passed the gate: the path, the bytes, the relative form."""

    path: Path
    text: str
    relative: str


def _spec(mode: ModeSpec | str | None) -> ModeSpec:
    """Resolve the envelope, or refuse: a write path without a mode is a hole."""
    if mode is None:
        raise ModeRequired(
            "this write path needs a mode: pass one (get_mode('dev'), get_mode('review'), "
            "or a profile of your own) — an implicit envelope is not a permission"
        )
    return get_mode(mode) if isinstance(mode, str) else mode


def check(
    mode: ModeSpec | str,
    path: str | Path,
    *,
    project: str | Path | None = None,
) -> str:
    """Return the workspace-relative path, or raise :class:`ModeViolation`.

    Pure: nothing is created, nothing is opened. ``project`` is the tree the
    mode's globs are written against — not necessarily the wiki root, since a
    wiki usually lives inside a larger repository.
    """
    return _spec(mode).check_write(str(path), workspace=project)


def preflight(
    mode: ModeSpec | str,
    items: Sequence[tuple[str | Path, str]],
    *,
    project: str | Path | None = None,
) -> list[PlannedWrite]:
    """Check every planned write. Raises on the first denial, writes nothing."""
    spec = _spec(mode)
    planned: list[PlannedWrite] = []
    for path, text in items:
        planned.append(
            PlannedWrite(
                path=Path(path),
                text=text,
                relative=check(spec, path, project=project),
            )
        )
    return planned


def commit(
    mode: ModeSpec | str,
    items: Iterable[tuple[str | Path, str]],
    *,
    project: str | Path | None = None,
) -> list[str]:
    """Gate the whole batch, then write it as one unit. Returns the relative paths written.

    Deux temps : tout est mis en attente (`.uhb-tmp`), puis remplacé fichier par fichier.
    Une panne pendant la mise en attente ne touche à rien ; une panne pendant le
    remplacement restaure ce qui avait déjà bougé. Le cas où la restauration échoue
    elle-même est celui qui compte : l'erreur nomme alors les fichiers qui portent le
    nouveau texte, parce qu'un appelant qui ignore lesquels ne peut rien décider.
    """
    planned = preflight(mode, list(items), project=project)
    if not planned:
        return []
    _write_batch(planned)
    return [item.relative for item in planned]


#: Suffixe des fichiers en attente. Distinct de `.tmp` pour ne pas se confondre avec
#: un temporaire laissé par un autre outil.
STAGING_SUFFIX = ".uhb-tmp"


class WriteBatchError(RuntimeError):
    """A batch failed after the gate; ``restored`` and ``left_on_disk`` say where it stands.

    Les deux listes sont des chemins relatifs au projet, les mêmes que ceux rendus par
    :func:`commit`. ``left_on_disk`` vide veut dire « tout est revenu en place ».
    """

    def __init__(
        self,
        reason: str,
        *,
        restored: Sequence[str] = (),
        left_on_disk: Sequence[str] = (),
    ) -> None:
        self.restored = tuple(restored)
        self.left_on_disk = tuple(left_on_disk)
        parts: list[str] = []
        if self.restored:
            parts.append(f"{len(self.restored)} restored: " + ", ".join(self.restored))
        if self.left_on_disk:
            parts.append(
                f"{len(self.left_on_disk)} still holding the new content: "
                + ", ".join(self.left_on_disk)
            )
        suffix = f" ({'; '.join(parts)})" if parts else ""
        super().__init__(f"{reason}{suffix}")


def _stage(item: PlannedWrite) -> Path:
    """Write ``item`` beside its target, durably: the target is still untouched.

    Un échec ici supprime son propre temporaire : sinon une panne de `fsync` laisserait
    un `.uhb-tmp` derrière elle, et le nettoyage de `_write_batch` ne le verrait pas —
    l'item n'a pas encore rejoint la liste des fichiers mis en attente.
    """
    item.path.parent.mkdir(parents=True, exist_ok=True)
    tmp = item.path.with_name(item.path.name + STAGING_SUFFIX)
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(item.text)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _roll_back(
    backups: Sequence[tuple[PlannedWrite, bytes | None]], swapped: Sequence[PlannedWrite]
) -> tuple[list[str], list[str]]:
    """Put back what was already replaced. Best effort, fully reported, never silent.

    Le contenu retenu pour un chemin est le **premier** lu, pas le dernier : un lot qui
    nomme deux fois le même fichier enregistre deux sauvegardes (l'originale, puis le
    texte déjà écrit par le premier remplacement), et restaurer la seconde rendrait
    « restauré » un fichier qui porte en fait le nouveau contenu. Chaque chemin n'est
    donc restauré qu'une fois, avec son contenu d'origine.
    """
    previous: dict[Path, bytes | None] = {}
    for item, content in backups:
        previous.setdefault(item.path, content)
    restored: list[str] = []
    left_on_disk: list[str] = []
    seen: set[Path] = set()
    for item in reversed(list(swapped)):
        if item.path in seen:
            continue
        seen.add(item.path)
        try:
            if previous.get(item.path) is None:
                item.path.unlink(missing_ok=True)
            else:
                tmp = item.path.with_name(item.path.name + STAGING_SUFFIX)
                tmp.write_bytes(previous[item.path] or b"")
                os.replace(tmp, item.path)
            restored.append(item.relative)
        except OSError:
            left_on_disk.append(item.relative)
    return restored, left_on_disk


def _write_batch(planned: Sequence[PlannedWrite]) -> None:
    """Stage everything, then swap; on any IO failure, restore and report."""
    staged: list[tuple[PlannedWrite, Path]] = []
    try:
        for item in planned:
            staged.append((item, _stage(item)))
    except OSError as exc:
        for _item, tmp in staged:
            tmp.unlink(missing_ok=True)
        raise WriteBatchError(
            f"nothing was written: staging file {len(staged) + 1} of {len(planned)} "
            f"failed ({exc})"
        ) from exc

    backups: list[tuple[PlannedWrite, bytes | None]] = []
    swapped: list[PlannedWrite] = []
    try:
        for item, tmp in staged:
            # Lu avant de remplacer : sans l'ancien contenu, aucune restauration n'est
            # possible, et une lecture qui échoue ici laisse encore la cible intacte.
            backups.append((item, item.path.read_bytes() if item.path.exists() else None))
            os.replace(tmp, item.path)
            swapped.append(item)
    except OSError as exc:
        restored, left_on_disk = _roll_back(backups, swapped)
        for _item, tmp in staged:
            tmp.unlink(missing_ok=True)
        raise WriteBatchError(
            f"the batch failed on file {len(swapped) + 1} of {len(planned)} ({exc})",
            restored=restored,
            left_on_disk=left_on_disk,
        ) from exc


def write(
    mode: ModeSpec | str,
    path: str | Path,
    text: str,
    *,
    project: str | Path | None = None,
) -> str:
    """Gate then write a single file. The convenience form of :func:`commit`."""
    return commit(mode, [(path, text)], project=project)[0]

"""The eight pivot functions, as a typing surface (SPEC.md §2).

Implementation note: ``execute_task`` is declared as a regular ``def`` returning
an ``AsyncIterable``, not as ``async def``. Declaring it ``async`` would force
every caller to await twice — once for the call, once for the iteration — and
would make cancellation arrive one generator frame late.
"""

from __future__ import annotations

from collections.abc import AsyncIterable
from typing import Any, Protocol, runtime_checkable

from .types import (
    CancelResult,
    HealthStatus,
    MemorySyncResult,
    ModelRef,
    ProviderDescriptor,
    SkillDescriptor,
    StreamEvent,
    TaskContext,
)

#: La version de la politique d'approbation, et sa seule source.
#:
#: Elle monte quand le *sens* d'une approbation change : un champ de plus dans
#: l'empreinte, une règle de politique modifiée. Deux pairs de versions différentes
#: calculent alors des empreintes différentes au lieu de s'accorder silencieusement sur
#: la lecture la plus faible. Elle vit ici, dans le contrat, parce que c'est la seule
#: chose que UH et UHB partagent : un second numéro dans `server.py` pourrait annoncer
#: `1` en appliquant autre chose.
APPROVAL_POLICY = 1

#: P2-9 — le contrat *de fil* entre UH et UHB, publié dans `GET /status`.
#: Majeure = forme des réponses (une différence n'est pas négociable, UH refuse
#: d'appeler les outils) ; mineure = champs ajoutés seulement.
WIRE: dict[str, Any] = {"name": "uh-uhb", "version": 1, "minor": 0}

FUNCTIONS: tuple[str, ...] = (
    "execute_task",
    "sync_memory",
    "load_skill",
    "route_model",
    "stream",
    "cancel",
    "health",
    "resolve_provider",
)


@runtime_checkable
class UHBContract(Protocol):
    """What a backend must implement to be usable from a control plane."""

    def execute_task(
        self, prompt: str, context: TaskContext
    ) -> AsyncIterable[StreamEvent]:
        """Run one turn; the first event is ``start``-equivalent, the last `done`."""
        ...

    async def sync_memory(self, level: str, content: str) -> MemorySyncResult:
        """Write memory at workspace / project / topic level, idempotently."""
        ...

    async def load_skill(self, skill_id: str) -> SkillDescriptor:
        """Return a skill descriptor; synchronous content, no network."""
        ...

    async def route_model(self, intent: dict) -> ModelRef:
        """Pick a model from an intent, deterministically."""
        ...

    def stream(self, output: StreamEvent) -> None:
        """Push one event to the consumer. Never blocks, never reorders."""
        ...

    async def cancel(self, task_id: str) -> CancelResult:
        """Ask a task to stop, cooperatively and idempotently."""
        ...

    async def health(self) -> HealthStatus:
        """Report status without spending tokens."""
        ...

    def resolve_provider(self, model_ref: str) -> ProviderDescriptor:
        """Turn ``provider/model`` into protocol, base URL, env name, model id."""
        ...

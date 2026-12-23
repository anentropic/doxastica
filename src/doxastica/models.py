"""
Frozen value types for the core's closed taxonomy.

The field sets are closed on purpose: they are the boundary between the core and the
applications built on it. ``value`` is ``Any`` (opaque and JSON-encoded; the core never
inspects it) and ``source_event_id`` is a caller-supplied, non-unique handle.

- ``BeliefFilter`` is a closed typed filter over four core-owned fields; there is no free
  query string to inject into.
- ``ImpactResult`` carries ``frontier`` and ``truncated``, so a bounded cascade can't
  silently under-report.
- Belief states are finite, explicit values: no deductive closure or inference.
- ``Status`` is exactly ``{active, retracted}`` and ``EdgeType`` exactly three generic edge
  types. Application concepts (narrative, temporal, epistemic) belong to the layer above.
"""

from enum import Enum, StrEnum
from functools import total_ordering
from typing import TYPE_CHECKING, Any
from uuid import UUID  # noqa: TC003  (pydantic resolves field annotations at runtime)

from pydantic import BaseModel, ConfigDict

# The reserved world-scope id: the one id for which ``get_or_create_scope`` returns
# ``Scope(is_world=True)``. Dunder-wrapped so it can't collide with a caller's scope named "world".
WORLD_SCOPE_ID: str = "__world__"


class Status(StrEnum):
    """
    Belief-state status: exactly ``active`` and ``retracted``.

    Richer statuses (``invalidated``, ``under_revision``) carry application meaning the core
    doesn't model, so they belong to the layer above.
    """

    active = "active"
    retracted = "retracted"


class EdgeType(StrEnum):
    """
    The three generic edge types ``MemoryCore.add_edge`` accepts.

    The core's structural ``HAS_REVISION`` edge is not a member, so a caller can't lay one.
    """

    SUPERSEDES = "SUPERSEDES"
    DEPENDS_ON = "DEPENDS_ON"
    DERIVED_FROM = "DERIVED_FROM"


@total_ordering
class Stance(Enum):
    """
    How firmly a belief is held, ordered ``doubted < suspected < believed < certain``.

    Comparison is the only operation: arithmetic and comparison with another type raise
    ``TypeError``. It is a plain ``Enum`` rather than an ``IntEnum`` so the integer rank in
    ``.value`` can't be used as a number. ``functools.total_ordering`` derives ``>``, ``>=``
    and ``<=`` from ``__lt__``.

    A stance is stored as its ``.name`` (``"certain"``) and read back with ``Stance[name]``,
    never ``Stance(name)``: ``.value`` is the rank, so a value lookup on the name fails.
    """

    doubted = 0
    suspected = 1
    believed = 2
    certain = 3

    def __lt__(self, other: object) -> bool:
        # NotImplemented for another type makes Python raise TypeError rather than coerce.
        if isinstance(other, Stance):
            return self.value < other.value
        return NotImplemented


class _CheckedModel(BaseModel):
    """
    Strict to the type checker, and as lax as ever when it runs.

    pydantic turns ``"5"`` into ``5``, so a type checker would otherwise accept any
    string for an ``int`` field. ``strict`` is only true while type checking.
    """

    model_config = ConfigDict(strict=TYPE_CHECKING)


class Scope(_CheckedModel, frozen=True, extra="forbid"):
    """
    A named belief-holder.

    ``is_world`` marks the privileged world scope (``WORLD_SCOPE_ID``), on which ``contract()``
    raises ``WorldScopeContractionError``.
    """

    scope_id: str
    is_world: bool = False


class Belief(_CheckedModel, frozen=True, extra="forbid"):
    """Stable logical identity — one per ``Belief`` node."""

    belief_id: str


class BeliefState(_CheckedModel, frozen=True, extra="forbid"):
    """
    One immutable revision of a belief in a scope.

    ``state_id`` is a UUID7 the core mints; ``source_event_id`` is the caller's opaque,
    non-unique event handle; ``value`` is opaque to the core. Provenance and time belong in
    ``value`` or in the application's own data. ``stance`` has no default here: the
    ``Stance.certain`` default is on ``revise`` and ``expand``.
    """

    state_id: UUID
    belief_id: str
    scope_id: str
    source_event_id: UUID
    value: Any
    status: Status
    stance: Stance


class BeliefFilter(_CheckedModel, frozen=True, extra="forbid"):
    """
    A filter over core-owned fields; every field set must match.

    ``None`` leaves a field unconstrained. There is no free query string and no
    arbitrary-property predicate, so neither query injection nor the backend's storage
    layout can reach through it.
    """

    belief_ids: frozenset[str] | None = None
    status: frozenset[Status] | None = None
    event_id_min: UUID | None = None
    event_id_max: UUID | None = None


class ImpactResult(_CheckedModel, frozen=True, extra="forbid"):
    """
    The result of ``get_impact``: what was reached, and where a depth bound stopped the walk.

    ``frontier`` holds the ``state_id`` of each state at the depth bound that still has
    unexpanded dependents (the start itself when ``depth=0``); it is empty when the walk ran to
    completion. ``truncated`` is ``True`` exactly when ``frontier`` is non-empty.
    """

    reached: tuple[BeliefState, ...]
    frontier: frozenset[UUID]
    truncated: bool

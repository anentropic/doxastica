"""
The public ``BeliefStore`` seam: the ``typing.Protocol`` consumers code against.

This module is backend-blind: it imports only ``typing``, ``uuid`` and ``doxastica.models``,
and never ``ladybug``, so no storage dialect or layout leaks across the seam.
``tests/test_import_purity.py`` enforces that with an AST scan.

Two choices in the signatures:

- ``query_scope`` takes a closed ``BeliefFilter``, never a free query string, so there is no
  query to inject into.
- ``get_impact`` returns an ``ImpactResult`` carrying ``frontier`` and ``truncated``, so a
  bounded cascade can't silently under-report, and ``depth=None`` by default walks the whole
  cascade.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

# A runtime import: ``Stance.certain`` is a default value on ``revise`` and ``expand``, and
# defaults are evaluated even under ``from __future__ import annotations``.
from doxastica.models import Stance

if TYPE_CHECKING:
    from uuid import UUID

    from doxastica.models import (
        BeliefFilter,
        BeliefState,
        EdgeType,
        ImpactResult,
        Scope,
    )


class BeliefStore(Protocol):
    """
    The public belief-revision seam consumers implement against (structural typing).

    Implementers need not inherit; satisfying the method signatures is enough.

    Ordering
    --------
    Belief states have a *total, deterministic* order keyed on
    ``(source_event_id byte-order, state_id tiebreak)``:

    - The primary key is the caller-supplied ``source_event_id`` compared in big-endian
      byte order (UUID7 is time-ordered by construction, RFC 9562 section 5.7).
    - When two states share a ``source_event_id`` — callers may collide intra-millisecond
      because intra-ms monotonicity is not demanded of the caller — the core-minted
      ``state_id`` breaks the tie. Because ``state_id`` is minted write-monotonically by the
      core, the tiebreak reflects true insertion order.

    The pair therefore yields a stable total order even under caller ``source_event_id``
    collisions. This is the ordering ``get_scope_at`` and ``get_revision_chain`` honour;
    see ``get_scope_at`` for the as-of cut semantics.
    """

    # --- Scope management ---------------------------------------------------
    def get_or_create_scope(self, scope_id: str) -> Scope:
        """Return the scope ``scope_id``, creating it if it does not yet exist."""
        ...

    # --- Core belief operations ---------------------------------------------
    def revise(
        self,
        scope_id: str,
        belief_id: str,
        value: Any,
        source_event_id: UUID,
        stance: Stance = Stance.certain,
    ) -> BeliefState:
        """AGM revision: append a new current ``BeliefState`` for ``belief_id``."""
        ...

    def expand(
        self,
        scope_id: str,
        belief_id: str,
        value: Any,
        source_event_id: UUID,
        stance: Stance = Stance.certain,
    ) -> BeliefState:
        """AGM expansion: append a ``BeliefState`` without consistency enforcement."""
        ...

    def contract(
        self,
        scope_id: str,
        belief_id: str,
        source_event_id: UUID,
    ) -> None:
        """AGM contraction: retract ``belief_id``. World-scope contraction is an error."""
        ...

    # --- Edge operations ----------------------------------------------------
    def add_edge(
        self,
        from_state_id: UUID,
        to_state_id: UUID,
        edge_type: EdgeType,
    ) -> None:
        """Add a consumer-facing edge between two belief states (closed ``EdgeType``)."""
        ...

    # --- Retrieval ----------------------------------------------------------
    def query_scope(
        self,
        scope_id: str,
        belief_filter: BeliefFilter,
        include_retracted: bool = False,
    ) -> list[BeliefState]:
        """
        Return the current belief states in ``scope_id`` matching ``belief_filter``.

        ``belief_filter`` is a closed, AND-combined ``BeliefFilter`` — never a free query
        string.

        ``include_retracted`` is ergonomic sugar over the filter's ``status`` field:
        ``False`` means ``{active}`` and ``True`` means ``{active, retracted}``. An explicit
        ``belief_filter.status`` governs — when the caller sets ``status`` it takes
        precedence over the ``include_retracted`` shorthand.
        """
        ...

    # --- Cascade ------------------------------------------------------------
    def get_impact(
        self,
        belief_state_id: UUID,
        depth: int | None = None,
    ) -> ImpactResult:
        """
        Return the states that depend, directly or transitively, on ``belief_state_id``.

        ``depth=None`` (the default) walks to full closure; a finite ``depth`` bounds the
        walk and the returned ``ImpactResult.frontier`` / ``truncated`` report exactly what
        was left unexpanded, so a bounded cascade never silently under-reports.
        """
        ...

    # --- History ------------------------------------------------------------
    def get_revision_chain(self, belief_id: str) -> list[BeliefState]:
        """Return every revision of ``belief_id``, across scopes, in the order described above."""
        ...

    def get_scope_at(
        self,
        scope_id: str,
        as_of_event_id: UUID,
    ) -> list[BeliefState]:
        """
        Return the belief states current in ``scope_id`` as of ``as_of_event_id``.

        The as-of cut uses the UUID7 ordering contract documented on this class: states are
        ordered by ``(source_event_id byte-order, state_id tiebreak)``, giving a total
        deterministic order even when caller ``source_event_id`` values collide
        intra-millisecond (intra-ms monotonicity is not demanded of the caller, RFC 9562
        section 5.7). The core-minted ``state_id`` is write-monotonic, so the tiebreak
        reflects true insertion order.
        """
        ...

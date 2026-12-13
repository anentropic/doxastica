"""
The internal ``BackendPort`` seam: the graph primitives a storage backend implements.

This is the second ``typing.Protocol`` of the architecture, below the public
:class:`doxastica.protocol.BeliefStore`. ``MemoryCore`` is written against this port, and each
storage adapter (the Ladybug reference adapter, the in-memory backend) implements it.

- :class:`doxastica.protocol.BeliefStore` is the public contract: AGM operations, the closed
  ``BeliefFilter``, ``ImpactResult``. Consumers code against it.
- :class:`BackendPort` is the internal contract: labelled-property-graph primitives only.
  Storage adapters code against it.

The port exposes only ``upsert_node``, ``add_edge``, ``match_nodes``, a single generic
``traverse`` and ``unit_of_work``. It has no method that takes a query string: that would
reopen the injection surface the closed ``BeliefFilter`` removes from the public seam, and
tie the core to one query dialect. ``get_impact`` composes from ``traverse``; the other reads
compose from ``match_nodes``.

The cost of that choice is round-trips: a read composed from primitives can take more of them
than one hand-written Cypher query would.

Like the public seam, this module never imports ``ladybug``, and its signatures use only
generic graph vocabulary (``label``, ``node_id``, ``props``, ``edge_types``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from uuid import UUID

    from doxastica.models import EdgeType


EDGE_ENDPOINTS: dict[str, tuple[str, str]] = {
    "HAS_REVISION": ("Belief", "BeliefState"),
    "SUPERSEDES": ("BeliefState", "BeliefState"),
    "DEPENDS_ON": ("BeliefState", "BeliefState"),
    "DERIVED_FROM": ("BeliefState", "BeliefState"),
}
"""
Edge type -> the (from, to) node labels it joins: the graph schema every backend holds.

``add_edge`` lays an edge only between nodes of these labels, and refuses any other type.
"""


def edge_endpoints(edge_type: EdgeType | str) -> tuple[str, str]:
    """
    The ``(from, to)`` labels ``edge_type`` joins, from :data:`EDGE_ENDPOINTS`.

    Raises:
        ValueError: the schema holds no edge type ``edge_type``.
    """
    try:
        return EDGE_ENDPOINTS[str(edge_type)]
    except KeyError:
        raise ValueError(f"unknown edge type: {edge_type!r}") from None


class BackendPort(Protocol):
    """
    The graph primitives a storage backend implements (structural typing).

    A backend satisfies the port by implementing the five methods below; it need not inherit.
    What a conforming backend must guarantee (idempotency, append-only safety, cycle-safe
    traversal, atomic ``unit_of_work``, value opacity) is written up in the backend contract
    page of the docs.
    """

    def upsert_node(
        self,
        label: str,
        node_id: UUID | str,
        props: dict[str, Any],
    ) -> None:
        """Insert-or-update a node keyed by ``node_id``; idempotent (never duplicates)."""
        ...

    def add_edge(
        self,
        edge_type: EdgeType | str,
        from_id: UUID | str,
        to_id: UUID | str,
        props: dict[str, Any] | None = None,
    ) -> None:
        """
        Add a typed directed edge; idempotent, and append-only in practice.

        The edge is laid only when ``from_id`` and ``to_id`` name nodes of the labels
        :data:`EDGE_ENDPOINTS` gives for ``edge_type``; otherwise nothing is laid and nothing
        is raised. An edge type outside :data:`EDGE_ENDPOINTS` raises ``ValueError``.
        """
        ...

    def match_nodes(
        self,
        label: str,
        where: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Return nodes of ``label`` whose props exact-match the AND-combined ``where``."""
        ...

    def traverse(
        self,
        start: UUID | str,
        edge_types: frozenset[EdgeType | str],
        max_depth: int | None,
        direction: Literal["in", "out"] = "out",
    ) -> tuple[frozenset[str], frozenset[str]]:
        """
        Walk ``edge_types`` from ``start``; return the ``(reached, frontier)`` node ids.

        ``reached`` is the set of nodes reachable from ``start``, excluding ``start`` itself;
        the walk terminates on cycles. ``frontier`` is the set of nodes at ``max_depth`` that
        still have an unexpanded neighbour. Both hold ``str`` node ids; read a node's
        properties with ``match_nodes``. ``max_depth=None`` means the full transitive closure,
        with an empty frontier; a negative ``max_depth`` raises ``ValueError``.

        ``direction`` selects which edges to follow from ``start``:

        - ``"out"`` (the default) follows edges from ``start`` to its successors.
        - ``"in"`` follows edges into ``start`` from its predecessors. The core stores a
          dependency as an edge from the dependent to its source, so ``get_impact`` walks
          ``"in"`` to find a state's dependents.

        A backend raises ``ValueError`` for any other ``direction``.
        """
        ...

    def unit_of_work(self) -> AbstractContextManager[None]:
        """
        Return an atomic (all-or-nothing) write-transaction context manager.

        A unit opened inside another joins it, so the core's own units nest inside a caller's.
        """
        ...

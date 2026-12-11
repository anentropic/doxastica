"""
The in-memory ``BackendPort`` adapter: the default backend and the test suite's oracle.

It uses only the standard library, so ``pip install doxastica`` works with no storage driver,
and the parity tests check the Ladybug adapter against it. Its ``traverse`` is a visited-set
breadth-first walk whose ``(reached, frontier)`` must equal the Ladybug adapter's exactly.

Nodes are dicts of props keyed by ``str(node_id)``; edges are per-type adjacency lists. Every
key goes through ``str(...)`` so ``UUID`` and ``str`` ids interoperate. Every primitive returns
plain dicts and ids; ``MemoryCore`` builds the models.
"""

from __future__ import annotations

import contextlib
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Literal

from doxastica.ports import EDGE_ENDPOINTS

if TYPE_CHECKING:
    from collections.abc import Generator
    from uuid import UUID

    from doxastica.models import EdgeType


class InMemoryBackend:
    """
    A ``BackendPort`` held in Python dicts.

    Idempotent ``upsert_node`` and ``add_edge``, exact-match ``match_nodes``, a cycle-safe
    breadth-first ``traverse``, and a ``unit_of_work`` that restores a snapshot on error.
    """

    def __init__(self) -> None:
        # node label -> { str(node_id) -> props dict } ; props store node_id verbatim.
        self._nodes: dict[str, dict[str, dict[str, Any]]] = {}
        # edge type (str) -> { str(from_id) -> list[str(to_id)] } adjacency.
        self._edges: dict[str, dict[str, list[str]]] = {}

    def upsert_node(
        self,
        label: str,
        node_id: UUID | str,
        props: dict[str, Any],
    ) -> None:
        """Insert-or-update a node keyed by ``node_id``; idempotent (never duplicates)."""
        key = str(node_id)
        bucket = self._nodes.setdefault(label, {})
        existing = bucket.get(key)
        if existing is None:
            stored: dict[str, Any] = dict(props)
            bucket[key] = stored
        else:
            existing.update(props)  # SET-style merge on re-upsert.

    def add_edge(
        self,
        edge_type: EdgeType | str,
        from_id: UUID | str,
        to_id: UUID | str,
        props: dict[str, Any] | None = None,
    ) -> None:
        """
        Add a typed directed edge; idempotent — a repeated edge yields exactly one.

        Edge properties aren't stored: a non-empty ``props`` raises ``NotImplementedError``
        rather than being dropped, as on the Ladybug adapter.

        The edge is laid only when both endpoints exist under the labels
        :data:`~doxastica.ports.EDGE_ENDPOINTS` gives for its type, so a node of another label
        that shares an endpoint's id is not one. A missing endpoint is a silent no-op, as the
        Ladybug adapter's ``MATCH ... MERGE`` matches nothing and so merges nothing. An edge
        type the schema doesn't hold raises ``ValueError``, as on Ladybug.
        """
        if props:
            raise NotImplementedError(
                "add_edge does not yet store edge properties; got non-empty props"
            )
        et = str(edge_type)
        if et not in EDGE_ENDPOINTS:
            raise ValueError(f"unknown edge type: {edge_type!r}")
        from_label, to_label = EDGE_ENDPOINTS[et]
        src, dst = str(from_id), str(to_id)
        if src not in self._nodes.get(from_label, {}) or dst not in self._nodes.get(to_label, {}):
            return  # a missing endpoint lays nothing, as on Ladybug
        adjacency = self._edges.setdefault(et, {}).setdefault(src, [])
        if dst not in adjacency:
            adjacency.append(dst)

    def match_nodes(
        self,
        label: str,
        where: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Return nodes of ``label`` whose props exact-match the AND-combined ``where``."""
        bucket = self._nodes.get(label, {})
        return [
            dict(props)
            for props in bucket.values()
            if all(props.get(field) == value for field, value in where.items())
        ]

    def traverse(
        self,
        start: UUID | str,
        edge_types: frozenset[EdgeType | str],
        max_depth: int | None,
        direction: Literal["in", "out"] = "out",
    ) -> tuple[frozenset[str], frozenset[str]]:
        """
        Breadth-first walk over ``edge_types`` from ``start``, as ``BackendPort.traverse``.

        ``reached`` excludes ``start``; ``frontier`` holds the nodes at exactly ``max_depth``
        that still have a neighbour. ``max_depth=None`` walks the full closure. The ``seen``
        set makes the walk terminate on cycles. ``direction="in"`` walks predecessors instead
        of successors; nothing else changes.
        """
        # The Literal is only checked statically; anything else would walk "out".
        if direction not in ("in", "out"):
            raise ValueError(f"direction must be 'in' or 'out'; got {direction!r}")
        if max_depth is not None and max_depth < 0:
            raise ValueError(f"max_depth must be non-negative; got {max_depth}")
        start_key = str(start)
        reached: set[str] = set()
        frontier: set[str] = set()
        seen: set[str] = {start_key}
        layer: list[tuple[str, int]] = [(start_key, 0)]
        neighbours = self._in_edges if direction == "in" else self._out_edges

        while layer:
            nxt: list[tuple[str, int]] = []
            for node_key, depth in layer:
                for to_key in neighbours(node_key, edge_types):
                    if max_depth is not None and depth + 1 > max_depth:
                        # node_key sits at the bound with an unexpanded neighbour (a successor
                        # under direction="out", a predecessor under direction="in").
                        frontier.add(node_key)
                        continue
                    if to_key in seen:
                        continue
                    seen.add(to_key)
                    reached.add(to_key)
                    nxt.append((to_key, depth + 1))
            layer = nxt

        return frozenset(reached), frozenset(frontier)

    @contextlib.contextmanager
    def unit_of_work(self) -> Generator[None]:
        """
        All-or-nothing write scope: snapshot on entry, restore it if the block raises.

        A unit opened inside another takes its own snapshot, so an inner failure the outer
        block catches undoes only the inner unit's writes. On Ladybug, which can't do that,
        the outer unit then rolls back too (see ``LadybugBackend.unit_of_work``).
        """
        snapshot_nodes = deepcopy(self._nodes)
        snapshot_edges = deepcopy(self._edges)
        try:
            yield
        except BaseException:
            self._nodes = snapshot_nodes
            self._edges = snapshot_edges
            raise

    def _out_edges(
        self,
        node_key: str,
        edge_types: frozenset[EdgeType | str],
    ) -> list[str]:
        """Successor node keys reachable from ``node_key`` over any of ``edge_types``."""
        out: list[str] = []
        for edge_type in edge_types:
            adjacency = self._edges.get(str(edge_type), {})
            out.extend(adjacency.get(node_key, ()))
        return out

    def _in_edges(
        self,
        node_key: str,
        edge_types: frozenset[EdgeType | str],
    ) -> list[str]:
        """
        Predecessor node keys with an edge INTO ``node_key`` over any of ``edge_types``.

        The edge store is ``edge_type -> {src -> [dst, ...]}``, so this scans every adjacency
        list: O(edges) per node. Without a reverse index, ``unit_of_work`` has one structure
        fewer to snapshot.
        """
        out: list[str] = []
        for edge_type in edge_types:
            adjacency = self._edges.get(str(edge_type), {})
            for src, dsts in adjacency.items():
                if node_key in dsts:
                    out.append(src)
        return out

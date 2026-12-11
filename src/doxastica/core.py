"""
``MemoryCore``: the backend-agnostic belief-revision engine over a ``BackendPort``.

``MemoryCore(backend)`` takes an already-built port and never a raw connection:
``MemoryCore(InMemoryBackend())`` for the zero-dependency default, or
``MemoryCore(LadybugBackend.open(path))`` for the Ladybug reference backend. Connections and
paths are the backend's business. There is no connection pool (the embedded reference backend
has a single writer), no separate connection object and no URL registry.

This module imports no storage driver and names no backend; ``BackendPort`` is imported for
type checking only. ``tests/test_import_purity.py`` checks that.

There is no stored current-state pointer. The current state of a belief in a scope is derived
from its append-only revisions: the one that sorts last by ``(source_event_id, state_id)``, or
none if that one is retracted.

``value`` is stored as base64 over JSON. Ladybug parses a ``STRING`` parameter that looks like
a JSON object or list (``{"x": 2}``) as a struct or list and stores it re-stringified without
its inner quotes; a base64 token never starts with a brace or bracket, so both backends store
it verbatim. The encoding is done here, once, so the two backends hold identical bytes.
"""

from __future__ import annotations

import base64
import json
import uuid
from typing import TYPE_CHECKING, Any

from doxastica.errors import WorldScopeContractionError
from doxastica.models import (
    WORLD_SCOPE_ID,
    BeliefFilter,
    BeliefState,
    EdgeType,
    ImpactResult,
    Scope,
    Stance,
    Status,
)

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from uuid import UUID

    from doxastica.ports import BackendPort


_CASCADE_EDGE_TYPES: frozenset[EdgeType] = frozenset({EdgeType.DEPENDS_ON, EdgeType.DERIVED_FROM})
"""
The edge types ``get_impact`` follows: ``DEPENDS_ON`` and ``DERIVED_FROM``.

A state derived from another is affected by its retraction just as a dependent is.
``SUPERSEDES`` is left out: every revision lays one to the state it replaces, so following it
would report each belief's own history as impact.
"""


def _order_key(state: dict[str, Any]) -> tuple[str, str]:
    """
    The ordering of belief states: ``(str(source_event_id), str(state_id))``.

    Shared by the current-state selection and every sorted result, so they can't disagree.
    """
    return (str(state["source_event_id"]), str(state["state_id"]))


def _is_active_tail(tail: dict[str, Any]) -> bool:
    """Whether a belief's last revision leaves it active (a retracted one leaves it absent)."""
    return tail["status"] != Status.retracted.value


def _current_tails(
    rows: list[dict[str, Any]],
    allowed: frozenset[Status],
) -> dict[str, dict[str, Any]]:
    """
    Return each belief's last revision in ``rows`` by ``belief_id``, if its status is allowed.

    The last revision is chosen over all statuses first, and only then filtered by ``allowed``:
    filtering to ``active`` first would surface a stale active revision below a retracted one.
    """
    by_belief: dict[str, dict[str, Any]] = {}
    for row in rows:
        current = by_belief.get(row["belief_id"])
        if current is None or _order_key(row) > _order_key(current):
            by_belief[row["belief_id"]] = row
    return {
        belief_id: tail
        for belief_id, tail in by_belief.items()
        if Status(tail["status"]) in allowed
    }


class MemoryCore:
    """
    The belief-revision engine: AGM operations over any :class:`doxastica.ports.BackendPort`.

    Build the backend and pass it in: ``MemoryCore(InMemoryBackend())``, or
    ``MemoryCore(LadybugBackend.open(path))`` /
    ``MemoryCore(LadybugBackend.from_connection(conn))`` for the Ladybug reference backend.
    """

    def __init__(self, backend: BackendPort) -> None:
        """Wrap an already-built ``BackendPort``."""
        self._backend = backend

    def unit_of_work(self) -> AbstractContextManager[None]:
        """
        Return the backend's atomic write scope, to group several operations.

        Each operation opens its own unit inside it, which joins this one: either all of them
        commit or none do.
        """
        return self._backend.unit_of_work()

    # --- Scope management ----------------------------------------------------
    def get_or_create_scope(self, scope_id: str) -> Scope:
        """
        Return the scope ``scope_id``, creating it if absent.

        ``is_world`` is ``scope_id == WORLD_SCOPE_ID``, computed here rather than read back from
        storage. A second call returns an equal ``Scope`` and creates nothing.
        """
        self._ensure_scope(scope_id)
        return Scope(scope_id=scope_id, is_world=scope_id == WORLD_SCOPE_ID)

    def _ensure_scope(self, scope_id: str) -> None:
        """Create the scope ``scope_id`` if it doesn't exist."""
        if not self._backend.match_nodes("Scope", {"scope_id": scope_id}):
            self._backend.upsert_node(
                "Scope",
                scope_id,
                {"scope_id": scope_id, "is_world": scope_id == WORLD_SCOPE_ID},
            )

    # --- Derived current state ----------------------------------------------
    def _current_tail(self, scope_id: str, belief_id: str) -> dict[str, Any] | None:
        """
        Return the last revision of ``belief_id`` in ``scope_id``, whatever its status, or ``None``.

        The port has no ordering or aggregate primitive, so the maximum is taken here.
        """
        states = self._backend.match_nodes(
            "BeliefState",
            {"scope_id": scope_id, "belief_id": belief_id},
        )
        if not states:
            return None
        return max(states, key=_order_key)

    def _current(self, scope_id: str, belief_id: str) -> dict[str, Any] | None:
        """
        Return the active current state of ``belief_id`` in ``scope_id``, or ``None``.

        ``None`` when the belief has no revision there, or its last revision is retracted: a
        contraction appends a retracted revision, which clears the belief without changing any
        earlier state.
        """
        tail = self._current_tail(scope_id, belief_id)
        if tail is None or not _is_active_tail(tail):
            return None
        return tail

    # --- Value encoding ----------------------------------------------------
    @staticmethod
    def _encode_value(value: Any) -> str:
        """Encode ``value`` for storage: JSON, then base64 (see the module docstring for why)."""
        return base64.b64encode(json.dumps(value).encode("utf-8")).decode("ascii")

    @staticmethod
    def _decode_value(stored: str) -> Any:
        """Inverse of :meth:`_encode_value`."""
        return json.loads(base64.b64decode(stored.encode("ascii")).decode("utf-8"))

    def _hydrate(self, props: dict[str, Any]) -> BeliefState:
        """
        Build a ``BeliefState`` from a stored node's props, decoding ``value``.

        ``stance`` is read with ``Stance[name]``, not ``Stance(name)``: it is stored as its name,
        and ``Stance.value`` is the integer rank. (``Status(...)`` works because a ``StrEnum``'s
        value is its name.)
        """
        return BeliefState(
            state_id=props["state_id"],
            belief_id=props["belief_id"],
            scope_id=props["scope_id"],
            source_event_id=props["source_event_id"],
            value=self._decode_value(props["value"]),
            status=Status(props["status"]),
            stance=Stance[props["stance"]],
        )

    # --- Appending revisions -----------------------------------------------
    def _append_state(
        self,
        scope_id: str,
        belief_id: str,
        encoded_value: str,
        source_event_id: UUID,
        status: Status,
        stance: str,
        prior: dict[str, Any] | None,
    ) -> BeliefState:
        """
        Append one revision of ``belief_id`` and lay its edges, for ``_append`` and ``contract``.

        ``encoded_value`` and ``stance`` arrive already serialized: ``_append`` encodes the
        caller's value and passes ``stance.name``, while ``contract`` copies the stored ones from
        ``prior`` unchanged. Lays ``HAS_REVISION`` from the ``Belief`` node and, when there is a
        ``prior`` current state, ``SUPERSEDES`` from the new state to it.
        """
        state_id = uuid.uuid7()
        props: dict[str, Any] = {
            "state_id": str(state_id),
            "belief_id": belief_id,
            "scope_id": scope_id,
            "source_event_id": str(source_event_id),
            "value": encoded_value,
            "status": status.value,
            "stance": stance,
        }
        self._backend.upsert_node("BeliefState", state_id, props)
        self._backend.add_edge("HAS_REVISION", belief_id, str(state_id))
        if prior is not None:
            self._backend.add_edge("SUPERSEDES", str(state_id), prior["state_id"])
        return self._hydrate(props)

    def _append(
        self,
        scope_id: str,
        belief_id: str,
        value: Any,
        source_event_id: UUID,
        status: Status,
        stance: Stance,
    ) -> BeliefState:
        """
        The body of ``revise`` and ``expand``: one append in one unit of work.

        Creates the scope and ``Belief`` node if absent, reads the current state before
        appending, then appends the new revision.
        """
        with self._backend.unit_of_work():
            self._ensure_scope(scope_id)
            self._backend.upsert_node("Belief", belief_id, {"belief_id": belief_id})
            prior = self._current(scope_id, belief_id)
            return self._append_state(
                scope_id,
                belief_id,
                self._encode_value(value),
                source_event_id,
                status,
                stance.name,
                prior,
            )

    # --- Core belief operations ---------------------------------------------
    def revise(
        self,
        scope_id: str,
        belief_id: str,
        value: Any,
        source_event_id: UUID,
        stance: Stance = Stance.certain,
    ) -> BeliefState:
        """
        AGM revision: append a new active ``BeliefState`` for ``belief_id`` in ``scope_id``.

        Creates the scope if absent. ``stance`` defaults to ``Stance.certain``.
        """
        return self._append(scope_id, belief_id, value, source_event_id, Status.active, stance)

    def expand(
        self,
        scope_id: str,
        belief_id: str,
        value: Any,
        source_event_id: UUID,
        stance: Stance = Stance.certain,
    ) -> BeliefState:
        """
        AGM expansion: append a new active ``BeliefState``, exactly as ``revise`` does.

        The core enforces no consistency, so the two operations are the same; both exist because
        ``BeliefStore`` names both AGM operations.
        """
        return self._append(scope_id, belief_id, value, source_event_id, Status.active, stance)

    def contract(
        self,
        scope_id: str,
        belief_id: str,
        source_event_id: UUID,
    ) -> None:
        """
        AGM contraction: retract ``belief_id`` in ``scope_id``.

        Appends one ``retracted`` revision that copies the current value and stance, superseding
        the current state. If the belief has no active state there, does nothing and writes
        nothing, not even the scope.

        Raises:
            WorldScopeContractionError: ``scope_id`` is the world scope. Raised before any
                backend access.
        """
        if scope_id == WORLD_SCOPE_ID:
            raise WorldScopeContractionError(
                "contract() is forbidden on the privileged world scope"
            )
        with self._backend.unit_of_work():
            # Read before creating the scope, so a contraction with nothing to retract writes
            # nothing at all.
            prior = self._current(scope_id, belief_id)
            if prior is None:
                return None
            self._ensure_scope(scope_id)
            self._append_state(
                scope_id,
                belief_id,
                prior["value"],  # already encoded
                source_event_id,
                Status.retracted,
                prior["stance"],
                prior,
            )

    # --- Edge operations ----------------------------------------------------
    def add_edge(
        self,
        from_state_id: UUID,
        to_state_id: UUID,
        edge_type: EdgeType,
    ) -> None:
        """
        Lay a typed edge from one belief state to another, in one unit of work.

        Idempotent: adding the same edge twice leaves one. If either state doesn't exist, no edge
        is laid and nothing is raised. Only the three ``EdgeType`` members can be laid here; the
        core's structural ``HAS_REVISION`` edge can't.
        """
        with self._backend.unit_of_work():
            self._backend.add_edge(edge_type, str(from_state_id), str(to_state_id))

    # --- Cascade ------------------------------------------------------------
    def get_impact(
        self,
        belief_state_id: UUID,
        depth: int | None = None,
    ) -> ImpactResult:
        """
        Return the states that depend, directly or transitively, on ``belief_state_id``.

        Call it on a state being retracted to find what it affects; it does not return what the
        state itself depends on. A dependency is stored as an edge from the dependent to its
        source, so the walk follows ``DEPENDS_ON`` and ``DERIVED_FROM`` edges backwards, into the
        state. ``SUPERSEDES`` edges are not followed. ``reached`` excludes the start and is sorted
        by ``(source_event_id, state_id)``.

        ``depth=None`` (the default) walks the whole cascade, with an empty frontier and
        ``truncated=False``. A finite ``depth`` stops the walk there; ``frontier`` holds the states
        at the bound with dependents left unexpanded, and ``truncated`` is ``True`` when it is
        non-empty. ``depth=0`` reaches nothing, with the start on the frontier if anything depends
        on it. Cycles terminate.

        The walk and the reads of each reached state run in one unit of work, so they see one
        snapshot even with a concurrent writer.

        Raises:
            ValueError: ``depth`` is negative.
            RuntimeError: a reached state has no stored node (the backend is inconsistent).
        """
        with self._backend.unit_of_work():
            reached, frontier = self._backend.traverse(
                str(belief_state_id), _CASCADE_EDGE_TYPES, depth, direction="in"
            )
            props: list[dict[str, Any]] = []
            for state_id in reached:
                fetched = self._backend.match_nodes("BeliefState", {"state_id": state_id})
                if not fetched:
                    raise RuntimeError(
                        f"reached state_id {state_id!r} has no stored BeliefState node "
                        "(reached/store divergence)"
                    )
                props.append(fetched[0])
        props.sort(key=_order_key)
        return ImpactResult(
            reached=tuple(self._hydrate(p) for p in props),
            frontier=frozenset(uuid.UUID(state_id) for state_id in frontier),
            truncated=len(frontier) > 0,
        )

    # --- History ------------------------------------------------------------
    def get_revision_chain(self, belief_id: str) -> list[BeliefState]:
        """
        Return every revision of ``belief_id``, across all scopes, oldest first.

        Sorted by ``(source_event_id, state_id)``, the same order that picks the current state.
        """
        states = self._backend.match_nodes("BeliefState", {"belief_id": belief_id})
        states.sort(key=_order_key)
        return [self._hydrate(s) for s in states]

    # --- Reading the belief base -------------------------------------------
    def query_scope(
        self,
        scope_id: str,
        belief_filter: BeliefFilter,
        include_retracted: bool = False,
    ) -> list[BeliefState]:
        """
        Return the current belief base of ``scope_id``: one state per belief, filtered.

        Each belief contributes only its last revision, never an earlier one. The statuses kept
        are ``belief_filter.status`` when it is set; otherwise ``{active}``, or
        ``{active, retracted}`` with ``include_retracted=True``. A belief whose last revision is
        retracted is therefore absent by default, rather than shown with an older active value.

        ``event_id_min`` and ``event_id_max`` filter those current states inclusively: a belief
        whose current state is newer than ``event_id_max`` is left out, not rewound to an older
        value (``get_scope_at`` does that). The result is sorted by
        ``(source_event_id, state_id)``.

        A pure read: an unknown scope gives ``[]`` and is not created.
        """
        if belief_filter.status is not None:
            allowed = belief_filter.status
        else:
            allowed = (
                frozenset({Status.active, Status.retracted})
                if include_retracted
                else frozenset({Status.active})
            )
        rows = self._backend.match_nodes("BeliefState", {"scope_id": scope_id})
        tails = list(_current_tails(rows, allowed).values())
        if belief_filter.belief_ids is not None:
            tails = [t for t in tails if t["belief_id"] in belief_filter.belief_ids]
        # Compare as strings, the form _order_key and the stored props use.
        if belief_filter.event_id_min is not None:
            event_min = str(belief_filter.event_id_min)
            tails = [t for t in tails if t["source_event_id"] >= event_min]
        if belief_filter.event_id_max is not None:
            event_max = str(belief_filter.event_id_max)
            tails = [t for t in tails if t["source_event_id"] <= event_max]
        tails.sort(key=_order_key)
        return [self._hydrate(t) for t in tails]

    # --- Reading the past ----------------------------------------------------
    def get_scope_at(
        self,
        scope_id: str,
        as_of_event_id: UUID,
    ) -> list[BeliefState]:
        """
        Return the active belief base of ``scope_id`` as it stood at ``as_of_event_id``.

        Revisions with ``source_event_id <= as_of_event_id`` are kept, and each belief contributes
        the last of those, unless it is retracted. So a belief revised since then shows the value
        it had at the cut. That is the difference from ``query_scope``'s ``event_id_max``, which
        filters the current states and drops a belief revised later.

        The cut is inclusive, so ``get_scope_at`` at the latest event equals ``query_scope``'s
        active states, and all of one event's writes are included. Sorted by
        ``(source_event_id, state_id)``.

        A pure read: an unknown scope gives ``[]`` and is not created, and the world scope can be
        read like any other.
        """
        as_of = str(as_of_event_id)  # compared as strings, like _order_key
        # One read, so one snapshot. A second backend call here would need a unit_of_work around
        # both, as in get_impact, or a concurrent write could land between them.
        rows = self._backend.match_nodes("BeliefState", {"scope_id": scope_id})
        # Cut before taking each belief's last revision: that rewinds a belief to its value at
        # the cut, where cutting after (query_scope's event_id_max) would drop it.
        cut = [row for row in rows if row["source_event_id"] <= as_of]
        tails = list(_current_tails(cut, frozenset({Status.active})).values())
        tails.sort(key=_order_key)
        return [self._hydrate(t) for t in tails]

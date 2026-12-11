"""
The LadybugDB ``BackendPort`` reference adapter.

This is the only module that imports the ``ladybug`` driver. When the optional driver is
missing, importing it raises :class:`doxastica.errors.BackendDependencyError` naming
``pip install doxastica[ladybug]``. The package root doesn't re-export it; callers import it
from ``doxastica.backends.ladybug``.

- **Connection ownership.** A backend from :meth:`LadybugBackend.open` owns its connection and
  database and closes both in :meth:`~LadybugBackend.close`. A backend from
  :meth:`LadybugBackend.from_connection` is a tenant on someone else's connection and never
  closes it.
- **Namespaced schema.** Each backend writes only its own ``{namespace}_*`` tables, created with
  ``CREATE ... IF NOT EXISTS`` on construction, so wrapping a fresh or shared database is safe.
- **Interpolation.** Table and column names can't be ``$param``-bound, so the namespace and every
  property name are checked against a bare-identifier pattern before they go into Cypher. All
  values go through ``$param`` binds.

Two Ladybug details shape ``traverse``. Variable-length patterns are capped at 30 hops by
default, so a deeper walk raises ``var_length_extend_max_depth`` for its duration, and
``max_depth=None`` compiles to the finite :data:`_DEPTH_CEILING`. And ``$param`` isn't accepted
in the hop range, so the bound is interpolated as a checked ``int``. ``SHORTEST`` finds each
node's distance with a breadth-first search, cycle-safe and without enumerating paths, and an
``EXISTS {}`` subquery marks the frontier, so ``(reached, frontier)`` is one query.
"""

from __future__ import annotations

import contextlib
import re
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from doxastica import errors
from doxastica.ports import EDGE_ENDPOINTS

try:
    import ladybug as lb
except ImportError as exc:  # pragma: no cover - exercised in the base-install CI job
    raise errors.BackendDependencyError(
        "The ladybug backend requires the 'ladybug' package. "
        "Install it with:  pip install doxastica[ladybug]"
    ) from exc

if TYPE_CHECKING:
    from collections.abc import Generator
    from uuid import UUID

    from doxastica.models import EdgeType


# Table and column names can't be $param-bound, so each is checked against this before it is
# interpolated into Cypher.
_NS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# The hop bound max_depth=None ("full closure") compiles to. Ladybug's var-length patterns need a
# finite upper bound, so this is a truncation limit rather than infinity; `traverse` raises if a
# walk reaches it instead of reporting a truncated set as complete.
#
# Ladybug's recursive join preallocates buffer-pool memory in proportion to the bound (about 18 KB
# per hop) whatever the graph's size, so a bound of 1_000_000 exhausted the buffer pool on any
# unbounded walk, even over three nodes. Measured peaks: 100 hops ~98 MB, 1k ~124 MB, 10k ~290 MB,
# 50k and up out of memory. 10_000 is far beyond any plausible chain of dependencies.
_DEPTH_CEILING = 10_000

# Ladybug's default var-length hop cap, used only if the connection's current cap can't be read.
_DEFAULT_HOP_CAP = 30

# What Ladybug says to a ROLLBACK or COMMIT when a failed statement has already ended the
# transaction (verified on 0.17.1).
_NO_TRANSACTION = "No active transaction for "


@dataclass
class _Transaction:
    """The transaction a ``unit_of_work`` holds open on one connection, for every backend on it."""

    failure: BaseException | None = None
    """The first failure inside it. Ladybug may have ended the transaction there."""


# Ladybug allows one transaction per connection, and tenants share a connection, so the open
# transaction is tracked per connection rather than per backend.
_OPEN: weakref.WeakKeyDictionary[lb.Connection, _Transaction] = weakref.WeakKeyDictionary()

# Label -> primary-key column, read by both the schema DDL and the upsert_node MERGE key so the
# two can't diverge.
_PK_BY_LABEL = {"Scope": "scope_id", "Belief": "belief_id", "BeliefState": "state_id"}


def _endpoints(edge_type: EdgeType | str) -> tuple[str, str]:
    """The labels ``edge_type`` joins; ``ValueError`` for a type the schema has no table for."""
    try:
        return EDGE_ENDPOINTS[str(edge_type)]
    except KeyError:
        raise ValueError(f"unknown edge type: {edge_type!r}") from None


def _validate_namespace(ns: str) -> None:
    """Reject a namespace that is not a bare identifier, before it is interpolated."""
    if not _NS_RE.match(ns):
        raise ValueError(f"namespace must match {_NS_RE.pattern!r}; got {ns!r}")


def _validate_identifier(name: str) -> None:
    """Reject a property name that is not a bare identifier, before it is interpolated."""
    if not _NS_RE.match(name):
        raise ValueError(f"property name must match {_NS_RE.pattern!r}; got {name!r}")


class LadybugBackend:
    """
    A ``BackendPort`` over a LadybugDB connection, in its own table namespace.

    Build one with :meth:`open` (owns its database) or :meth:`from_connection` (a tenant on a
    connection the caller owns).
    """

    def __init__(
        self,
        conn: lb.Connection,
        *,
        namespace: str,
        owns_conn: bool,
    ) -> None:
        """
        Wrap a ladybug ``Connection`` under ``namespace`` and bootstrap its schema.

        ``owns_conn`` says whether :meth:`close` closes the connection. The namespace is
        checked before any DDL uses it; then the tables are created if absent.
        """
        _validate_namespace(namespace)
        self._conn = conn
        self._ns = namespace
        self._owns_conn = owns_conn
        self._db: lb.Database | None = None  # set by open(), the one place that creates one
        self._bootstrap_schema()

    @classmethod
    def open(cls, path: str, *, namespace: str = "dx") -> LadybugBackend:
        """
        Open a self-managing backend over ``path`` (or ``":memory:"`` / ``""`` for in-memory).

        Creates its own ``lb.Database`` and ``lb.Connection``, which :meth:`close` closes.
        """
        db_path = None if path in (":memory:", "") else path
        with contextlib.ExitStack() as opened:
            # Until the backend exists there is nothing to close() them (a bad namespace, a
            # bootstrap that failed), so a failure closes what was opened, every part of it.
            db = lb.Database(db_path) if db_path is not None else lb.Database()
            opened.callback(db.close)
            conn = lb.Connection(db)
            opened.callback(conn.close)
            backend = cls(conn, namespace=namespace, owns_conn=True)
            opened.pop_all()
        backend._db = db
        return backend

    @classmethod
    def from_connection(cls, conn: lb.Connection, *, namespace: str = "dx") -> LadybugBackend:
        """
        Wrap a connection the caller owns; :meth:`close` leaves it open.

        The namespace's tables are created if absent, so wrapping a connection whose database
        already has them is safe.
        """
        return cls(conn, namespace=namespace, owns_conn=False)

    def close(self) -> None:
        """
        Close the connection and database if this backend opened them; otherwise do nothing.

        Closing the database releases its file lock and address-space reservation now rather
        than when the garbage collector reaches it.
        """
        if self._owns_conn:
            try:
                self._conn.close()  # idempotent — double-close is a no-op (verified live)
            finally:
                if self._db is not None:
                    self._db.close()  # idempotent too

    def _bootstrap_schema(self) -> None:
        """
        Create the namespace's node and rel tables if they don't exist.

        ``state_id`` is a ``STRING`` primary key holding the UUID7's text form. There is no
        current-state pointer table: the core derives the current state from the revisions.
        """
        ns = self._ns
        self._exec(
            f"CREATE NODE TABLE IF NOT EXISTS {ns}_Scope"
            f"({_PK_BY_LABEL['Scope']} STRING, is_world BOOLEAN, "
            f"PRIMARY KEY({_PK_BY_LABEL['Scope']}))",
        )
        self._exec(
            f"CREATE NODE TABLE IF NOT EXISTS {ns}_Belief"
            f"({_PK_BY_LABEL['Belief']} STRING, PRIMARY KEY({_PK_BY_LABEL['Belief']}))",
        )
        self._exec(
            f"CREATE NODE TABLE IF NOT EXISTS {ns}_BeliefState"
            f"({_PK_BY_LABEL['BeliefState']} STRING, belief_id STRING, scope_id STRING, "
            f"source_event_id STRING, value STRING, status STRING, stance STRING, "
            f"PRIMARY KEY({_PK_BY_LABEL['BeliefState']}))",
        )
        for edge_type in ("SUPERSEDES", "DEPENDS_ON", "DERIVED_FROM"):
            self._exec(
                f"CREATE REL TABLE IF NOT EXISTS {ns}_{edge_type}"
                f"(FROM {ns}_BeliefState TO {ns}_BeliefState)",
            )
        # HAS_REVISION runs from a Belief, not a BeliefState.
        self._exec(
            f"CREATE REL TABLE IF NOT EXISTS {ns}_HAS_REVISION"
            f"(FROM {ns}_Belief TO {ns}_BeliefState)",
        )

    def upsert_node(
        self,
        label: str,
        node_id: UUID | str,
        props: dict[str, Any],
    ) -> None:
        """
        Insert-or-update a node keyed by ``node_id``; idempotent.

        Compiles to ``MERGE (n:{ns}_{label} {pk: $id}) SET ...``, keyed on the label's primary
        key. The key column is left out of the ``SET``, since Ladybug rejects setting the merge
        key, so ``props`` may include it.
        """
        pk = _PK_BY_LABEL[label]
        labelled = f"{self._ns}_{label}"
        params: dict[str, Any] = {"id": str(node_id)}
        set_clauses: list[str] = []
        for i, (key, value) in enumerate(props.items()):
            if key == pk:
                continue  # the MERGE key; Ladybug rejects setting it
            _validate_identifier(key)  # interpolated into `n.{key}`
            pname = f"p{i}"
            params[pname] = value
            set_clauses.append(f"n.{key} = ${pname}")
        cypher = f"MERGE (n:{labelled} {{{pk}: $id}})"
        if set_clauses:
            cypher += " SET " + ", ".join(set_clauses)
        self._exec(cypher, params)

    def add_edge(
        self,
        edge_type: EdgeType | str,
        from_id: UUID | str,
        to_id: UUID | str,
        props: dict[str, Any] | None = None,
    ) -> None:
        """
        Add a typed directed edge; idempotent, so a repeated edge yields exactly one.

        Matches both endpoints, with the labels :data:`~doxastica.ports.EDGE_ENDPOINTS` gives
        for the edge type, then ``MERGE (a)-[:{ns}_{edge_type}]->(b)``. A missing endpoint
        matches nothing, so no edge is laid and nothing is raised. An edge type the schema
        has no table for raises ``ValueError``.

        Edge properties aren't stored: a non-empty ``props`` raises ``NotImplementedError``
        rather than being dropped.
        """
        if props:
            raise NotImplementedError(
                "add_edge does not yet store edge properties; got non-empty props"
            )
        from_label, to_label = _endpoints(edge_type)
        rel = f"{self._ns}_{edge_type}"
        a_node = f"{self._ns}_{from_label}"
        b_node = f"{self._ns}_{to_label}"
        a_pk = _PK_BY_LABEL[from_label]
        b_pk = _PK_BY_LABEL[to_label]
        self._exec(
            f"MATCH (a:{a_node} {{{a_pk}: $from}}), (b:{b_node} {{{b_pk}: $to}}) "
            f"MERGE (a)-[:{rel}]->(b)",
            {"from": str(from_id), "to": str(to_id)},
        )

    def match_nodes(
        self,
        label: str,
        where: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """
        Return the nodes of ``label`` whose props equal every entry of ``where``.

        An empty ``where`` returns every node of the label.
        """
        labelled = f"{self._ns}_{label}"
        params: dict[str, Any] = {}
        predicates: list[str] = []
        for i, (key, value) in enumerate(where.items()):
            _validate_identifier(key)  # interpolated into `n.{key}`
            pname = f"p{i}"
            params[pname] = value
            predicates.append(f"n.{key} = ${pname}")
        cypher = f"MATCH (n:{labelled})"
        if predicates:
            cypher += " WHERE " + " AND ".join(predicates)
        cypher += " RETURN n"
        # Strip Ladybug's internal `_ID` / `_LABEL` keys so a row is just the node's props.
        return [
            {k: v for k, v in row["n"].items() if not k.startswith("_")}
            for row in self._rows(self._exec(cypher, params))
        ]

    def traverse(
        self,
        start: UUID | str,
        edge_types: frozenset[EdgeType | str],
        max_depth: int | None,
        direction: Literal["in", "out"] = "out",
    ) -> tuple[frozenset[str], frozenset[str]]:
        """
        Walk ``edge_types`` from ``start`` in one query, as ``BackendPort.traverse``.

        A ``SHORTEST`` variable-length match gives the reachable set, excluding ``start``, with
        each node's shortest distance. A node is on the frontier when that distance equals the
        bound and it still has a neighbour, the same rule as the in-memory backend's walk.
        ``SHORTEST`` searches breadth-first; ``ACYCLIC`` would enumerate every path, which grows
        exponentially on a densely connected graph.

        ``max_depth=None`` compiles to :data:`_DEPTH_CEILING` hops, and a walk that reaches the
        ceiling raises ``RuntimeError`` rather than returning a truncated closure. When the bound
        exceeds the connection's var-length cap, the cap is raised for this walk and then put
        back to whatever it was, so a tenant's own setting survives.

        The direction, the bound and the edge-type names are interpolated into the Cypher, so
        each is checked first; ``start`` is a ``$param`` bind.
        """
        if direction not in ("in", "out"):  # the Literal is only checked statically
            raise ValueError(f"direction must be 'in' or 'out'; got {direction!r}")
        lhs, rhs = ("<-", "-") if direction == "in" else ("-", "->")
        ns = self._ns
        bound = max_depth if max_depth is not None else _DEPTH_CEILING
        if bound < 0:
            raise ValueError(f"max_depth must be non-negative; got {bound}")
        if not edge_types:  # would compile to the malformed pattern `[:* ...]`
            raise ValueError("traverse requires at least one edge type")
        for edge_type in edge_types:
            if str(edge_type) not in EDGE_ENDPOINTS:
                raise ValueError(f"unknown edge type for traverse: {edge_type!r}")
        rels = "|".join(f"{ns}_{edge_type}" for edge_type in edge_types)
        node = f"{ns}_BeliefState"
        pk = _PK_BY_LABEL["BeliefState"]
        if bound == 0:
            # `*1..0` is not a valid range. Nothing is reached, and start is on the frontier
            # if it has any neighbour in the walked direction.
            has_neighbour = bool(
                self._rows(
                    self._exec(
                        f"MATCH (a:{node} {{{pk}: $start}}){lhs}[:{rels}]{rhs}() RETURN a LIMIT 1",
                        {"start": str(start)},
                    )
                )
            )
            return frozenset(), frozenset({str(start)}) if has_neighbour else frozenset()
        cypher = (
            f"MATCH p=(a:{node} {{{pk}: $start}})"
            f"{lhs}[:{rels}* SHORTEST 1..{bound}]{rhs}(b:{node}) "
            f"WHERE b.{pk} <> $start "
            f"WITH b, min(length(p)) AS d "
            f"RETURN b.{pk} AS state_id, d, "
            f"(d = {bound} AND EXISTS {{ MATCH (b){lhs}[:{rels}]{rhs}() }}) AS at_frontier"
        )
        prior_cap = self._read_var_length_cap()
        lifted = bound > prior_cap
        if lifted:
            self._exec(f"CALL var_length_extend_max_depth={bound}")
        try:
            rows = self._rows(self._exec(cypher, {"start": str(start)}))
        finally:
            if lifted:
                # Put the connection's own cap back. This is a setting, not a write, so it runs
                # even when the walk failed inside a unit of work, which refuses further statements.
                self._conn.execute(f"CALL var_length_extend_max_depth={prior_cap}")
        if max_depth is None and any(r["d"] >= _DEPTH_CEILING for r in rows):
            raise RuntimeError(
                "full-closure traverse hit the internal depth ceiling "
                f"({_DEPTH_CEILING}); the cascade exceeds the adapter's unbounded-walk limit and "
                "cannot be reported as a complete closure (pass an explicit max_depth to bound it)"
            )
        reached = frozenset(str(r["state_id"]) for r in rows)
        frontier = frozenset(str(r["state_id"]) for r in rows if r["at_frontier"])
        return reached, frontier

    @contextlib.contextmanager
    def unit_of_work(self) -> Generator[None]:
        """
        Run the block in one transaction: ``BEGIN``, then ``COMMIT``, or ``ROLLBACK`` on error.

        A unit opened inside another on the same connection joins the outer one's transaction,
        since Ladybug allows one per connection; only the outermost unit commits or rolls back.

        Ladybug may end a transaction at a failed statement, and a statement run after that
        commits on its own. So once anything in a unit has failed, even an error that a block
        caught, every later statement on the connection raises instead of running, and the unit
        rolls back. A block that catches a failure and finishes normally gets a ``RuntimeError``
        saying nothing was committed. The in-memory backend has no such limit: there a caught
        failure only undoes the inner unit it escaped from.

        A failed ``ROLLBACK`` adds a note to the block's error rather than replacing it. A
        statement that fails on the bare connection, outside any backend, can't be seen here;
        if it ends the transaction, Ladybug's own ``COMMIT`` error reports it.
        """
        open_tx = _OPEN.get(self._conn)
        if open_tx is not None:
            try:
                yield
            except BaseException as error:
                if open_tx.failure is None:
                    open_tx.failure = error
                raise
            return
        self._exec("BEGIN TRANSACTION")
        tx = _OPEN[self._conn] = _Transaction()
        try:
            yield
        except BaseException as error:
            del _OPEN[self._conn]
            try:
                self._exec("ROLLBACK")
            except Exception as rollback:
                if _NO_TRANSACTION not in str(rollback):
                    error.add_note(f"The ROLLBACK after it failed too: {rollback}")
            raise
        del _OPEN[self._conn]
        if tx.failure is None:
            self._exec("COMMIT")
            return
        with contextlib.suppress(Exception):  # the failure may already have ended it
            self._exec("ROLLBACK")
        raise RuntimeError(
            "unit of work rolled back, not committed: something failed inside it"
        ) from tx.failure

    def _read_var_length_cap(self) -> int:
        """
        Read the connection's current ``var_length_extend_max_depth``.

        Ladybug returns it as a string from ``CALL current_setting(...)``. If it can't be read,
        fall back to Ladybug's default, :data:`_DEFAULT_HOP_CAP`.
        """
        rows = self._rows(
            self._exec("CALL current_setting('var_length_extend_max_depth') RETURN *")
        )
        if rows and "var_length_extend_max_depth" in rows[0]:
            return int(rows[0]["var_length_extend_max_depth"])
        return _DEFAULT_HOP_CAP

    def _rows(self, result: lb.QueryResult) -> list[dict[str, Any]]:
        """Return a ``QueryResult``'s rows as dicts."""
        # rows_as_dict() gives dict rows; get_all() is typed as the wider list | dict union.
        return [dict(row) for row in result.rows_as_dict().get_all()]

    def _exec(
        self,
        cypher: str,
        parameters: dict[str, Any] | None = None,
    ) -> lb.QueryResult:
        """
        Run one Cypher statement and return its single ``QueryResult``.

        Inside a unit of work where something has already failed, raise instead of running:
        the transaction may be gone, and the statement would commit on its own. A statement
        that fails here marks the open unit, if any, as failed.

        ``Connection.execute`` is typed ``QueryResult | list[QueryResult]``; the list form is
        only for multi-statement scripts, which this adapter never runs.
        """
        tx = _OPEN.get(self._conn)
        if tx is not None and tx.failure is not None:
            raise RuntimeError(
                "a statement in this unit of work already failed, so nothing more runs in it"
            ) from tx.failure
        try:
            result = self._conn.execute(cypher, parameters=parameters or {})
        except Exception as error:
            if tx is not None:
                tx.failure = error
            raise
        if not isinstance(result, lb.QueryResult):
            raise TypeError(
                f"single-statement execute must return one QueryResult; got {type(result)!r}"
            )
        return result

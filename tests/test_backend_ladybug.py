"""
LadybugDB reference-adapter tests — ownership, isolation, bootstrap, and SC4 confirmations.

House style copied from ``test_port_distinct.py`` / ``test_backend_memory.py``: small focused
functions, a docstring naming the requirement/decision ID, and direct ``assert``s with
actionable messages. The whole module is gated on ``pytest.importorskip("ladybug")`` so the
base-install CI job (ladybug ABSENT) skips it cleanly while the full job exercises it.

Task 1: ``test_ownership`` (CONN-01 / R19), ``test_namespace_isolation`` (CONN-02),
``test_namespace_rejects_unsafe`` (D-04 / T-02-01), ``test_bootstrap_idempotent`` (CONN-03).

Task 2 (SC4 confirmations): ``test_five_primitives`` (BACK-02),
``test_upsert_and_edge_idempotent``, ``test_traverse_cycle_safe`` (Pitfall 3),
``test_traverse_unbounded_empty_frontier`` (Pitfall 1), ``test_traverse_bounded_frontier``,
``test_unit_of_work_rollback`` (A2) — port unchanged, SC4 confirmed.
"""

import time

import pytest

from doxastica import InMemoryBackend

lb = pytest.importorskip("ladybug")

from doxastica.backends.ladybug import LadybugBackend  # noqa: E402

# Ladybug maps 8 TiB per database by default, and a test's caught exceptions can keep its
# database alive until the garbage collector runs: a few dozen of those exhaust a 47-bit address
# space ("Buffer manager exception: Mmap ... failed"). 1 GiB is ample for these tests.
_MAPPING = 2**30


def test_ownership() -> None:
    """Injected connections survive ``close()``; self-managed ones are closed (CONN-01 / R19)."""
    # Injected (owns_conn=False): the backend must NOT close the tenant's connection.
    injected_db = lb.Database(max_db_size=_MAPPING)
    injected_conn = lb.Connection(injected_db)
    injected_backend = LadybugBackend(injected_conn, namespace="dx", owns_conn=False)
    injected_backend.close()
    # Still usable after close() — proves the injected handle was left open (R19).
    injected_conn.execute("RETURN 1 AS one")

    # Self-managed (owns_conn=True via open()): the backend owns and closes its connection.
    owned_backend = LadybugBackend.open(":memory:", namespace="dx")
    owned_conn = owned_backend._conn  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    owned_db = owned_backend._db  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    owned_backend.close()
    with pytest.raises(RuntimeError, match="closed"):
        owned_conn.execute("RETURN 1 AS one")
    # ...and the database it created, not left for the garbage collector.
    assert owned_db is not None
    assert owned_db.is_closed
    owned_backend.close()  # a second close is a no-op


def test_namespace_isolation() -> None:
    """Two namespaces coexist in one DB with no cross-reads (CONN-02)."""
    db = lb.Database(max_db_size=_MAPPING)
    conn_a = lb.Connection(db)
    conn_b = lb.Connection(db)
    backend_a = LadybugBackend(conn_a, namespace="a", owns_conn=False)
    backend_b = LadybugBackend(conn_b, namespace="b", owns_conn=False)

    # Write a node into each namespace's own BeliefState table.
    conn_a.execute("MERGE (n:a_BeliefState {state_id:$id})", parameters={"id": "in_a"})
    conn_b.execute("MERGE (n:b_BeliefState {state_id:$id})", parameters={"id": "in_b"})

    res_a = conn_a.execute("MATCH (n:a_BeliefState) RETURN n.state_id AS s")
    res_b = conn_b.execute("MATCH (n:b_BeliefState) RETURN n.state_id AS s")
    ids_a = [r["s"] for r in res_a.rows_as_dict().get_all()]
    ids_b = [r["s"] for r in res_b.rows_as_dict().get_all()]
    assert ids_a == ["in_a"], f"namespace 'a' must see only its own node; got {ids_a}"
    assert ids_b == ["in_b"], f"namespace 'b' must see only its own node; got {ids_b}"
    # The closed subgraphs do not bleed: namespace 'a' has no row written under 'b'.
    assert "in_b" not in ids_a, "namespaces must not cross-read"

    backend_a.close()
    backend_b.close()


@pytest.mark.parametrize("bad", ["has space", "with'quote", "with-hyphen", "1leading_digit", ""])
def test_namespace_rejects_unsafe(bad: str) -> None:
    """An unsafe namespace raises ValueError BEFORE any DDL runs (D-04 / T-02-01)."""
    conn = lb.Connection(lb.Database(max_db_size=_MAPPING))
    with pytest.raises(ValueError, match="namespace must match"):
        LadybugBackend(conn, namespace=bad, owns_conn=False)


def test_bootstrap_idempotent() -> None:
    """Re-running bootstrap on a shared DB (same namespace) raises no error (CONN-03)."""
    db = lb.Database(max_db_size=_MAPPING)
    conn = lb.Connection(db)
    first = LadybugBackend(conn, namespace="dx", owns_conn=False)
    # Constructing a second backend on the same DB + namespace re-runs CREATE ... IF NOT EXISTS.
    second = LadybugBackend(lb.Connection(db), namespace="dx", owns_conn=False)
    assert first is not second  # both constructed without error — the bootstrap is idempotent.


def _memory() -> LadybugBackend:
    """A throwaway in-memory backend over a bounded mapping (see :data:`_MAPPING`)."""
    return LadybugBackend(
        lb.Connection(lb.Database(max_db_size=_MAPPING)), namespace="dx", owns_conn=True
    )


def _ids(rows: list[dict[str, object]]) -> list[str]:
    """Return the sorted ``state_id``s of a row list for order-independent assertions."""
    return sorted(str(r["state_id"]) for r in rows)


def test_five_primitives() -> None:
    """upsert, add_edge, match_nodes, traverse work end-to-end over LadybugDB (BACK-02)."""
    be = _memory()
    be.upsert_node("BeliefState", "s1", {"status": "active"})
    be.upsert_node("BeliefState", "s2", {"status": "active"})
    be.add_edge("DEPENDS_ON", "s1", "s2")

    matched = be.match_nodes("BeliefState", {"state_id": "s1"})
    assert _ids(matched) == ["s1"], f"match_nodes must find s1 by its primary id; got {matched}"
    assert matched[0]["status"] == "active", "match_nodes returns the stored props (D-04)"

    reached, _ = be.traverse("s1", frozenset({"DEPENDS_ON"}), None)
    assert sorted(reached) == ["s2"], f"traverse from s1 must reach s2; got {reached}"
    be.close()


def test_upsert_and_edge_idempotent() -> None:
    """Double upsert = 1 node; double add_edge = 1 edge (BACK-02; MERGE, not CREATE)."""
    be = _memory()
    be.upsert_node("BeliefState", "s1", {"status": "active"})
    be.upsert_node("BeliefState", "s1", {"status": "retracted"})  # re-upsert SET-updates props
    rows = be.match_nodes("BeliefState", {})
    assert _ids(rows) == ["s1"], f"double upsert must yield one node; got {rows}"
    assert rows[0]["status"] == "retracted", "re-upsert must SET-update props"

    be.upsert_node("BeliefState", "s2", {})
    be.add_edge("DEPENDS_ON", "s1", "s2")
    be.add_edge("DEPENDS_ON", "s1", "s2")  # idempotent
    reached, _ = be.traverse("s1", frozenset({"DEPENDS_ON"}), None)
    assert sorted(reached) == ["s2"], (
        f"double add_edge must not duplicate the successor; got {reached}"
    )
    be.close()


def test_traverse_cycle_safe() -> None:
    """A 3-node cycle terminates with the de-duplicated reachable set (SC4 / Pitfall 3)."""
    be = _memory()
    for nid in ("a", "b", "c"):
        be.upsert_node("BeliefState", nid, {})
    be.add_edge("DEPENDS_ON", "a", "b")
    be.add_edge("DEPENDS_ON", "b", "c")
    be.add_edge("DEPENDS_ON", "c", "a")  # closes the cycle
    reached, frontier = be.traverse("a", frozenset({"DEPENDS_ON"}), None)
    assert sorted(reached) == ["b", "c"], (
        f"a cycle traverse returns the reachable set without start; got {reached}"
    )
    assert frontier == frozenset(), "unbounded traverse has an empty frontier"
    be.close()


def test_traverse_unbounded_empty_frontier() -> None:
    """``max_depth=None`` returns the full closure with an EMPTY frontier (SC4 / Pitfall 1)."""
    be = _memory()
    for nid in ("a", "b", "c", "d"):
        be.upsert_node("BeliefState", nid, {})
    be.add_edge("DEPENDS_ON", "a", "b")
    be.add_edge("DEPENDS_ON", "b", "c")
    be.add_edge("DEPENDS_ON", "c", "d")
    reached, frontier = be.traverse("a", frozenset({"DEPENDS_ON"}), None)
    assert sorted(reached) == ["b", "c", "d"], (
        f"unbounded traverse must return the full closure (cap raised); got {reached}"
    )
    assert frontier == frozenset(), "unbounded traverse has an empty frontier"
    be.close()


def test_traverse_bounded_frontier() -> None:
    """A chain longer than ``max_depth`` yields the boundary frontier (SC4)."""
    be = _memory()
    for nid in ("a", "b", "c", "d"):
        be.upsert_node("BeliefState", nid, {})
    be.add_edge("DEPENDS_ON", "a", "b")
    be.add_edge("DEPENDS_ON", "b", "c")
    be.add_edge("DEPENDS_ON", "c", "d")
    reached, frontier = be.traverse("a", frozenset({"DEPENDS_ON"}), 2)
    assert sorted(reached) == ["b", "c"], (
        f"bounded traverse returns nodes within max_depth; got {reached}"
    )
    assert frontier == frozenset({"c"}), (
        f"frontier = node at exactly max_depth with an unexpanded successor; got {frontier}"
    )
    be.close()


def test_upsert_scope_and_belief_use_their_own_pk() -> None:
    """Scope/Belief upsert+match on their real PK columns, not a hardcoded state_id (CR-01)."""
    be = _memory()
    # Scope's PK is `scope_id`; Belief's is `belief_id`. Before CR-01 these MERGEd on a
    # non-existent `state_id` column and errored (or silently lost the PK uniqueness guarantee).
    be.upsert_node("Scope", "world", {"is_world": True})
    be.upsert_node("Scope", "world", {"is_world": True})  # idempotent on the real PK
    be.upsert_node("Belief", "b1", {})

    scopes = sorted(str(r["scope_id"]) for r in be.match_nodes("Scope", {}))
    assert scopes == ["world"], f"double Scope upsert must yield one node on scope_id; got {scopes}"
    beliefs = sorted(str(r["belief_id"]) for r in be.match_nodes("Belief", {}))
    assert beliefs == ["b1"], f"Belief upsert keys on belief_id; got {beliefs}"
    be.close()


def test_upsert_tolerates_pk_in_props() -> None:
    """Passing the PK inside props is safe — it is the merge key, never re-SET (WR-01)."""
    be = _memory()
    # Before WR-01 this raised: `SET n.state_id = $p0` re-SETs the merge key. Now the PK is
    # excluded from the SET loop, so the call (and a re-upsert) succeed.
    be.upsert_node("BeliefState", "s1", {"state_id": "s1", "status": "active"})
    be.upsert_node("BeliefState", "s1", {"state_id": "s1", "status": "retracted"})
    rows = be.match_nodes("BeliefState", {})
    assert _ids(rows) == ["s1"], f"PK-in-props re-upsert must stay one node; got {rows}"
    assert rows[0]["status"] == "retracted", "non-PK props still SET-update on re-upsert"
    be.close()


def test_traverse_max_depth_zero() -> None:
    """max_depth=0 reaches nothing; start is the frontier iff it has an out-edge (WR-02)."""
    be = _memory()
    be.upsert_node("BeliefState", "a", {})
    be.upsert_node("BeliefState", "b", {})
    be.add_edge("DEPENDS_ON", "a", "b")
    reached, frontier = be.traverse("a", frozenset({"DEPENDS_ON"}), 0)
    assert reached == frozenset(), f"max_depth=0 reaches nothing; got {reached}"
    assert frontier == frozenset({"a"}), (
        f"start sits at the bound with unexpanded successor b; got {frontier}"
    )

    # A node with no out-edge is NOT on the max_depth=0 frontier.
    reached2, frontier2 = be.traverse("b", frozenset({"DEPENDS_ON"}), 0)
    assert reached2 == frozenset() and frontier2 == frozenset(), (
        f"a node with no out-edge has empty reached+frontier at max_depth=0; "
        f"got {reached2}, {frontier2}"
    )
    be.close()


def test_traverse_negative_depth_raises_valueerror() -> None:
    """A negative max_depth raises ValueError (WR-03: a real raise survives python -O)."""
    be = _memory()
    be.upsert_node("BeliefState", "a", {})
    with pytest.raises(ValueError, match="max_depth must be non-negative"):
        be.traverse("a", frozenset({"DEPENDS_ON"}), -1)
    be.close()


def test_unit_of_work_rollback() -> None:
    """A write inside a ``unit_of_work`` that raises is discarded (A2 / BACK-02)."""
    be = _memory()
    be.upsert_node("BeliefState", "a", {})
    with pytest.raises(RuntimeError, match="boom"), be.unit_of_work():
        be.upsert_node("BeliefState", "b", {})
        be.add_edge("DEPENDS_ON", "a", "b")
        raise RuntimeError("boom")
    assert _ids(be.match_nodes("BeliefState", {})) == ["a"], (
        "writes inside a failed unit_of_work must be rolled back"
    )
    reached, _ = be.traverse("a", frozenset({"DEPENDS_ON"}), None)
    assert reached == frozenset(), "edges written in a failed unit_of_work must be rolled back"
    be.close()


_DUPLICATE = "CREATE (n:dx_BeliefState {state_id:'a'})"


@pytest.mark.parametrize(
    ("statement", "failure"),
    [
        (_DUPLICATE, "duplicated primary key"),
        ("RETURN 1/0", "Divide by zero"),
        ("NOT CYPHER", "Parser exception"),
    ],
)
def test_unit_of_work_reports_the_failure_not_the_rollback(statement: str, failure: str) -> None:
    """A failed statement is the error raised, not the ROLLBACK after it, and nothing is kept."""
    be = _memory()
    be.upsert_node("BeliefState", "a", {})
    with pytest.raises(RuntimeError, match=failure) as raised, be.unit_of_work():
        be.upsert_node("BeliefState", "b", {})
        be._exec(statement)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    assert not getattr(raised.value, "__notes__", [])
    assert _ids(be.match_nodes("BeliefState", {})) == ["a"]
    with be.unit_of_work():
        be.upsert_node("BeliefState", "c", {})
    assert _ids(be.match_nodes("BeliefState", {})) == ["a", "c"]
    be.close()


@pytest.mark.parametrize(
    ("statement", "parameters", "failure"),
    [
        (_DUPLICATE, None, "duplicated primary key"),
        ("RETURN 1/0", None, "Divide by zero"),
        ("NOT CYPHER", None, "Parser exception"),
        ("CREATE (n:dx_BeliefState {state_id:$x})", {"x": object()}, "Unknown parameter type"),
        ("CREATE (n:dx_BeliefState {state_id:$x})", {"x": 2**70}, "Unable to cast"),
    ],
)
def test_unit_of_work_runs_nothing_after_a_failure_it_caught(
    statement: str,
    parameters: dict[str, object] | None,
    failure: str,
) -> None:
    """
    After a caught failure the unit refuses every statement and keeps none of its writes.

    Ladybug ends the transaction at some failures and not others; either way, a write after it
    must not commit on its own.
    """
    be = _memory()
    be.upsert_node("BeliefState", "a", {})
    with pytest.raises(RuntimeError, match="already failed") as raised, be.unit_of_work():
        be.upsert_node("BeliefState", "b", {})
        with pytest.raises(RuntimeError, match=failure):
            be._exec(statement, parameters)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        be.upsert_node("BeliefState", "c", {})
    assert failure in str(raised.value.__cause__)
    assert _ids(be.match_nodes("BeliefState", {})) == ["a"]
    be.close()


def test_unit_of_work_that_finishes_after_a_caught_failure_rolls_back() -> None:
    """A block that catches a failure and finishes is told nothing was committed."""
    be = _memory()
    with pytest.raises(RuntimeError, match="not committed") as raised, be.unit_of_work():
        be.upsert_node("BeliefState", "a", {})
        with pytest.raises(RuntimeError, match="Parser exception"):
            be._exec("NOT CYPHER")  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    assert "Parser exception" in str(raised.value.__cause__)
    assert _ids(be.match_nodes("BeliefState", {})) == []
    with be.unit_of_work():  # the connection is usable again
        be.upsert_node("BeliefState", "b", {})
    assert _ids(be.match_nodes("BeliefState", {})) == ["b"]
    be.close()


@pytest.mark.parametrize("cause", ["from", "context", "none"])
def test_unit_of_work_reports_a_wrapped_failure_silently(cause: str) -> None:
    """However the block wraps the failure, its own error is raised, with no note."""
    be = _memory()
    with pytest.raises(LookupError) as raised, be.unit_of_work():
        try:
            be._exec("RETURN 1/0")  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        except RuntimeError as failure:
            if cause == "from":
                raise LookupError("wrapped") from failure
            if cause == "none":
                raise LookupError("wrapped") from None
            raise LookupError("wrapped")  # noqa: B904
    assert not getattr(raised.value, "__notes__", [])
    be.close()


def test_unit_of_work_stops_every_backend_on_its_connection_after_a_failure() -> None:
    """Tenants share the connection and its transaction, so a failure in one stops the other."""
    db = lb.Database(max_db_size=_MAPPING)
    conn = lb.Connection(db)
    a = LadybugBackend(conn, namespace="a", owns_conn=False)
    b = LadybugBackend(conn, namespace="b", owns_conn=False)
    with pytest.raises(RuntimeError, match="already failed"), a.unit_of_work():
        b.upsert_node("BeliefState", "x", {})
        with pytest.raises(RuntimeError, match="Divide by zero"):
            a._exec("RETURN 1/0")  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        b.upsert_node("BeliefState", "c", {})
    assert _ids(b.match_nodes("BeliefState", {})) == []


def test_unit_of_work_inside_another_joins_its_transaction() -> None:
    """An inner unit commits with the outer one, and is undone if the outer one fails."""
    be = _memory()
    with be.unit_of_work():
        with be.unit_of_work():
            be.upsert_node("BeliefState", "a", {})
        be.upsert_node("BeliefState", "b", {})
    assert _ids(be.match_nodes("BeliefState", {})) == ["a", "b"]
    with pytest.raises(RuntimeError, match="boom"), be.unit_of_work():
        with be.unit_of_work():
            be.upsert_node("BeliefState", "c", {})
        raise RuntimeError("boom")
    assert _ids(be.match_nodes("BeliefState", {})) == ["a", "b"]
    be.close()


def test_unit_of_work_does_not_commit_after_an_inner_unit_failed() -> None:
    """An inner unit's writes can't be undone alone, so its caught failure stops the outer one."""
    be = _memory()
    with pytest.raises(RuntimeError, match="not committed") as raised, be.unit_of_work():
        be.upsert_node("BeliefState", "a", {})
        with pytest.raises(ValueError, match="inner"), be.unit_of_work():
            be.upsert_node("BeliefState", "b", {})
            raise ValueError("inner")
    assert isinstance(raised.value.__cause__, ValueError)
    assert _ids(be.match_nodes("BeliefState", {})) == []
    be.close()


def test_unit_of_work_reports_a_failure_on_the_bare_connection_at_commit() -> None:
    """A failure outside any backend can't be seen, but Ladybug's COMMIT error still surfaces."""
    be = _memory()
    with (
        pytest.raises(RuntimeError, match="No active transaction for COMMIT"),
        be.unit_of_work(),
        pytest.raises(RuntimeError, match="Divide by zero"),
    ):
        be._conn.execute("RETURN 1/0")  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    be.close()


def test_open_closes_what_it_opened_when_the_backend_fails() -> None:
    """A bad namespace leaves no database open behind a backend nobody can close."""
    opened: list[object] = []
    real = lb.Database

    def tracked(*args: object, **kwargs: object) -> object:
        db = real(*args, **kwargs)
        opened.append(db)
        return db

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lb, "Database", tracked)
        with pytest.raises(ValueError, match="namespace must match"):
            LadybugBackend.open(":memory:", namespace="bad-ns")
    [db] = opened
    assert db.is_closed  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]


def test_open_closes_the_database_when_the_connection_fails() -> None:
    """A connection that can't be opened leaves no database open either."""
    opened: list[object] = []
    real = lb.Database

    def tracked(*args: object, **kwargs: object) -> object:
        db = real(*args, **kwargs)
        opened.append(db)
        return db

    def refused(_db: object) -> object:
        raise RuntimeError("no connection")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lb, "Database", tracked)
        patch.setattr(lb, "Connection", refused)
        with pytest.raises(RuntimeError, match="no connection"):
            LadybugBackend.open(":memory:")
    [db] = opened
    assert db.is_closed  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]


def test_open_closes_the_database_when_the_backend_and_the_connection_close_fail() -> None:
    """A bad namespace, then a connection that won't close: the database still closes."""
    opened: list[object] = []
    real_database, real_connection = lb.Database, lb.Connection

    def tracked(*args: object, **kwargs: object) -> object:
        db = real_database(*args, **kwargs)
        opened.append(db)
        return db

    class Sticky:
        def __init__(self, db: object) -> None:
            self.real = real_connection(db)  # pyright: ignore[reportArgumentType]

        def close(self) -> None:
            self.real.close()
            raise RuntimeError("stuck")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lb, "Database", tracked)
        patch.setattr(lb, "Connection", Sticky)
        with pytest.raises(RuntimeError, match="stuck") as raised:
            LadybugBackend.open(":memory:", namespace="bad-ns")
    assert isinstance(raised.value.__context__, ValueError)
    [db] = opened
    assert db.is_closed  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]


def test_close_closes_the_database_when_the_connection_wont_close() -> None:
    """A connection that fails to close still leaves the database closed."""
    be = LadybugBackend.open(":memory:")
    real = be._conn  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    class Stuck:
        def close(self) -> None:
            real.close()  # closed for real, before its database, then reported stuck
            raise RuntimeError("stuck")

    be._conn = Stuck()  # pyright: ignore[reportAttributeAccessIssue, reportPrivateUsage]  # noqa: SLF001
    with pytest.raises(RuntimeError, match="stuck"):
        be.close()
    assert be._db is not None  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    assert be._db.is_closed  # noqa: SLF001  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue, reportUnknownMemberType]


def test_unit_of_work_notes_a_rollback_that_fails() -> None:
    """A ROLLBACK that fails for another reason is noted on the block's error, not raised."""
    be = _memory()
    with pytest.raises(RuntimeError, match="boom") as raised, be.unit_of_work():
        be._conn.close()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        raise RuntimeError("boom")
    assert any("ROLLBACK after it failed too" in note for note in raised.value.__notes__)


def test_unit_of_work_persists_on_success() -> None:
    """A ``unit_of_work`` that completes normally commits its writes (BACK-02)."""
    be = _memory()
    with be.unit_of_work():
        be.upsert_node("BeliefState", "a", {})
    assert _ids(be.match_nodes("BeliefState", {})) == ["a"]
    be.close()


def test_deep_walk_that_fails_in_a_unit_of_work_restores_the_cap() -> None:
    """A deep walk that fails inside a unit raises its own error and leaves the cap as it was."""
    be = _memory()
    be.upsert_node("BeliefState", "a", {})
    real = be._conn.execute  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    def failing(cypher: str, parameters: dict[str, object] | None = None) -> object:
        if cypher.startswith("MATCH p="):
            raise RuntimeError("walk failed")
        return real(cypher, parameters=parameters or {})

    be._conn.execute = failing  # pyright: ignore[reportAttributeAccessIssue, reportPrivateUsage]  # noqa: SLF001
    with pytest.raises(RuntimeError, match="walk failed"), be.unit_of_work():
        be.traverse("a", frozenset({"DEPENDS_ON"}), None)
    be._conn.execute = real  # pyright: ignore[reportAttributeAccessIssue, reportPrivateUsage]  # noqa: SLF001
    assert be._read_var_length_cap() == 30  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    be.close()


def test_traverse_of_a_dense_graph_does_not_enumerate_its_paths() -> None:
    """
    A walk over a densely connected graph finishes quickly, with the in-memory distances.

    Eight layers of five states, each joined to every state of the next layer, hold 5**8
    paths from the root: a walk that enumerates paths to find each node's shortest one does
    not finish in reasonable time, while one that finds shortest paths directly takes
    milliseconds.
    """
    layers, width = 8, 5
    be = _memory()
    oracle = InMemoryBackend()
    for store in (be, oracle):
        store.upsert_node("BeliefState", "root", {})
        for layer in range(layers):
            for i in range(width):
                store.upsert_node("BeliefState", f"{layer}_{i}", {})
        for i in range(width):
            store.add_edge("DEPENDS_ON", "root", f"0_{i}")
        for layer in range(layers - 1):
            for i in range(width):
                for j in range(width):
                    store.add_edge("DEPENDS_ON", f"{layer}_{i}", f"{layer + 1}_{j}")
        store.add_edge("DEPENDS_ON", f"{layers - 1}_0", "root")  # and back round
    for depth in (3, None):
        started = time.monotonic()
        walked = be.traverse("root", frozenset({"DEPENDS_ON"}), depth)
        assert time.monotonic() - started < 10, f"the walk to depth {depth} took too long"
        assert walked == oracle.traverse("root", frozenset({"DEPENDS_ON"}), depth)
    be.close()

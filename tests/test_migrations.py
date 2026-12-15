from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from approval_gate.clock import ManualClock
from approval_gate.models import Quorum, Status
from approval_gate.stores import SqliteStore
from approval_gate.stores.sqlite import SCHEMA_VERSION

from support import StoreHarness

DIGEST = hashlib.sha256(b"{}").hexdigest()

_V1_SCHEMA = """
CREATE TABLE requests (
    id             TEXT PRIMARY KEY,
    workflow_id    TEXT NOT NULL,
    dedupe_key     TEXT,
    status         TEXT NOT NULL
                   CHECK (status IN ('pending','approved','rejected','expired','cancelled')),
    action_json    TEXT NOT NULL,
    action_digest  TEXT NOT NULL,
    summary        TEXT NOT NULL,
    requested_by   TEXT NOT NULL,
    created_at_ms  INTEGER NOT NULL,
    expires_at_ms  INTEGER NOT NULL,
    version        INTEGER NOT NULL DEFAULT 0,
    CHECK (expires_at_ms > created_at_ms)
);

CREATE UNIQUE INDEX ux_requests_pending_dedupe
    ON requests(workflow_id, dedupe_key)
    WHERE status = 'pending' AND dedupe_key IS NOT NULL;

CREATE TABLE transitions (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id          TEXT NOT NULL UNIQUE
                        REFERENCES requests(id)
                        ON DELETE RESTRICT ON UPDATE RESTRICT,
    from_status         TEXT NOT NULL CHECK (from_status = 'pending'),
    to_status           TEXT NOT NULL,
    actor               TEXT NOT NULL,
    reason              TEXT,
    at_ms               INTEGER NOT NULL,
    idempotency_key     TEXT,
    request_fingerprint TEXT
);

CREATE TRIGGER requests_immutable_fields
BEFORE UPDATE OF id, workflow_id, dedupe_key, action_json, action_digest,
                 summary, requested_by, created_at_ms, expires_at_ms
ON requests
BEGIN
    SELECT RAISE(ABORT, 'immutable request field');
END;

CREATE TRIGGER transitions_validate_insert
BEFORE INSERT ON transitions
BEGIN
    SELECT RAISE(ABORT, 'request status must match transition')
    WHERE NOT EXISTS (
        SELECT 1 FROM requests
        WHERE id = NEW.request_id AND status = NEW.to_status
    );
END;

PRAGMA user_version = 1;
"""


@contextmanager
def connection(path: Path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()


def make_v1_database(path: Path) -> None:
    with connection(path) as conn:
        conn.executescript(_V1_SCHEMA)
        conn.execute(
            """
            INSERT INTO requests (
                id, workflow_id, dedupe_key, status, action_json,
                action_digest, summary, requested_by, created_at_ms,
                expires_at_ms, version
            ) VALUES ('legacy-pending', 'wf_1', NULL, 'pending', '{}', ?,
                      'legacy pending', 'agent:planner', 1000, 2000, 0)
            """,
            (DIGEST,),
        )
        conn.execute(
            """
            INSERT INTO requests (
                id, workflow_id, dedupe_key, status, action_json,
                action_digest, summary, requested_by, created_at_ms,
                expires_at_ms, version
            ) VALUES ('legacy-approved', 'wf_1', NULL, 'approved', '{}', ?,
                      'legacy approved', 'agent:planner', 1000, 2000, 1)
            """,
            (DIGEST,),
        )
        conn.execute(
            """
            INSERT INTO transitions (
                request_id, from_status, to_status, actor, reason, at_ms,
                idempotency_key, request_fingerprint
            ) VALUES ('legacy-approved', 'pending', 'approved',
                      'alice@corp', 'legacy decision', 1500,
                      'legacy-key', ?)
            """,
            ("a" * 64,),
        )


def test_v1_database_is_migrated_in_place(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    make_v1_database(path)
    clock = ManualClock(1_000_000)

    store = SqliteStore(path, clock=clock)
    try:
        with connection(path) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'",
                )
            }
        assert version == SCHEMA_VERSION == 2
        assert {"requests", "transitions", "votes", "request_approvers"} <= tables

        pending = store.get("legacy-pending")
        assert pending is not None
        assert pending.status is Status.PENDING
        assert pending.quorum == Quorum()
        assert pending.approvals_count == 0
        assert pending.rejections_count == 0

        approved = store.get("legacy-approved")
        assert approved is not None
        assert approved.status is Status.APPROVED
        outcome = store.outcome("legacy-approved")
        assert outcome is not None
        assert outcome.actor == "alice@corp"
        assert store.list_votes("legacy-approved") == ()
        assert store.list_votes("legacy-pending") == ()
    finally:
        store.close()

    # Reopening a migrated database is idempotent.
    reopened = SqliteStore(path, clock=clock)
    try:
        assert reopened.get("legacy-pending") is not None
    finally:
        reopened.close()


def test_migrated_database_supports_quorum_and_votes(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    make_v1_database(path)
    clock = ManualClock(1_000_000)
    store = SqliteStore(path, clock=clock)
    try:
        harness = StoreHarness(store=store, clock=clock)
        request = harness.propose(
            quorum=Quorum(
                required=2,
                approvers=("alice@corp", "bob@corp", "carol@corp"),
            ),
        ).request
        first = harness.respond(
            request.id,
            operation=_approve(),
            actor="alice@corp",
            idempotency_key="alice-1",
        )
        assert first.kind.value == "vote_recorded"
        second = harness.respond(
            request.id,
            operation=_approve(),
            actor="bob@corp",
            idempotency_key="bob-1",
        )
        assert second.kind.value == "applied"
        assert store.get(request.id).status is Status.APPROVED
        assert [vote.actor for vote in store.list_votes(request.id)] == [
            "alice@corp",
            "bob@corp",
        ]
    finally:
        store.close()


def test_migration_installs_v2_append_only_and_quorum_triggers(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy.sqlite3"
    make_v1_database(path)
    clock = ManualClock(1_000_000)
    store = SqliteStore(path, clock=clock)
    store.close()

    with connection(path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE requests SET summary = 'changed' WHERE id = ?",
                ("legacy-pending",),
            )
        with pytest.raises(sqlite3.IntegrityError, match="approval requires"):
            conn.execute(
                """
                UPDATE requests SET status = 'approved', version = version + 1
                WHERE id = 'legacy-pending'
                """,
            )
            conn.execute(
                """
                INSERT INTO transitions (
                    request_id, from_status, to_status, actor, reason, at_ms,
                    idempotency_key, request_fingerprint
                ) VALUES ('legacy-pending', 'pending', 'approved',
                          'alice@corp', NULL, 1001, 'new-key', ?)
                """,
                ("b" * 64,),
            )


def test_policy_actor_bypasses_human_quorum_after_migration(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy.sqlite3"
    make_v1_database(path)
    clock = ManualClock(1_000_000)
    store = SqliteStore(path, clock=clock)
    try:
        harness = StoreHarness(store=store, clock=clock)
        from approval_gate.stores import AutoApproval

        result = harness.propose(
            quorum=Quorum(
                required=2,
                approvers=("alice@corp", "bob@corp"),
            ),
            auto_approval=AutoApproval(rule_id="demo", reason="demo rule"),
        )
        assert result.request.status is Status.APPROVED
        assert result.transitions[0].actor == "system:policy"
        with connection(path) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM votes WHERE request_id = ?",
                (result.request.id,),
            ).fetchone()[0]
        assert count == 0
    finally:
        store.close()


def test_unsupported_schema_version_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "future.sqlite3"
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA user_version = 3")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="unsupported schema version"):
        SqliteStore(path, clock=ManualClock(1_000_000))


def _approve():
    from approval_gate.state import Event

    return Event.APPROVE

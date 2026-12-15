"""Versioned schema migrations for the SQLite store."""

from __future__ import annotations

import sqlite3

from .base import POLICY_ACTOR

__all__ = ["migrate_1_to_2"]

_V1_TO_V2_UPGRADE = (
    """
    ALTER TABLE requests
    ADD COLUMN quorum_m INTEGER NOT NULL DEFAULT 1 CHECK (quorum_m >= 1)
    """,
    """
    CREATE TABLE request_approvers (
        request_id TEXT NOT NULL
                   REFERENCES requests(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        actor      TEXT NOT NULL,
        ordinal    INTEGER NOT NULL CHECK (ordinal >= 0),
        PRIMARY KEY (request_id, actor),
        UNIQUE (request_id, ordinal),
        CHECK (length(actor) > 0),
        CHECK (actor NOT GLOB 'system:*')
    )
    """,
    """
    CREATE TABLE votes (
        seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
        request_id          TEXT NOT NULL
                            REFERENCES requests(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        actor               TEXT NOT NULL,
        vote                TEXT NOT NULL CHECK (vote IN ('approve','reject')),
        at_ms               INTEGER NOT NULL,
        reason              TEXT,
        idempotency_key     TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        UNIQUE (request_id, actor),
        UNIQUE (request_id, idempotency_key),
        CHECK (length(actor) > 0),
        CHECK (actor NOT GLOB 'system:*'),
        CHECK (length(idempotency_key) BETWEEN 1 AND 200),
        CHECK (length(request_fingerprint) = 64
               AND request_fingerprint NOT GLOB '*[^0-9a-f]*')
    )
    """,
    "CREATE INDEX ix_votes_request_vote ON votes(request_id, vote)",
    "DROP TRIGGER requests_immutable_fields",
    """
    CREATE TRIGGER requests_immutable_fields
    BEFORE UPDATE OF id, workflow_id, dedupe_key, action_json, action_digest,
                     summary, requested_by, created_at_ms, expires_at_ms,
                     quorum_m
    ON requests
    BEGIN
        SELECT RAISE(ABORT, 'immutable request field');
    END
    """,
    "DROP TRIGGER transitions_validate_insert",
    """
    CREATE TRIGGER transitions_validate_insert
    BEFORE INSERT ON transitions
    BEGIN
        SELECT RAISE(ABORT, 'transition already exists')
        WHERE EXISTS (
            SELECT 1 FROM transitions WHERE request_id = NEW.request_id
        );

        SELECT RAISE(ABORT, 'only pending requests can transition')
        WHERE NEW.from_status <> 'pending';

        SELECT RAISE(ABORT, 'invalid terminal status')
        WHERE NEW.to_status NOT IN ('approved','rejected','expired','cancelled');

        SELECT RAISE(ABORT, 'request status must match transition')
        WHERE NOT EXISTS (
            SELECT 1 FROM requests
            WHERE id = NEW.request_id AND status = NEW.to_status
        );

        SELECT RAISE(ABORT, 'user transition at or after deadline')
        WHERE NEW.to_status IN ('approved','rejected','cancelled')
          AND NEW.at_ms >= (
              SELECT expires_at_ms FROM requests WHERE id = NEW.request_id
          );

        SELECT RAISE(ABORT, 'expiry before deadline')
        WHERE NEW.to_status = 'expired'
          AND NEW.at_ms < (
              SELECT expires_at_ms FROM requests WHERE id = NEW.request_id
          );

        SELECT RAISE(ABORT, 'expiry must be system-generated')
        WHERE NEW.to_status = 'expired'
          AND (NEW.actor <> 'system:expiry'
               OR NEW.idempotency_key IS NOT NULL
               OR NEW.request_fingerprint IS NOT NULL);

        SELECT RAISE(ABORT, 'user transition needs key and fingerprint')
        WHERE NEW.to_status IN ('approved','rejected','cancelled')
          AND (NEW.idempotency_key IS NULL OR NEW.request_fingerprint IS NULL);

        SELECT RAISE(ABORT, 'invalid actor for user transition')
        WHERE NEW.to_status IN ('approved','rejected','cancelled')
          AND NEW.actor = 'system:expiry';

        SELECT RAISE(ABORT, 'approval requires quorum')
        WHERE NEW.to_status = 'approved'
          AND NEW.actor <> '%s'
          AND (
              SELECT COUNT(*) FROM votes
              WHERE request_id = NEW.request_id AND vote = 'approve'
          ) < (
              SELECT quorum_m FROM requests WHERE id = NEW.request_id
          );
    END
    """ % POLICY_ACTOR,
    """
    CREATE TRIGGER request_approvers_validate_insert
    BEFORE INSERT ON request_approvers
    WHEN NOT EXISTS (
        SELECT 1 FROM requests
        WHERE id = NEW.request_id AND status = 'pending'
    )
    BEGIN
        SELECT RAISE(ABORT, 'approvers can only be added to pending requests');
    END
    """,
    """
    CREATE TRIGGER request_approvers_no_update
    BEFORE UPDATE ON request_approvers
    BEGIN
        SELECT RAISE(ABORT, 'request approvers are immutable');
    END
    """,
    """
    CREATE TRIGGER request_approvers_no_delete
    BEFORE DELETE ON request_approvers
    BEGIN
        SELECT RAISE(ABORT, 'request approvers are immutable');
    END
    """,
    """
    CREATE TRIGGER votes_no_update
    BEFORE UPDATE ON votes
    BEGIN
        SELECT RAISE(ABORT, 'votes are append-only');
    END
    """,
    """
    CREATE TRIGGER votes_no_delete
    BEFORE DELETE ON votes
    BEGIN
        SELECT RAISE(ABORT, 'votes are append-only');
    END
    """,
    """
    CREATE TRIGGER votes_validate_insert
    BEFORE INSERT ON votes
    BEGIN
        SELECT RAISE(ABORT, 'vote for a missing request')
        WHERE NOT EXISTS (
            SELECT 1 FROM requests WHERE id = NEW.request_id
        );

        SELECT RAISE(ABORT, 'vote on a non-pending request')
        WHERE (
            SELECT status FROM requests WHERE id = NEW.request_id
        ) <> 'pending';

        SELECT RAISE(ABORT, 'vote at or after deadline')
        WHERE NEW.at_ms >= (
            SELECT expires_at_ms FROM requests WHERE id = NEW.request_id
        );

        SELECT RAISE(ABORT, 'vote must be cast by a designated approver')
        WHERE EXISTS (
            SELECT 1 FROM request_approvers WHERE request_id = NEW.request_id
        )
        AND NOT EXISTS (
            SELECT 1 FROM request_approvers
            WHERE request_id = NEW.request_id AND actor = NEW.actor
        );

        SELECT RAISE(ABORT, 'reserved vote actor')
        WHERE NEW.actor GLOB 'system:*';
    END
    """,
)


def migrate_1_to_2(connection: sqlite3.Connection) -> None:
    """Upgrade an open V1 database to schema version 2, in place.

    Existing requests keep ``quorum_m = 1`` and have no approver rows or
    votes, so their legacy single-approver behavior is unchanged.
    """

    for statement in _V1_TO_V2_UPGRADE:
        connection.execute(statement)
    connection.execute("PRAGMA user_version = 2")

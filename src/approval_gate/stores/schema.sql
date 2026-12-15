-- Approval gate schema, version 2.
--
-- Version 2 adds the quorum configuration (requests.quorum_m), the immutable
-- designated approver set (request_approvers), and append-only ballots
-- (votes).  A terminal request still has exactly one row in transitions.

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
    quorum_m       INTEGER NOT NULL DEFAULT 1 CHECK (quorum_m >= 1),
    CHECK (expires_at_ms > created_at_ms),
    CHECK (length(summary) > 0),
    CHECK (length(action_digest) = 64
           AND action_digest NOT GLOB '*[^0-9a-f]*')
);

CREATE UNIQUE INDEX ux_requests_pending_dedupe
    ON requests(workflow_id, dedupe_key)
    WHERE status = 'pending' AND dedupe_key IS NOT NULL;

CREATE INDEX ix_requests_pending_deadline
    ON requests(status, expires_at_ms);

CREATE INDEX ix_requests_workflow
    ON requests(workflow_id, status, created_at_ms);

CREATE TABLE transitions (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id          TEXT NOT NULL UNIQUE
                        REFERENCES requests(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    from_status         TEXT NOT NULL CHECK (from_status = 'pending'),
    to_status           TEXT NOT NULL
                        CHECK (to_status IN ('approved','rejected','expired','cancelled')),
    actor               TEXT NOT NULL,
    reason              TEXT,
    at_ms               INTEGER NOT NULL,
    idempotency_key     TEXT,
    request_fingerprint TEXT,
    CHECK (idempotency_key IS NULL
           OR length(idempotency_key) BETWEEN 1 AND 200),
    CHECK (request_fingerprint IS NULL
           OR (length(request_fingerprint) = 64
               AND request_fingerprint NOT GLOB '*[^0-9a-f]*')),
    CHECK (
        (to_status = 'expired'
         AND idempotency_key IS NULL
         AND request_fingerprint IS NULL)
        OR
        (to_status IN ('approved','rejected','cancelled')
         AND idempotency_key IS NOT NULL
         AND request_fingerprint IS NOT NULL)
    )
);

-- The N designated approvers.  Empty means the legacy "any responder" mode.
CREATE TABLE request_approvers (
    request_id TEXT NOT NULL
               REFERENCES requests(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    actor      TEXT NOT NULL,
    ordinal    INTEGER NOT NULL CHECK (ordinal >= 0),
    PRIMARY KEY (request_id, actor),
    UNIQUE (request_id, ordinal),
    CHECK (length(actor) > 0),
    CHECK (actor NOT GLOB 'system:*')
);

-- One immutable ballot per actor per request.  Votes are audit facts, not
-- terminal transitions; the terminal transition is still in `transitions`.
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
);

CREATE INDEX ix_votes_request_vote ON votes(request_id, vote);

CREATE TRIGGER requests_insert_pending
BEFORE INSERT ON requests
WHEN NEW.status <> 'pending'
BEGIN
    SELECT RAISE(ABORT, 'new requests must be pending');
END;

CREATE TRIGGER requests_no_replace
BEFORE INSERT ON requests
WHEN EXISTS (SELECT 1 FROM requests WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'requests cannot be replaced');
END;

CREATE TRIGGER requests_no_delete
BEFORE DELETE ON requests
BEGIN
    SELECT RAISE(ABORT, 'requests cannot be deleted');
END;

CREATE TRIGGER requests_immutable_fields
BEFORE UPDATE OF id, workflow_id, dedupe_key, action_json, action_digest,
                 summary, requested_by, created_at_ms, expires_at_ms,
                 quorum_m
ON requests
BEGIN
    SELECT RAISE(ABORT, 'immutable request field');
END;

CREATE TRIGGER requests_status_transition
BEFORE UPDATE OF status ON requests
WHEN OLD.status <> 'pending'
   OR NEW.status NOT IN ('approved','rejected','expired','cancelled')
   OR NEW.version <> OLD.version + 1
BEGIN
    SELECT RAISE(ABORT, 'invalid request status transition');
END;

CREATE TRIGGER requests_version_requires_status
BEFORE UPDATE OF version ON requests
WHEN NEW.status = OLD.status
BEGIN
    SELECT RAISE(ABORT, 'version changes only with a status transition');
END;

CREATE TRIGGER transitions_no_update
BEFORE UPDATE ON transitions
BEGIN
    SELECT RAISE(ABORT, 'transitions is append-only');
END;

CREATE TRIGGER transitions_no_delete
BEFORE DELETE ON transitions
BEGIN
    SELECT RAISE(ABORT, 'transitions is append-only');
END;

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

    -- Policy auto-approval intentionally bypasses the human quorum.  Every
    -- human approval must have enough recorded approve votes.
    SELECT RAISE(ABORT, 'approval requires quorum')
    WHERE NEW.to_status = 'approved'
      AND NEW.actor <> 'system:policy'
      AND (
          SELECT COUNT(*) FROM votes
          WHERE request_id = NEW.request_id AND vote = 'approve'
      ) < (
          SELECT quorum_m FROM requests WHERE id = NEW.request_id
      );
END;

CREATE TRIGGER request_approvers_validate_insert
BEFORE INSERT ON request_approvers
WHEN NOT EXISTS (
    SELECT 1 FROM requests
    WHERE id = NEW.request_id AND status = 'pending'
)
BEGIN
    SELECT RAISE(ABORT, 'approvers can only be added to pending requests');
END;

CREATE TRIGGER request_approvers_no_update
BEFORE UPDATE ON request_approvers
BEGIN
    SELECT RAISE(ABORT, 'request approvers are immutable');
END;

CREATE TRIGGER request_approvers_no_delete
BEFORE DELETE ON request_approvers
BEGIN
    SELECT RAISE(ABORT, 'request approvers are immutable');
END;

CREATE TRIGGER votes_no_update
BEFORE UPDATE ON votes
BEGIN
    SELECT RAISE(ABORT, 'votes are append-only');
END;

CREATE TRIGGER votes_no_delete
BEFORE DELETE ON votes
BEGIN
    SELECT RAISE(ABORT, 'votes are append-only');
END;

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
END;

from __future__ import annotations

from approval_gate.models import (
    Outcome,
    Proposal,
    Quorum,
    Status,
    Transition,
    Vote,
    VoteKind,
)
from approval_gate.serialization import (
    outcome_to_dict,
    proposal_to_dict,
    request_to_dict,
    transition_to_dict,
    vote_to_dict,
)

from support import make_request


def test_request_to_dict_includes_quorum_and_counts() -> None:
    request = make_request(
        quorum=Quorum(
            required=2,
            approvers=("alice@corp", "bob@corp", "carol@corp"),
        ),
        approvals_count=1,
        rejections_count=1,
    )

    data = request_to_dict(request)

    assert data["id"] == "req_1"
    assert data["status"] == "pending"
    assert data["action"] == {}
    assert data["quorum"] == 2
    assert data["approvers"] == [
        "alice@corp",
        "bob@corp",
        "carol@corp",
    ]
    assert data["approvals_count"] == 1
    assert data["rejections_count"] == 1


def test_request_to_dict_legacy_defaults_are_explicit() -> None:
    data = request_to_dict(make_request())

    assert data["quorum"] == 1
    assert data["approvers"] == []
    assert data["approvals_count"] == 0
    assert data["rejections_count"] == 0


def test_vote_to_dict_omits_idempotency_evidence() -> None:
    vote = Vote(
        seq=1,
        request_id="req_1",
        actor="alice@corp",
        vote=VoteKind.APPROVE,
        at_ms=1_234,
        reason="looks good",
        idempotency_key="alice-1",
        request_fingerprint="b" * 64,
    )

    data = vote_to_dict(vote)

    assert data == {
        "seq": 1,
        "request_id": "req_1",
        "actor": "alice@corp",
        "vote": "approve",
        "at_ms": 1_234,
        "reason": "looks good",
    }
    assert "idempotency_key" not in data
    assert "request_fingerprint" not in data


def test_proposal_to_dict_adds_dedupe_and_policy_metadata() -> None:
    request = make_request()
    proposal = Proposal(
        request=request,
        deduplicated=False,
        auto_approved=True,
        policy_rule_id="read-only",
        policy_reason="safe read",
    )

    data = proposal_to_dict(proposal)

    assert data["id"] == request.id
    assert data["deduplicated"] is False
    assert data["auto_approved"] is True
    assert data["policy_rule_id"] == "read-only"
    assert data["policy_reason"] == "safe read"
    assert data["quorum"] == 1


def test_outcome_and_transition_to_dict() -> None:
    outcome = Outcome(
        request_id="req_1",
        status=Status.APPROVED,
        action_digest="a" * 64,
        actor="alice@corp",
        reason="looks good",
        at_ms=1_234,
        replayed=True,
    )
    transition = Transition(
        seq=1,
        request_id="req_1",
        from_status=Status.PENDING,
        to_status=Status.APPROVED,
        actor="alice@corp",
        reason="looks good",
        at_ms=1_234,
        idempotency_key="key-1",
        request_fingerprint="b" * 64,
    )

    assert outcome_to_dict(outcome) == {
        "request_id": "req_1",
        "status": "approved",
        "action_digest": "a" * 64,
        "actor": "alice@corp",
        "reason": "looks good",
        "at_ms": 1_234,
        "replayed": True,
    }
    assert transition_to_dict(transition) == {
        "seq": 1,
        "request_id": "req_1",
        "from_status": "pending",
        "to_status": "approved",
        "actor": "alice@corp",
        "reason": "looks good",
        "at_ms": 1_234,
        "idempotency_key": "key-1",
        "request_fingerprint": "b" * 64,
    }

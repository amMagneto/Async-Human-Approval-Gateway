from __future__ import annotations

from dataclasses import FrozenInstanceError
from types import MappingProxyType

import pytest

from approval_gate.models import (
    TERMINAL,
    Outcome,
    PendingPage,
    Proposal,
    Quorum,
    Request,
    Status,
    Transition,
    VerifiedAction,
    Vote,
    VoteKind,
    VoteReceipt,
)

from support import make_request


def test_status_values() -> None:
    assert [status.value for status in Status] == [
        "pending",
        "approved",
        "rejected",
        "expired",
        "cancelled",
    ]


def test_terminal_statuses() -> None:
    assert TERMINAL == {
        Status.APPROVED,
        Status.REJECTED,
        Status.EXPIRED,
        Status.CANCELLED,
    }
    assert Status.PENDING not in TERMINAL
    assert Status.PENDING.is_terminal is False
    assert all(status.is_terminal for status in TERMINAL)


@pytest.mark.parametrize(
    ("status", "now_ms", "expected"),
    [
        (Status.PENDING, 9_999, False),
        (Status.PENDING, 10_000, True),
        (Status.PENDING, 10_001, True),
        (Status.APPROVED, 10_001, False),
        (Status.REJECTED, 10_001, False),
        (Status.EXPIRED, 10_001, False),
        (Status.CANCELLED, 10_001, False),
    ],
)
def test_request_overdue_at(
    status: Status,
    now_ms: int,
    expected: bool,
) -> None:
    request = make_request(status=status, expires_at_ms=10_000)
    assert request.overdue_at(now_ms) is expected


def test_request_is_frozen() -> None:
    request = make_request()
    with pytest.raises(FrozenInstanceError):
        request.status = Status.APPROVED  # type: ignore[misc]


def test_request_action_is_a_read_only_mapping() -> None:
    request = make_request()
    assert isinstance(request.action, MappingProxyType)
    with pytest.raises(TypeError):
        request.action["new"] = 1  # type: ignore[index]


def test_outcome_and_transition_models() -> None:
    outcome = Outcome(
        request_id="req_1",
        status=Status.APPROVED,
        action_digest="a" * 64,
        actor="alice@corp",
        reason="copy reviewed",
        at_ms=1_234,
    )
    transition = Transition(
        seq=1,
        request_id="req_1",
        from_status=Status.PENDING,
        to_status=Status.APPROVED,
        actor="alice@corp",
        reason="copy reviewed",
        at_ms=1_234,
        idempotency_key="key-1",
        request_fingerprint="b" * 64,
    )

    assert outcome.replayed is False
    assert transition.seq == 1
    with pytest.raises(FrozenInstanceError):
        outcome.replayed = True  # type: ignore[misc]


def test_proposal_pending_page_and_verified_action_models() -> None:
    request = make_request()
    proposal = Proposal(request=request, deduplicated=True)
    page = PendingPage(requests=[request], swept=2)
    verified = VerifiedAction(
        request_id=request.id,
        action=request.action,
        canonical_json=request.canonical_json,
        action_digest=request.action_digest,
    )

    assert proposal.deduplicated
    assert page.requests == [request]
    assert page.swept == 2
    assert verified.canonical_json == b"{}"
    assert len(verified.action_digest) == 64


def test_pending_page_requests_are_domain_requests() -> None:
    request: Request = make_request()
    page = PendingPage(requests=[request], swept=0)
    assert page.requests[0].id == "req_1"


def test_quorum_defaults_to_the_legacy_single_approver_mode() -> None:
    quorum = Quorum()

    assert quorum.required == 1
    assert quorum.approvers == ()
    assert quorum.designated is False
    assert quorum.allows("anyone@corp") is True


def test_designated_quorum_restricts_who_may_vote() -> None:
    quorum = Quorum(required=2, approvers=("alice@corp", "bob@corp"))

    assert quorum.designated is True
    assert quorum.allows("alice@corp") is True
    assert quorum.allows("mallory@evil") is False


def test_request_quorum_counters_and_designation() -> None:
    request = make_request(
        quorum=Quorum(
            required=2,
            approvers=("alice@corp", "bob@corp", "carol@corp"),
        ),
        approvals_count=1,
    )

    assert request.required_approvals == 2
    assert request.approvals_remaining == 1
    assert request.is_designated("bob@corp") is True
    assert request.is_designated("mallory@evil") is False


def test_request_approvals_remaining_never_goes_negative() -> None:
    request = make_request(
        quorum=Quorum(required=1, approvers=("alice@corp",)),
        approvals_count=3,
    )

    assert request.approvals_remaining == 0


def test_vote_and_vote_receipt_models_are_frozen() -> None:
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
    receipt = VoteReceipt(
        request_id="req_1",
        actor="alice@corp",
        vote=VoteKind.APPROVE,
        at_ms=1_234,
        approvals=1,
        rejections=0,
        required=2,
    )

    assert vote.vote.value == "approve"
    assert receipt.status is Status.PENDING
    assert receipt.remaining == 1
    assert receipt.replayed is False
    with pytest.raises(FrozenInstanceError):
        receipt.approvals = 2  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        vote.reason = "changed"  # type: ignore[misc]


def test_vote_receipt_remaining_never_goes_negative() -> None:
    receipt = VoteReceipt(
        request_id="req_1",
        actor="alice@corp",
        vote=VoteKind.APPROVE,
        at_ms=1_234,
        approvals=3,
        rejections=0,
        required=2,
    )

    assert receipt.remaining == 0


def test_proposal_policy_fields_default_to_no_policy() -> None:
    request = make_request()
    proposal = Proposal(request=request, deduplicated=False)

    assert proposal.auto_approved is False
    assert proposal.policy_rule_id is None
    assert proposal.policy_reason is None

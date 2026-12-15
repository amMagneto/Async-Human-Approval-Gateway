"""Store protocol and shared result types.

Stores own transactions, dedupe races, idempotency lookup, expiry recording,
quorum counting, vote recording, and result classification.  They do not
canonicalize caller actions or validate public inputs; the facade does that
before building commands.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from ..errors import IntegrityError
from ..models import Outcome, Quorum, Request, Status, Transition, Vote
from ..payload import canonicalize_action, sha256_hex
from ..state import Event

__all__ = [
    "Store",
    "AutoApproval",
    "NewRequest",
    "ProposeResult",
    "SweepResult",
    "ResponseCommand",
    "ResponseKind",
    "ResponseResult",
    "auto_approval_identity",
    "outcome_from_transition",
    "target_status",
    "response_kind_for_terminal",
    "validate_quorum",
]


POLICY_ACTOR = "system:policy"


@dataclass(frozen=True, slots=True)
class AutoApproval:
    """A policy rule that matched during proposal."""

    rule_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class NewRequest:
    """Validated input to a store proposal."""

    id: str
    workflow_id: str
    dedupe_key: str | None
    canonical_json: bytes
    action_digest: str
    summary: str
    requested_by: str
    ttl_ms: int
    quorum: Quorum = Quorum()
    auto_approval: AutoApproval | None = None


@dataclass(frozen=True, slots=True)
class ProposeResult:
    request: Request
    deduplicated: bool
    transitions: tuple[Transition, ...] = ()
    auto_approval: AutoApproval | None = None


@dataclass(frozen=True, slots=True)
class SweepResult:
    transitions: tuple[Transition, ...] = ()

    @property
    def count(self) -> int:
        return len(self.transitions)


@dataclass(frozen=True, slots=True)
class ResponseCommand:
    """A user decision or cancellation, with precomputed idempotency data."""

    request_id: str
    operation: Event
    actor: str
    reason: str | None
    expected_digest: str | None
    idempotency_key: str
    fingerprint: str


class ResponseKind(StrEnum):
    APPLIED = "applied"
    REPLAYED = "replayed"
    VOTE_RECORDED = "vote_recorded"
    VOTE_REPLAYED = "vote_replayed"
    NOT_FOUND = "not_found"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    ALREADY_DECIDED = "already_decided"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    DIGEST_MISMATCH = "digest_mismatch"
    NOT_AN_APPROVER = "not_an_approver"
    ALREADY_VOTED = "already_voted"


@dataclass(frozen=True, slots=True)
class ResponseResult:
    kind: ResponseKind
    outcome: Outcome | None = None
    transition: Transition | None = None
    vote: Vote | None = None
    approvals: int = 0
    rejections: int = 0
    required: int = 0


class Store(Protocol):
    """The storage contract shared by memory and SQLite implementations."""

    def propose(self, command: NewRequest) -> ProposeResult: ...

    def get(self, request_id: str) -> Request | None: ...

    def list(
        self,
        *,
        status: Status | None = None,
        workflow_id: str | None = None,
        limit: int = 100,
        expires_after_ms: int | None = None,
    ) -> list[Request]: ...

    def outcome(self, request_id: str) -> Outcome | None: ...

    def get_transition(self, request_id: str) -> Transition | None: ...

    def list_votes(self, request_id: str) -> tuple[Vote, ...]: ...

    def sweep(self, *, request_id: str | None = None) -> SweepResult: ...

    def respond(self, command: ResponseCommand) -> ResponseResult: ...

    def close(self) -> None: ...


def validate_quorum(quorum: Quorum) -> None:
    """Reject an incomplete quorum before storage is touched."""

    if not isinstance(quorum, Quorum):
        raise IntegrityError("quorum must be a Quorum value")
    if (
        not isinstance(quorum.required, int)
        or isinstance(quorum.required, bool)
        or quorum.required < 1
    ):
        raise IntegrityError("quorum.required must be a positive integer")
    if not isinstance(quorum.approvers, tuple):
        raise IntegrityError("quorum.approvers must be a tuple")
    if not all(
        isinstance(actor, str) and actor for actor in quorum.approvers
    ):
        raise IntegrityError("quorum approvers must be non-empty strings")
    if len(set(quorum.approvers)) != len(quorum.approvers):
        raise IntegrityError("quorum approvers must be distinct")
    if any(actor.startswith("system:") for actor in quorum.approvers):
        raise IntegrityError("quorum approvers may not be system identities")
    if quorum.approvers:
        if quorum.required > len(quorum.approvers):
            raise IntegrityError(
                "quorum.required cannot exceed the number of approvers",
            )
    elif quorum.required != 1:
        raise IntegrityError(
            "a quorum without named approvers must require one approval",
        )


def auto_approval_identity(
    *,
    request_id: str,
    rule_id: str,
    action_digest: str,
) -> tuple[str, str]:
    """Return the deterministic key and fingerprint for policy approval."""

    key = "policy:" + sha256_hex(rule_id.encode("utf-8"))[:32]
    fingerprint = sha256_hex(
        canonicalize_action(
            {
                "v": 1,
                "request_id": request_id,
                "operation": "auto_approve",
                "rule_id": rule_id,
                "action_digest": action_digest,
            },
        ),
    )
    return key, fingerprint


def target_status(operation: Event) -> Status:
    """Map a user operation to its terminal status."""

    try:
        return {
            Event.APPROVE: Status.APPROVED,
            Event.REJECT: Status.REJECTED,
            Event.CANCEL: Status.CANCELLED,
        }[operation]
    except KeyError:
        raise ValueError(f"not a user operation: {operation!r}") from None


def response_kind_for_terminal(status: Status) -> ResponseKind:
    if status is Status.APPROVED or status is Status.REJECTED:
        return ResponseKind.ALREADY_DECIDED
    if status is Status.EXPIRED:
        return ResponseKind.EXPIRED
    if status is Status.CANCELLED:
        return ResponseKind.CANCELLED
    raise ValueError(f"not a terminal status: {status!r}")


def outcome_from_transition(
    request: Request,
    transition: Transition,
    *,
    replayed: bool = False,
) -> Outcome:
    """Build an outcome while checking that status and audit history agree."""

    if transition.from_status is not Status.PENDING:
        raise IntegrityError("terminal transition does not start from pending")
    if transition.to_status is Status.PENDING:
        raise IntegrityError("terminal transition has a non-terminal target")
    if request.status is not transition.to_status:
        raise IntegrityError(
            "request status does not match its terminal transition",
        )
    return Outcome(
        request_id=request.id,
        status=transition.to_status,
        action_digest=request.action_digest,
        actor=transition.actor,
        reason=transition.reason,
        at_ms=transition.at_ms,
        replayed=replayed,
    )

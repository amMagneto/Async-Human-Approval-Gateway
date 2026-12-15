"""Domain models shared by the reducer, stores, and facade."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .payload import FrozenJSON

__all__ = [
    "Status",
    "TERMINAL",
    "Quorum",
    "VoteKind",
    "Vote",
    "VoteReceipt",
    "Request",
    "Transition",
    "Outcome",
    "VerifiedAction",
    "Proposal",
    "PendingPage",
]


class Status(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self is not Status.PENDING


TERMINAL: frozenset[Status] = frozenset(
    {
        Status.APPROVED,
        Status.REJECTED,
        Status.EXPIRED,
        Status.CANCELLED,
    },
)


@dataclass(frozen=True, slots=True)
class Quorum:
    """How many distinct approvals a request needs, and from whom.

    ``Quorum()`` is the legacy single-approver mode: one approval from any
    responder.  A non-empty ``approvers`` tuple designates the N people who
    may vote; ``required`` is then M, with ``1 <= M <= N``.
    """

    required: int = 1
    approvers: tuple[str, ...] = ()

    @property
    def designated(self) -> bool:
        """Whether this quorum restricts voting to named approvers."""

        return bool(self.approvers)

    def allows(self, actor: str) -> bool:
        """Whether ``actor`` may cast an approve or reject ballot."""

        return not self.approvers or actor in self.approvers


class VoteKind(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


@dataclass(frozen=True, slots=True)
class Vote:
    """One append-only ballot, including its idempotency evidence."""

    seq: int
    request_id: str
    actor: str
    vote: VoteKind
    at_ms: int
    reason: str | None
    idempotency_key: str
    request_fingerprint: str


@dataclass(frozen=True, slots=True)
class VoteReceipt:
    """A recorded ballot that did not terminate the request.

    ``Outcome`` is documented as terminal, so a pending approval is returned
    as this separate value.  The request is still PENDING when a caller sees
    a receipt.
    """

    request_id: str
    actor: str
    vote: VoteKind
    at_ms: int
    approvals: int
    rejections: int
    required: int
    replayed: bool = False

    @property
    def status(self) -> Status:
        return Status.PENDING

    @property
    def remaining(self) -> int:
        return max(0, self.required - self.approvals)


@dataclass(frozen=True, slots=True)
class Request:
    """The stored operational state plus an immutable action snapshot."""

    id: str
    workflow_id: str
    dedupe_key: str | None
    status: Status
    action: FrozenJSON
    canonical_json: bytes
    action_digest: str
    summary: str
    requested_by: str
    created_at_ms: int
    expires_at_ms: int
    version: int
    overdue: bool = False
    quorum: Quorum = Quorum()
    approvals_count: int = 0
    rejections_count: int = 0

    def overdue_at(self, now_ms: int) -> bool:
        """Whether this request is pending and at or past its deadline."""

        return self.status is Status.PENDING and now_ms >= self.expires_at_ms

    @property
    def required_approvals(self) -> int:
        return self.quorum.required

    @property
    def approvals_remaining(self) -> int:
        return max(0, self.quorum.required - self.approvals_count)

    def is_designated(self, actor: str) -> bool:
        return self.quorum.allows(actor)


@dataclass(frozen=True, slots=True)
class Transition:
    """One append-only audit row, including idempotency evidence."""

    seq: int
    request_id: str
    from_status: Status
    to_status: Status
    actor: str
    reason: str | None
    at_ms: int
    idempotency_key: str | None
    request_fingerprint: str | None


@dataclass(frozen=True, slots=True)
class Outcome:
    """The terminal result of a request."""

    request_id: str
    status: Status
    action_digest: str
    actor: str | None
    reason: str | None
    at_ms: int | None
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class VerifiedAction:
    """The exact immutable payload an executor is authorized to run."""

    request_id: str
    action: FrozenJSON
    canonical_json: bytes
    action_digest: str


@dataclass(frozen=True, slots=True)
class Proposal:
    request: Request
    deduplicated: bool
    auto_approved: bool = False
    policy_rule_id: str | None = None
    policy_reason: str | None = None


@dataclass(frozen=True, slots=True)
class PendingPage:
    requests: list[Request]
    swept: int

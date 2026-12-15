"""Async human approval gate: durable decisions bound to exact payloads."""

from __future__ import annotations

from .clock import (
    AsyncSleeper,
    Clock,
    FakeAsyncSleeper,
    FakeSyncSleeper,
    IdGenerator,
    ManualClock,
    RealAsyncSleeper,
    RealSyncSleeper,
    SeqIds,
    SyncSleeper,
    SystemClock,
    UuidIds,
)
from .errors import (
    AlreadyDecided,
    AlreadyVoted,
    ApprovalError,
    DigestMismatch,
    IdempotencyConflict,
    IntegrityError,
    InvalidRequest,
    NotAnApprover,
    RequestCancelled,
    RequestExpired,
    RequestNotFound,
    RequestNotApproved,
    StillPending,
    StoreBusy,
)
from .gate import ApprovalGate
from .idempotency import operation_fingerprint
from .models import (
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
from .payload import (
    FrozenJSON,
    canonicalize_action,
    freeze_canonical_action,
    sha256_hex,
    thaw_json,
)
from .policy import AutoApproveRule, PolicyContext, PolicyEngine, PolicyMatch
from .state import Decision, Event, decide
from .stores import (
    MemoryStore,
    NewRequest,
    ProposeResult,
    ResponseCommand,
    ResponseKind,
    ResponseResult,
    SqliteStore,
    Store,
    SweepResult,
)

__all__ = [
    # clock and dependencies
    "Clock",
    "SystemClock",
    "ManualClock",
    "IdGenerator",
    "UuidIds",
    "SeqIds",
    "SyncSleeper",
    "AsyncSleeper",
    "RealSyncSleeper",
    "RealAsyncSleeper",
    "FakeSyncSleeper",
    "FakeAsyncSleeper",
    # errors
    "ApprovalError",
    "RequestNotFound",
    "InvalidRequest",
    "IdempotencyConflict",
    "AlreadyDecided",
    "RequestExpired",
    "RequestCancelled",
    "DigestMismatch",
    "RequestNotApproved",
    "NotAnApprover",
    "AlreadyVoted",
    "IntegrityError",
    "StillPending",
    "StoreBusy",
    # models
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
    # payload
    "FrozenJSON",
    "canonicalize_action",
    "freeze_canonical_action",
    "sha256_hex",
    "thaw_json",
    # facade
    "ApprovalGate",
    "operation_fingerprint",
    # policy
    "PolicyContext",
    "PolicyMatch",
    "AutoApproveRule",
    "PolicyEngine",
    # stores
    "Store",
    "MemoryStore",
    "SqliteStore",
    "NewRequest",
    "ProposeResult",
    "SweepResult",
    "ResponseCommand",
    "ResponseKind",
    "ResponseResult",
    # reducer
    "Event",
    "Decision",
    "decide",
]

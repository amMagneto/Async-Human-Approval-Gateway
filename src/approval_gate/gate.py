"""The public approval-gate facade."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from typing import Any, Callable

from .clock import (
    AsyncSleeper,
    Clock,
    IdGenerator,
    SyncSleeper,
)
from .errors import (
    AlreadyDecided,
    AlreadyVoted,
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
)
from .idempotency import operation_fingerprint
from .models import (
    Outcome,
    PendingPage,
    Proposal,
    Quorum,
    Request,
    Status,
    Transition,
    VerifiedAction,
    Vote,
    VoteReceipt,
)
from .payload import (
    canonicalize_action,
    freeze_canonical_action,
    sha256_hex,
)
from .policy import PolicyContext, PolicyEngine
from .state import Event
from .stores.base import (
    AutoApproval,
    NewRequest,
    ResponseCommand,
    ResponseKind,
    ResponseResult,
    Store,
    validate_quorum,
)

__all__ = ["ApprovalGate"]

_LOG = logging.getLogger(__name__)

_FULL_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")
_MAX_SUMMARY = 2_000
_MAX_REASON = 2_000
_MAX_IDEMPOTENCY_KEY = 200
_ONE_MILLISECOND = timedelta(milliseconds=1)

TransitionCallback = Callable[[Transition], None]


class ApprovalGate:
    """Coordinates validation, storage, waiting, and payload verification.

    The store owns transactions and races.  This facade validates inputs,
    canonicalizes actions, computes idempotency fingerprints, translates store
    results into outcomes or typed errors, and never holds a transaction open
    across a wait or callback.
    """

    def __init__(
        self,
        *,
        store: Store,
        clock: Clock,
        ids: IdGenerator,
        sync_sleeper: SyncSleeper,
        async_sleeper: AsyncSleeper,
        poll_interval: float = 1.0,
        on_transition: TransitionCallback | None = None,
        policy_engine: PolicyEngine | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._ids = ids
        self._sync_sleeper = sync_sleeper
        self._async_sleeper = async_sleeper
        self._poll_interval = _positive_seconds(
            poll_interval,
            "poll_interval",
        )
        self._on_transition = on_transition
        self._policy_engine = _optional_policy_engine(policy_engine)

    def propose(
        self,
        *,
        workflow_id: str,
        action: Mapping[str, Any],
        summary: str,
        requested_by: str,
        ttl: timedelta,
        dedupe_key: str | None = None,
        quorum: Quorum | None = None,
        policy_engine: PolicyEngine | None = None,
    ) -> Proposal:
        _require_text(workflow_id, "workflow_id")
        _require_text(summary, "summary", max_length=_MAX_SUMMARY)
        _require_text(requested_by, "requested_by")
        if dedupe_key is not None:
            _require_text(dedupe_key, "dedupe_key")
        ttl_ms = _ttl_milliseconds(ttl)
        canonical = canonicalize_action(action)

        effective_quorum = Quorum() if quorum is None else quorum
        try:
            validate_quorum(effective_quorum)
        except IntegrityError as exc:
            raise InvalidRequest(str(exc)) from exc

        engine = self._resolve_policy_engine(policy_engine)
        auto: AutoApproval | None = None
        if engine is not None:
            match = engine.evaluate(
                PolicyContext(
                    workflow_id=workflow_id,
                    action=freeze_canonical_action(canonical),
                    requested_by=requested_by,
                ),
            )
            if match is not None:
                auto = AutoApproval(
                    rule_id=match.rule_id,
                    reason=match.reason,
                )

        result = self._store.propose(
            NewRequest(
                id=self._ids.new_request_id(),
                workflow_id=workflow_id,
                dedupe_key=dedupe_key,
                canonical_json=canonical,
                action_digest=sha256_hex(canonical),
                summary=summary,
                requested_by=requested_by,
                ttl_ms=ttl_ms,
                quorum=effective_quorum,
                auto_approval=auto,
            ),
        )
        self._notify(result.transitions)
        applied = result.auto_approval
        return Proposal(
            request=result.request,
            deduplicated=result.deduplicated,
            auto_approved=applied is not None,
            policy_rule_id=None if applied is None else applied.rule_id,
            policy_reason=None if applied is None else applied.reason,
        )

    def get(self, request_id: str) -> Request | None:
        request = self._store.get(request_id)
        if request is None:
            return None
        now_ms = self._clock.now_ms()
        return replace(request, overdue=request.overdue_at(now_ms))

    def list(
        self,
        *,
        status: Status | None = None,
        workflow_id: str | None = None,
        limit: int = 100,
    ) -> list[Request]:
        status = _optional_status(status)
        if workflow_id is not None:
            _require_text(workflow_id, "workflow_id")
        _validate_limit(limit)
        now_ms = self._clock.now_ms()
        rows = self._store.list(
            status=status,
            workflow_id=workflow_id,
            limit=limit,
        )
        return [
            replace(request, overdue=request.overdue_at(now_ms))
            for request in rows
        ]

    def outcome(self, request_id: str) -> Outcome | None:
        """Read the stored terminal outcome without sweeping.

        Returns ``None`` for a missing, pending, or overdue-but-unswept
        request.
        """

        return self._store.outcome(request_id)

    def votes(self, request_id: str) -> tuple[Vote, ...]:
        """Return the recorded ballots in the order they were cast."""

        _require_text(request_id, "request_id")
        if self._store.get(request_id) is None:
            raise RequestNotFound(f"request {request_id!r} does not exist")
        return self._store.list_votes(request_id)

    def pending(
        self,
        *,
        workflow_id: str | None = None,
        limit: int = 100,
    ) -> PendingPage:
        """Sweep overdue requests, then list only pending unexpired ones.

        Unlike ``get`` and ``list``, this method writes: it records expiry
        transitions before returning the page.
        """

        if workflow_id is not None:
            _require_text(workflow_id, "workflow_id")
        _validate_limit(limit)
        swept = self._store.sweep()
        self._notify(swept.transitions)
        now_ms = self._clock.now_ms()
        rows = self._store.list(
            status=Status.PENDING,
            workflow_id=workflow_id,
            limit=limit,
            expires_after_ms=now_ms,
        )
        return PendingPage(requests=rows, swept=swept.count)

    def sweep(self, *, request_id: str | None = None) -> int:
        if request_id is not None:
            _require_text(request_id, "request_id")
        result = self._store.sweep(request_id=request_id)
        self._notify(result.transitions)
        return result.count

    def approve(
        self,
        request_id: str,
        *,
        responder: str,
        expected_digest: str,
        idempotency_key: str,
        reason: str | None = None,
    ) -> Outcome | VoteReceipt:
        _require_text(request_id, "request_id")
        _require_text(responder, "responder")
        _require_text(
            idempotency_key,
            "idempotency_key",
            max_length=_MAX_IDEMPOTENCY_KEY,
        )
        _validate_digest(expected_digest)
        _validate_reason(reason)
        return self._respond(
            request_id=request_id,
            operation=Event.APPROVE,
            actor=responder,
            reason=reason,
            expected_digest=expected_digest,
            idempotency_key=idempotency_key,
        )

    def reject(
        self,
        request_id: str,
        *,
        responder: str,
        expected_digest: str,
        idempotency_key: str,
        reason: str | None = None,
    ) -> Outcome:
        _require_text(request_id, "request_id")
        _require_text(responder, "responder")
        _require_text(
            idempotency_key,
            "idempotency_key",
            max_length=_MAX_IDEMPOTENCY_KEY,
        )
        _validate_digest(expected_digest)
        _validate_reason(reason)
        result = self._respond(
            request_id=request_id,
            operation=Event.REJECT,
            actor=responder,
            reason=reason,
            expected_digest=expected_digest,
            idempotency_key=idempotency_key,
        )
        if isinstance(result, VoteReceipt):
            raise IntegrityError("a rejection did not terminate the request")
        return result

    def cancel(
        self,
        request_id: str,
        *,
        actor: str,
        idempotency_key: str,
        reason: str | None = None,
    ) -> Outcome:
        _require_text(request_id, "request_id")
        _require_text(actor, "actor")
        _require_text(
            idempotency_key,
            "idempotency_key",
            max_length=_MAX_IDEMPOTENCY_KEY,
        )
        _validate_reason(reason)
        result = self._respond(
            request_id=request_id,
            operation=Event.CANCEL,
            actor=actor,
            reason=reason,
            expected_digest=None,
            idempotency_key=idempotency_key,
        )
        if isinstance(result, VoteReceipt):
            raise IntegrityError("a cancellation did not terminate the request")
        return result

    def wait(
        self,
        request_id: str,
        *,
        poll_interval: float | None = None,
        timeout: float | None = None,
    ) -> Outcome:
        _require_text(request_id, "request_id")
        interval = self._resolve_poll_interval(poll_interval)
        deadline_ms = self._caller_deadline_ms(timeout)

        while True:
            request = self._store.get(request_id)
            if request is None:
                raise RequestNotFound(f"request {request_id!r} does not exist")
            if request.status is not Status.PENDING:
                return self._stored_outcome(request_id)

            now_ms = self._clock.now_ms()
            if now_ms >= request.expires_at_ms:
                swept = self._store.sweep(request_id=request_id)
                self._notify(swept.transitions)
                continue

            sleep_seconds = interval
            if deadline_ms is not None:
                now_ms = self._clock.now_ms()
                if now_ms >= deadline_ms:
                    raise StillPending(
                        f"request {request_id!r} is still pending",
                    )
                sleep_seconds = min(
                    interval,
                    (deadline_ms - now_ms) / 1_000.0,
                )
            self._sync_sleeper.sleep(sleep_seconds)

    async def wait_async(
        self,
        request_id: str,
        *,
        poll_interval: float | None = None,
        timeout: float | None = None,
    ) -> Outcome:
        _require_text(request_id, "request_id")
        interval = self._resolve_poll_interval(poll_interval)
        deadline_ms = self._caller_deadline_ms(timeout)

        while True:
            request = await asyncio.to_thread(self._store.get, request_id)
            if request is None:
                raise RequestNotFound(f"request {request_id!r} does not exist")
            if request.status is not Status.PENDING:
                return await asyncio.to_thread(
                    self._stored_outcome,
                    request_id,
                )

            now_ms = self._clock.now_ms()
            if now_ms >= request.expires_at_ms:
                swept = await asyncio.to_thread(
                    self._store.sweep,
                    request_id=request_id,
                )
                self._notify(swept.transitions)
                continue

            sleep_seconds = interval
            if deadline_ms is not None:
                now_ms = self._clock.now_ms()
                if now_ms >= deadline_ms:
                    raise StillPending(
                        f"request {request_id!r} is still pending",
                    )
                sleep_seconds = min(
                    interval,
                    (deadline_ms - now_ms) / 1_000.0,
                )
            await self._async_sleeper.sleep(sleep_seconds)

    def verified_action(self, outcome: Outcome) -> VerifiedAction:
        if outcome.status is not Status.APPROVED:
            raise RequestNotApproved(
                f"request {outcome.request_id!r} is not approved",
            )
        request = self._store.get(outcome.request_id)
        if request is None:
            raise RequestNotFound(
                f"request {outcome.request_id!r} does not exist",
            )
        if request.status is not Status.APPROVED:
            raise RequestNotApproved(
                f"request {outcome.request_id!r} is not approved",
            )
        if outcome.action_digest != request.action_digest:
            raise IntegrityError(
                "outcome digest does not match the stored action digest",
            )

        canonical = request.canonical_json
        if sha256_hex(canonical) != request.action_digest:
            raise IntegrityError(
                "stored action bytes do not match the stored digest",
            )
        action = freeze_canonical_action(canonical)
        return VerifiedAction(
            request_id=request.id,
            action=action,
            canonical_json=canonical,
            action_digest=request.action_digest,
        )

    def _respond(
        self,
        *,
        request_id: str,
        operation: Event,
        actor: str,
        reason: str | None,
        expected_digest: str | None,
        idempotency_key: str,
    ) -> Outcome | VoteReceipt:
        fingerprint = operation_fingerprint(
            request_id=request_id,
            operation=operation,
            actor=actor,
            reason=reason,
            expected_digest=expected_digest,
        )
        result = self._store.respond(
            ResponseCommand(
                request_id=request_id,
                operation=operation,
                actor=actor,
                reason=reason,
                expected_digest=expected_digest,
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
            ),
        )
        if result.transition is not None:
            self._notify((result.transition,))
        return self._translate(
            result,
            request_id=request_id,
            actor=actor,
        )

    def _translate(
        self,
        result: ResponseResult,
        *,
        request_id: str,
        actor: str,
    ) -> Outcome | VoteReceipt:
        if result.kind in (ResponseKind.APPLIED, ResponseKind.REPLAYED):
            if result.outcome is None:
                raise IntegrityError("store returned no outcome")
            return result.outcome
        if result.kind in (
            ResponseKind.VOTE_RECORDED,
            ResponseKind.VOTE_REPLAYED,
        ):
            if result.vote is None:
                raise IntegrityError("store returned no vote")
            return VoteReceipt(
                request_id=result.vote.request_id,
                actor=result.vote.actor,
                vote=result.vote.vote,
                at_ms=result.vote.at_ms,
                approvals=result.approvals,
                rejections=result.rejections,
                required=result.required,
                replayed=result.kind is ResponseKind.VOTE_REPLAYED,
            )
        if result.kind is ResponseKind.NOT_FOUND:
            raise RequestNotFound("request does not exist")
        if result.kind is ResponseKind.IDEMPOTENCY_CONFLICT:
            raise IdempotencyConflict(
                "idempotency key was already used for a different operation",
            )
        if result.kind is ResponseKind.DIGEST_MISMATCH:
            raise DigestMismatch(
                "expected_digest does not match the stored action digest",
            )
        if result.kind is ResponseKind.NOT_AN_APPROVER:
            raise NotAnApprover(request_id=request_id, actor=actor)
        if result.kind is ResponseKind.ALREADY_VOTED:
            raise AlreadyVoted(
                request_id=request_id,
                actor=actor,
                approvals=result.approvals,
                required=result.required,
            )
        if result.outcome is None:
            raise IntegrityError("terminal store result returned no outcome")
        if result.kind is ResponseKind.ALREADY_DECIDED:
            raise AlreadyDecided(result.outcome)
        if result.kind is ResponseKind.EXPIRED:
            raise RequestExpired(result.outcome)
        if result.kind is ResponseKind.CANCELLED:
            raise RequestCancelled(result.outcome)
        raise IntegrityError(f"unknown store result: {result.kind}")

    def _stored_outcome(self, request_id: str) -> Outcome:
        outcome = self._store.outcome(request_id)
        if outcome is None:
            raise IntegrityError(
                f"terminal request {request_id!r} has no stored outcome",
            )
        return outcome

    def _notify(self, transitions: tuple[Transition, ...]) -> None:
        if self._on_transition is None:
            return
        for transition in transitions:
            try:
                self._on_transition(transition)
            except Exception:
                _LOG.exception(
                    "on_transition callback failed for request %s",
                    transition.request_id,
                )

    def _resolve_poll_interval(self, poll_interval: float | None) -> float:
        if poll_interval is None:
            return self._poll_interval
        return _positive_seconds(poll_interval, "poll_interval")

    def _caller_deadline_ms(self, timeout: float | None) -> int | None:
        if timeout is None:
            return None
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise InvalidRequest(
                "timeout must be a finite, non-negative number",
            )
        return self._clock.now_ms() + round(timeout * 1_000)

    def _resolve_policy_engine(
        self,
        override: PolicyEngine | None,
    ) -> PolicyEngine | None:
        if override is not None:
            return _optional_policy_engine(override)
        return self._policy_engine


def _optional_policy_engine(
    engine: PolicyEngine | None,
) -> PolicyEngine | None:
    if engine is None:
        return None
    if not isinstance(engine, PolicyEngine):
        raise InvalidRequest("policy_engine must be a PolicyEngine or None")
    return engine


def _require_text(
    value: object,
    field: str,
    *,
    max_length: int | None = None,
) -> str:
    if not isinstance(value, str) or not value:
        raise InvalidRequest(f"{field} must be a non-empty string")
    if max_length is not None and len(value) > max_length:
        raise InvalidRequest(
            f"{field} must be at most {max_length} characters",
        )
    return value


def _validate_reason(reason: str | None) -> None:
    if reason is None:
        return
    if not isinstance(reason, str):
        raise InvalidRequest("reason must be a string or None")
    if len(reason) > _MAX_REASON:
        raise InvalidRequest(
            f"reason must be at most {_MAX_REASON} characters",
        )


def _validate_digest(digest: object) -> str:
    if not isinstance(digest, str) or not _FULL_DIGEST.fullmatch(digest):
        raise InvalidRequest(
            "expected_digest must be a full 64-character lowercase "
            "SHA-256 hex digest",
        )
    return digest


def _validate_limit(limit: int) -> None:
    if (
        not isinstance(limit, int)
        or isinstance(limit, bool)
        or limit < 0
    ):
        raise InvalidRequest("limit must be a non-negative integer")


def _optional_status(status: Status | None) -> Status | None:
    if status is None:
        return None
    try:
        return Status(status)
    except (TypeError, ValueError):
        raise InvalidRequest(f"invalid status: {status!r}") from None


def _ttl_milliseconds(ttl: timedelta) -> int:
    if not isinstance(ttl, timedelta):
        raise InvalidRequest("ttl must be a timedelta")
    if ttl <= timedelta(0):
        raise InvalidRequest("ttl must be positive")
    milliseconds = ttl // _ONE_MILLISECOND
    if ttl % _ONE_MILLISECOND:
        milliseconds += 1
    if milliseconds < 1:
        raise InvalidRequest("ttl must be at least one millisecond")
    return milliseconds


def _positive_seconds(value: object, field: str) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise InvalidRequest(f"{field} must be a positive number")
    return float(value)

"""End-to-end demo of quorum ballots and policy auto-approval.

Run from the repository root:

    uv run python examples/quorum_policy_demo.py

The demo uses an in-memory store and deterministic clock, so it needs no
database file and completes immediately. It shows:

1. A policy rule auto-approving a matching request with no human ballots.
2. A 2-of-2 request staying PENDING after the first ballot and becoming
   APPROVED when the second designated approver votes.
"""

from __future__ import annotations

from datetime import timedelta

from approval_gate import (
    ApprovalGate,
    FakeAsyncSleeper,
    FakeSyncSleeper,
    ManualClock,
    MemoryStore,
    Quorum,
    SeqIds,
)
from approval_gate.policy import AutoApproveRule, PolicyEngine
from approval_gate.presentation import quorum_label, tally_line


def main() -> int:
    clock = ManualClock(1_767_225_600_000)  # 2026-01-01T00:00:00Z
    store = MemoryStore(clock=clock)
    policy = PolicyEngine(
        [
            AutoApproveRule(
                rule_id="docs-typo",
                reason="documentation typo fixes are low risk",
                workflow_ids=frozenset({"docs"}),
                field_equals={"tool": "apply_patch"},
                required_true=("dry_run",),
            ),
        ],
    )
    gate = ApprovalGate(
        store=store,
        clock=clock,
        ids=SeqIds(),
        sync_sleeper=FakeSyncSleeper(clock),
        async_sleeper=FakeAsyncSleeper(clock),
        policy_engine=policy,
    )

    print("== policy auto-approval ==")
    auto = gate.propose(
        workflow_id="docs",
        action={"tool": "apply_patch", "dry_run": True, "path": "README.md"},
        summary="Fix a documentation typo",
        requested_by="agent:docs",
        ttl=timedelta(minutes=30),
    )
    policy_outcome = gate.outcome(auto.request.id)
    assert policy_outcome is not None
    print(f"request:        {auto.request.id}")
    print(f"auto_approved:  {auto.auto_approved} ({auto.policy_rule_id})")
    print(f"outcome:        {policy_outcome.status.value} by {policy_outcome.actor}")
    print(f"ballots:        {len(gate.votes(auto.request.id))}")

    print()
    print("== 2-of-2 quorum ==")
    proposal = gate.propose(
        workflow_id="release",
        action={"tool": "deploy", "environment": "production"},
        summary="Deploy build 42",
        requested_by="agent:release",
        ttl=timedelta(hours=1),
        quorum=Quorum(
            required=2,
            approvers=("alice@corp", "bob@corp"),
        ),
    )
    request = proposal.request
    print(f"request:        {request.id}")
    print(f"quorum:         {quorum_label(request.quorum)}")

    first = gate.approve(
        request.id,
        responder="alice@corp",
        expected_digest=request.action_digest,
        idempotency_key="alice-1",
    )
    pending = gate.get(request.id)
    assert pending is not None
    print(f"alice:          {type(first).__name__} "
          f"{first.approvals}/{first.required} ({first.status.value})")
    print(f"tally:          {tally_line(pending)}")

    second = gate.approve(
        request.id,
        responder="bob@corp",
        expected_digest=request.action_digest,
        idempotency_key="bob-1",
    )
    approved = gate.get(request.id)
    assert approved is not None
    print(f"bob:            {type(second).__name__} ({second.status.value})")
    print(f"tally:          {tally_line(approved)}")

    ballots = gate.votes(request.id)
    print("ballots:        " + ", ".join(
        f"{vote.actor}={vote.vote.value}" for vote in ballots
    ))

    verified = gate.verified_action(second)
    print(f"verified digest: {verified.action_digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# Async Human Approval Gate

A small Python component that pauses an agent workflow until a human approves or rejects a proposed action. The gate records durable decisions, binds them to the exact action payload, and lets the agent resume only after verifying the stored bytes. It supports a single approver, an optional M-of-N quorum over a designated approver set, and an optional always-allow policy engine that auto-approves matching actions without asking a human.

The core is dependency-free and uses only the Python standard library. SQLite provides durable storage and real transactions. A terminal Approval Console, a thin CLI, an agent-side bridge, and a FastAPI demo show the two sides of the flow.

![Approval flow: the agent proposes an action to the Approval Gate; a human approves or rejects it; the gate records the decision in SQLite and returns the outcome to the agent, which verifies and executes the payload](docs/assets/approval-flow.png)

- Design: [docs/design.md](docs/design.md)
- Python: 3.11+
- Runtime dependencies: none

## What it guarantees

- **One durable terminal decision per request.** A request ends as `approved`, `rejected`, `expired`, or `cancelled`, never more than once. A request can require M distinct approvals from a designated set of N approvers; every ballot is recorded, and the request stays pending until quorum.
- **Approval is bound to the payload.** The action is stored as canonical UTF-8 JSON. Its SHA-256 digest is the authorization token; `verified_action()` re-reads and re-hashes the stored bytes before execution.
- **Retries are idempotent.** Reusing an idempotency key with the identical operation replays the stored outcome, or the stored ballot while the request is pending. Reusing it for different content raises `IdempotencyConflict`.
- **Expiry fails closed.** At or after the deadline, a late approval becomes an expiry. Overdue requests are never returned as pending.
- **A rejection is terminal.** One designated rejection ends the request immediately, regardless of quorum progress.
- **Policy auto-approval is audited.** A matching always-allow rule records an approved transition with the `system:policy` actor, the rule ID, and the reason. It does not create human ballots.
- **Audit history is append-only.** SQLite triggers reject updates, deletes, and replacement inserts on transitions and votes, plus mutation of immutable request fields and approvers.
- **Time, IDs, and sleep are injected.** Tests use a manual clock and fake sleepers, so they never wait on the wall clock.

## What it does not guarantee

- **Exactly-once external execution.** The gate durably records the decision and makes decision retries safe. If an executor crashes after performing a side effect but before recording completion, a retry can perform it again. Use the request ID (or action digest) as the downstream idempotency key.
- **Authentication and authorization.** The core treats `requested_by`, `responder`, and `actor` as opaque strings. The CLI values are assertions, and the HTTP demo uses static bearer tokens. Production adapters must authenticate users and derive identities server-side. A policy rule is an always-allow decision, not an authorization system.
- **Delegation and escalation.** An unresponsive designated approver is not replaced automatically; the request simply expires. Delegation, escalation, and backup approvers are deferred.
- **Enforcement against a hostile agent.** The gate coordinates and audits; it does not physically prevent a process with direct access to the system from acting without asking. Put the gate in the agent's tool loop, or run the agent in a sandbox that denies unapproved actions.
- **High-throughput multi-writer operation.** SQLite is a good fit for human-paced approvals, not a general-purpose queue.
- **Encryption at rest.** Protect the SQLite file with filesystem permissions and your platform's disk controls.

## Install

From this checkout:

```bash
uv sync
```

Or install the package with pip:

```bash
python -m pip install .
```

`uv sync` installs the development group too: FastAPI, Uvicorn, HTTPX2, Hypothesis, pytest, and pytest-asyncio. The examples live in the repository and are not part of the wheel.

## Quick start: agent and human

The agent proposes an action and waits. A human inspects and decides from another process.

### Agent side

Save this as `agent.py` (a runnable version is in [`examples/agent_tool.py`](examples/agent_tool.py)):

```python
import json
from datetime import timedelta

from approval_gate import (
    ApprovalGate,
    RealAsyncSleeper,
    RealSyncSleeper,
    SqliteStore,
    Status,
    SystemClock,
    UuidIds,
)

clock = SystemClock()
gate = ApprovalGate(
    store=SqliteStore("approvals.db", clock=clock),
    clock=clock,
    ids=UuidIds(),
    sync_sleeper=RealSyncSleeper(),
    async_sleeper=RealAsyncSleeper(),
)

proposal = gate.propose(
    workflow_id="order-1234",
    action={
        "tool": "send_email",
        "to": "customer@example.com",
        "subject": "Your order has shipped",
    },
    summary="Send the shipping notification",
    requested_by="agent:fulfilment",
    ttl=timedelta(hours=1),
    dedupe_key="order-1234-shipping",
)
request = proposal.request
print(f"request={request.id}")
print(f"digest={request.action_digest}")

outcome = gate.wait(request.id, poll_interval=1.0, timeout=300)
if outcome.status is not Status.APPROVED:
    raise SystemExit(f"not approved: {outcome.status} ({outcome.reason})")

verified = gate.verified_action(outcome)
assert verified.action_digest == request.action_digest


def execute(payload: dict) -> None:
    print(f"executing {payload['tool']} -> {payload['to']}")


execute(json.loads(verified.canonical_json))  # execute exactly the verified bytes
```

Run it:

```bash
uv run python agent.py
```

Or run the bundled demo:

```bash
uv run python -m examples.agent_tool
# Self-contained demo: another demo principal approves after one second.
uv run python -m examples.agent_tool --auto-approve
```

### Human side: Approval Console

In another terminal, open the console against the same database. The person running it is the approver; `--as` is the identity recorded in the audit transition.

```bash
uv run python examples/approval_console.py --db approvals.db --as alice@corp
```

Example output (values will differ):

```text
Approval Console
Approver: alice@corp
Database: approvals.db
Type "help" for commands.

approval> pending
Pending approvals:
  1. #2E0C59A7  Send the shipping notification
     order-1234 | agent:fulfilment | in 42m
Use "show N", "approve N", or "reject N <reason>".

approval> approve 1
```

Use the list number, the short reference shown in the inbox (`approve #2E0C59A7`), or the full request ID.

The console renders an approval card with the action fields, the requesting workflow, the deadline, and a short payload fingerprint. It asks for confirmation and then records the decision. You do not type a request ID or a 64-character digest. Use `details` when you want the full ID, full digest, and exact canonical JSON.

```text
approval> show 1
Approval #2E0C59A7
Send the shipping notification
Requested by agent:fulfilment | workflow order-1234
...
Tool: send_email
To: customer@example.com
Subject: Your order has shipped
...
Payload fingerprint: cb5acd52
The agent is waiting and will only resume if approved.

approval> reject 1 The customer asked us to hold it
```

`pending` sweeps expired requests before listing. `show` is a pure read unless the selected request is overdue, in which case the console records the expiry and prints the receipt. `approve` and `reject` are confirmed, idempotent gate calls; the console generates the idempotency key behind the decision. `reject` requires a non-empty reason. The console escapes terminal control characters in untrusted payload text.

`--as` is an identity assertion, not authentication. In a real deployment, put the console behind your authenticated session or derive the identity server-side.

### Human side: scripted CLI

The installed CLI is the non-interactive path. It still requires the full digest because it is intended for automation and debugging:

```bash
uv run approval-gate --db approvals.db list
uv run approval-gate --db approvals.db show <request-id>
uv run approval-gate --db approvals.db review --responder alice@corp
uv run approval-gate --db approvals.db approve <request-id> \
  --responder alice@corp \
  --digest <full-64-character-digest> \
  --reason "looks good"
```

`list` sweeps overdue requests and shows only requests that are still pending. `show` is a pure read: it reports `overdue` without changing status. `review` is the interactive one-request-at-a-time view; it needs a terminal and also avoids asking for the digest. `approve` and `reject` require the full digest, not a prefix. `reject` requires a reason.

If `--idempotency-key` is omitted, the CLI generates one, prints it to stderr before applying the decision, and the same key can be reused to retry a failed invocation safely.

The agent's `wait()` returns the terminal outcome. If the human rejects or the request expires, the agent does not execute. If the caller's own timeout expires first, `wait()` raises `StillPending` and leaves the request pending.

### Multi-approver quorum and policy auto-approval

Pass `quorum=` to require M distinct approvals from a designated set. Pass `policy_engine=` to auto-approve an action before any human sees it. Both are optional; omitting them preserves the single-approver behavior.

```mermaid
flowchart TD
    A[Agent proposes action] --> B[Canonicalize action<br/>SHA-256 digest]
    B --> C{Policy rule matches?}
    C -- yes --> D[APPROVED<br/>actor system:policy<br/>no ballots]
    C -- no --> E[PENDING<br/>M-of-N quorum]
    E --> F[Approver casts ballot]
    F --> G{Ballot type}
    G -- reject --> H[REJECTED<br/>terminal]
    G -- approve --> I{M approvals reached?}
    I -- no --> J[VoteReceipt<br/>still PENDING]
    J --> F
    I -- yes --> K[APPROVED<br/>terminal]
    E --> L{Deadline reached?}
    L -- yes --> M[EXPIRED<br/>terminal]
    D --> N[Agent calls verified_action]
    K --> N
    N --> O[Execute exact verified bytes]
    H --> P[Agent stops]
    M --> P

    classDef approved fill:#d4edda,stroke:#2e7d32,color:#1b5e20;
    classDef rejected fill:#f8d7da,stroke:#c62828,color:#7f1d1d;
    classDef expired fill:#fff3cd,stroke:#8a6d3b,color:#5c4400;
    class D,K approved;
    class H rejected;
    class M expired;
```

The runnable demo in `examples/quorum_policy_demo.py` exercises exactly this flow with an in-memory store and a deterministic clock.

```python
from approval_gate import Quorum
from approval_gate.policy import AutoApproveRule, PolicyEngine

docs_policy = PolicyEngine([
    AutoApproveRule(
        rule_id="docs-typo-fix",
        reason="documentation typo fixes are low risk",
        workflow_ids=frozenset({"docs"}),
        field_equals={"tool": "apply_patch"},
        required_true=("dry_run",),
    ),
])

proposal = gate.propose(
    workflow_id="docs",
    action={"tool": "apply_patch", "dry_run": True, "path": "README.md"},
    summary="Fix a documentation typo",
    requested_by="agent:docs",
    ttl=timedelta(hours=1),
    quorum=Quorum(required=2, approvers=("alice@corp", "bob@corp")),
    policy_engine=docs_policy,
)

if proposal.auto_approved:
    print(f"auto-approved by {proposal.policy_rule_id}: {proposal.policy_reason}")
else:
    # A partial approval is a VoteReceipt, not a terminal Outcome.
    receipt = gate.approve(
        proposal.request.id,
        responder="alice@corp",
        expected_digest=proposal.request.action_digest,
        idempotency_key="appr-alice-1",
    )
    print(receipt.status, receipt.approvals, receipt.required)  # pending 1 2

    outcome = gate.approve(
        proposal.request.id,
        responder="bob@corp",
        expected_digest=proposal.request.action_digest,
        idempotency_key="appr-bob-1",
    )  # the second approval reaches quorum -> Outcome(approved)

print(gate.votes(proposal.request.id))  # every ballot, in sequence order
```

Quorum rules:

- `Quorum()` means one approval from any responder. `Quorum(required=M, approvers=(...))` requires M of the named N; `1 <= M <= N`, and duplicate or reserved names are rejected before storage.
- An actor outside the designated set gets `NotAnApprover`. An actor who already voted gets `AlreadyVoted`; ballots are final. Retrying the same operation with the same key replays instead.
- A rejection from any designated actor ends the request immediately, even before quorum.
- Policy is evaluated before insertion, first match wins, and a rule error is treated as no match. Auto-approval uses the `system:policy` actor and writes no ballots.
- A per-call `policy_engine=` overrides the gate default. Pass an empty `PolicyEngine()` to disable policy for one call.
- Policy is skipped on a pending dedupe hit, because that call returns the existing request rather than inserting a new one.

How it runs:

```bash
# Install and verify the whole suite.
uv sync
uv run pytest -q

# Quorum + policy end-to-end (in-memory, no database file, output below).
uv run python examples/quorum_policy_demo.py

# Policy-only agent example (proposes, auto-approves, verifies, executes).
uv run python -m examples.agent_tool --policy-demo

# Real two-person CLI flow against a SQLite database.
uv run python examples/agent_cli.py --db approvals.db propose \
  --workflow order-1234 \
  --summary "Send the shipping notification" \
  --action '{"tool":"send_email","to":"customer@example.com"}' \
  --quorum 2 --approver alice@corp --approver bob@corp

# Copy <request-id> and <digest> from the output, then:
uv run approval-gate --db approvals.db approve <request-id> \
  --responder alice@corp --digest <digest> --idempotency-key alice-1
# approval recorded <request-id> (1/2); still pending

uv run approval-gate --db approvals.db approve <request-id> \
  --responder bob@corp --digest <digest> --idempotency-key bob-1
# approved <request-id> ...

uv run approval-gate --db approvals.db show <request-id>
```

Expected output from the self-contained demo:

```text
== policy auto-approval ==
request:        req_1
auto_approved:  True (docs-typo)
outcome:        approved by system:policy
ballots:        0

== 2-of-2 quorum ==
request:        req_2
quorum:         2 of 2
alice:          VoteReceipt 1/2 (pending)
tally:          1/2 approvals, 0 rejections (2 approvers)
bob:            Outcome (approved)
tally:          2/2 approvals, 0 rejections (2 approvers)
ballots:        alice@corp=approve, bob@corp=approve
verified digest: 5235c8cd48746e85b61ebb3ed4c5530e5f494fbe99f697e8bd14e38074bfb985
```

The demo is deterministic, so the request IDs, tally, and digest match this output. The CLI flow above writes `approvals.db`; use `--db PATH` to keep it elsewhere.

### Agent side: non-blocking bridge

A shell-driven agent can propose an action and end its turn instead of holding a process open. `examples/agent_cli.py` is a small bridge over the same library:

```bash
uv run python examples/agent_cli.py --db approvals.db propose \
  --workflow order-1234 \
  --summary "Send the shipping notification" \
  --action '{"tool":"send_email","to":"customer@example.com"}' \
  --ttl-seconds 3600

# Optional M-of-N quorum:
uv run python examples/agent_cli.py --db approvals.db propose \
  --workflow order-1234 \
  --summary "Send the shipping notification" \
  --action '{"tool":"send_email","to":"customer@example.com"}' \
  --quorum 2 --approver alice@corp --approver bob@corp

# The human decides in the console, then the agent resumes:
uv run python examples/agent_cli.py --db approvals.db status <request-id> --json
uv run python examples/agent_cli.py --db approvals.db wait <request-id> --timeout 300
```

`propose` prints the request ID, short reference, expiry, quorum, and full action digest. `--json` also includes `approvers`, `auto_approved`, `policy_rule_id`, and `policy_reason`. `status` is a pure read: while pending it exits `6`; after approval it verifies the stored bytes and prints `verified=true` plus the canonical JSON the agent is allowed to execute. A partial approval is still pending, so `status` and `wait` do not treat it as a decision. `wait` polls until the request is terminal or the caller timeout expires.

Agent exit codes:

| Code | Meaning |
|---|---|
| 0 | Approved, or successfully proposed |
| 1 | Internal error |
| 2 | Request not found |
| 3 | Rejected |
| 4 | Expired |
| 5 | Cancelled |
| 6 | Still pending |
| 7 | Invalid input |

The bridge does not execute the action. The agent must call `verified_action()` (or trust the bridge's `verified=true` output) and then execute exactly the returned payload.

## Dogfooding: the approval that added this console

This feature was developed through the gate itself. The agent proposed the commit, the human reviewed it in the terminal console, and the agent verified the stored decision before running `git commit`.

The first proposal (`#1958AED0`, 461 tests) was cancelled before review because a short-reference fix changed the test count. Cancellation is part of the audit history. The agent reproposed the current action instead of approving a stale description:

```text
request_id=req_4b6e617abdad450aa558057a3c049a64
short_ref=#4B6E617A
status=pending
summary=Commit the Approval Console and agent bridge
workflow=approval-console-v1
requested_by=agent:opencode
action_digest=227f410dd05dd8677ada1e81d9dcbf455a338cdacfe1b509cff36b32df08327b
```

Excerpt from the real console session:

```text
approval> show #4B6E617A

Approval #4B6E617A
Commit the Approval Console and agent bridge
Requested by agent:opencode | workflow approval-console-v1
Created 2026-10-30 14:15:13 UTC
Expires 2026-10-30 15:15:13 UTC (in 54m)

Tool: git_commit
Branch: main
Files:
  [
    "README.md",
    "docs/design.md",
    "src/approval_gate/cli.py",
    "src/approval_gate/presentation.py",
    "tests/test_cli.py",
    "tests/test_agent_cli.py",
    "tests/test_approval_console.py",
    "tests/test_presentation.py",
    "examples/agent_cli.py",
    "examples/approval_console.py"
  ]
Message:
  Add terminal Approval Console and agent bridge
...
Payload fingerprint: 227f410d
The agent is waiting and will only resume if approved.

approval> approve #4B6E617A

Approve "Commit the Approval Console and agent bridge"? [y/N] y
approved req_4b6e617abdad450aa558057a3c049a64
  summary: Commit the Approval Console and agent bridge
  actor: goldenheadband
  decided: 2026-10-30 14:21:20 UTC
The agent may now verify and execute the approved payload.
```

After the decision, the agent read the outcome and verified the exact bytes:

```text
status= approved
actor= goldenheadband
digest= 227f410dd05dd8677ada1e81d9dcbf455a338cdacfe1b509cff36b32df08327b
verified= true
```

Only then did it commit the approved files. The gate coordinated and audited the decision; it did not run the commit itself. That limitation is deliberate: a process that can run arbitrary commands can bypass the gate unless the tool loop or sandbox enforces it.

## Core API

```python
gate.propose(workflow_id=..., action=..., summary=..., requested_by=..., ttl=...,
             dedupe_key=None, quorum=None, policy_engine=None)
gate.get(request_id)                       # pure read, includes overdue flag and tally
gate.list(status=None, workflow_id=None, limit=100)  # pure read
gate.outcome(request_id)                   # pure read; None while pending/unswept
gate.votes(request_id)                     # pure read; ballots in sequence order
gate.pending(workflow_id=None, limit=100)  # sweeps, then returns unexpired pending rows
gate.sweep(request_id=None)                # records expiry transitions
gate.approve(request_id, responder=..., expected_digest=..., idempotency_key=..., reason=None)
    # -> Outcome at quorum, VoteReceipt while still pending
gate.reject(request_id, responder=..., expected_digest=..., idempotency_key=..., reason=None)
    # -> Outcome; a rejection is always terminal
gate.cancel(request_id, actor=..., idempotency_key=..., reason=None)
gate.wait(request_id, poll_interval=None, timeout=None)
await gate.wait_async(request_id, poll_interval=None, timeout=None)
gate.verified_action(outcome)
```

Important behavior:

- `propose()` canonicalizes and snapshots the action immediately. Mutating the caller's dictionary afterward cannot change the stored payload or digest.
- `quorum` defaults to `Quorum()`, the single-approver mode. Invalid quorum configuration raises `InvalidRequest` before anything is stored.
- `propose()` returns a `Proposal` with `auto_approved`, `policy_rule_id`, and `policy_reason` when a policy rule matched. The stored request is already approved and has a `system:policy` transition.
- `pending()` writes expiry transitions before listing. `get()`, `list()`, `outcome()`, and `votes()` never write.
- A dedupe key is scoped to `(workflow_id, dedupe_key)` and only deduplicates pending requests. Once terminal, the key can be reused. Do not reuse a key with a different quorum.
- `approve()` returns a `VoteReceipt` for a partial approval. Its `status` is always `PENDING`, with `approvals`, `rejections`, `required`, and `remaining`. At quorum it returns the terminal `Outcome`.
- `reject()` and `cancel()` always return `Outcome`.
- `wait()` and `wait_async()` expire an overdue request and return the expiry outcome. `wait_async()` performs store work on a worker thread and does not block the event loop.
- `verified_action()` requires an approved outcome, re-reads the request, and verifies both the stored digest and canonical round-trip. Execute from `verified.canonical_json` or `thaw_json(verified.action)`, not from the original mutable input.

The package exports the models (`Status`, `Quorum`, `Vote`, `VoteReceipt`, `Request`, `Outcome`, `PendingPage`, `Proposal`, `VerifiedAction`), errors, canonicalization helpers, clocks, both stores (`SqliteStore`, `MemoryStore`), and the policy types (`PolicyContext`, `AutoApproveRule`, `PolicyEngine`).

## CLI reference

```text
approval-gate --db approvals.db list [--workflow ID] [--limit N]
approval-gate --db approvals.db show ID
approval-gate --db approvals.db review [ID] --responder alice
    [--workflow ID] [--limit N]
approval-gate --db approvals.db approve ID --responder alice --digest HEX
    [--reason TEXT] [--idempotency-key KEY]
approval-gate --db approvals.db reject ID --responder bob --digest HEX
    --reason TEXT [--idempotency-key KEY]
approval-gate --db approvals.db cancel ID --actor agent:planner
    [--reason TEXT] [--idempotency-key KEY]
approval-gate --db approvals.db sweep
```

`--db` belongs before the subcommand.

Exit codes:

| Code | Meaning |
|---|---|
| 0 | Applied, ballot recorded, or replayed |
| 1 | Unexpected internal error |
| 2 | Request not found |
| 3 | Conflict, already decided, or already voted |
| 4 | Expired or cancelled |
| 5 | Digest mismatch |
| 6 | Invalid input, usage, or not a designated approver |

Terminal errors include the current status, actor, and time on stderr, so a client can reconcile without another call. A partial approval prints `approval recorded <id> (1/2); still pending` and exits `0`; the request remains open for the other designated approvers. `show` prints the quorum, approver set, tally, and recorded ballots.

`review` needs an interactive terminal and refuses to run when stdin is not a TTY. It is a convenience surface, not an authorization boundary. The low-level `approve` and `reject` commands remain available for automation.

## FastAPI demo

The HTTP adapter is illustrative, not a production service. It uses static bearer tokens mapped to identities and derives `requested_by`, `responder`, and `actor` from the authenticated principal. It denies self-approval and allows cancellation only by the requester.

```bash
uv run uvicorn --factory examples.fastapi_app:app_factory --port 8000
```

Default demo tokens:

| Token | Identity |
|---|---|
| `demo-agent-token` | `agent:planner` |
| `demo-alice-token` | `alice@corp` |
| `demo-bob-token` | `bob@corp` |

Override them with `APPROVAL_GATE_TOKENS`, a JSON object mapping token to identity, and set the database with `APPROVAL_GATE_DB`:

```bash
export APPROVAL_GATE_DB=approvals.db
export APPROVAL_GATE_TOKENS='{"token-agent":"agent:planner","token-alice":"alice@corp"}'
uv run uvicorn --factory examples.fastapi_app:app_factory --port 8000
```

Endpoints:

```text
GET  /approvals?workflow_id=...      # sweeps, then lists pending requests
GET  /approvals/{id}                 # pure read; quorum, votes, overdue, terminal outcome
POST /approvals                      # create a proposal; accepts quorum and approvers
POST /approvals/{id}/approve         # requires Idempotency-Key and expected_digest
POST /approvals/{id}/reject          # requires Idempotency-Key, expected_digest, reason
POST /approvals/{id}/cancel          # requires Idempotency-Key; requester only
```

Example flow:

```bash
curl -s -X POST http://127.0.0.1:8000/approvals \
  -H 'Authorization: Bearer demo-agent-token' \
  -H 'Content-Type: application/json' \
  -d '{
    "workflow_id": "order-1234",
    "action": {"tool": "send_email", "to": "customer@example.com"},
    "summary": "Send the shipping notification",
    "ttl_seconds": 3600,
    "quorum": 2,
    "approvers": ["alice@corp", "bob@corp"]
  }'
```

The response includes `deduplicated`, `auto_approved`, `policy_rule_id`, and `policy_reason`. Copy the returned `request.id` and `request.action_digest`:

```bash
export ID=<request-id>
export DIGEST=<action-digest>

curl -s -X POST "http://127.0.0.1:8000/approvals/$ID/approve" \
  -H 'Authorization: Bearer demo-alice-token' \
  -H 'Idempotency-Key: approval-1234' \
  -H 'Content-Type: application/json' \
  -d "{\"expected_digest\": \"$DIGEST\", \"reason\": \"looks good\"}"
```

An approval below quorum returns HTTP 202 with the ballot and current tally; the request is still pending. A second approver completes it and returns 200 with the outcome. Replaying the same request returns HTTP 200 with `"replayed": true` (or 202 for a replayed partial ballot). A different reason with the same key returns 409 `idempotency_conflict`; a later decision returns 409 `already_decided` with the current outcome; an actor outside the designated set returns 403 `not_an_approver`; a duplicate ballot returns 409 `already_voted`. Missing bearer tokens return 401, and the demo's self-approval denial returns 403.

## Security and operations

- **Authenticate outside the core.** Never trust a caller-supplied `requested_by` or `responder` in a production adapter. Derive them from your authenticated session.
- **Treat the digest as part of the approval.** The human approves the digest they saw. The gate refuses to apply it to different bytes, and `verified_action()` re-checks the bytes at execution time. The console shows a short fingerprint on the card and the full digest only in `details`; the decision still submits the full digest behind the scenes.
- **Do not trust `--as` as authentication.** The console and CLI record the identity they are given. Use an authenticated wrapper when multiple people can access the same machine or database.
- **Use downstream idempotency.** Pass the approval request ID to the external system, or maintain an outbox/dedupe table keyed by it. The gate cannot make a remote side effect exactly-once.
- **Do not edit the database by hand.** Triggers are defense in depth against application bugs, not a security boundary against a database owner who can drop them. Back up the file normally; retention and purge require a deliberate maintenance migration.
- **Callbacks are best-effort.** `on_transition` runs after commit for logging, metrics, or notification attempts. Exceptions are logged and swallowed. It is not a transactional outbox.
- **Keep waits bounded.** `wait()` raises `StillPending` after the caller timeout; the request remains pending and can be awaited again. The request's own TTL is the fail-closed deadline.
- **Treat policy rules as code.** A policy rule can approve without a human. Keep rules narrow, review changes like code, and remember that the `system:policy` transition records exactly which rule and reason matched. V2 has no user-authored policy DSL.
- **Design the approver set deliberately.** Designated approvers are immutable for the life of the request. An unresponsive approver causes expiry, not automatic substitution; delegation and escalation are deferred.
- **Migration is in place.** Opening a V1 database upgrades it to schema V2, preserving requests and transitions and treating legacy rows as single-approver requests. Back up the file before upgrading.

## Development

```bash
uv sync
uv run pytest
```

The suite covers:

- Exhaustive reducer states, events, and deadline boundaries, including quorum thresholds and terminal rejection.
- The same store contract against the memory and SQLite backends, including ballots, designated approvers, and policy auto-approval.
- SQLite triggers, append-only transitions and votes, payload tamper detection, restart, cross-process access, and multi-threaded races.
- V1→V2 migration on a populated database.
- Facade decisions, idempotency replay/conflict, callbacks, sync and async waits.
- Policy rule matching, first-match ordering, and fail-closed rule errors.
- Hypothesis-generated operation sequences checked against the invariants in the design.
- CLI exit codes and side effects; Approval Console commands, confirmation, expiry receipts, quorum display, and terminal escaping; agent-bridge propose/status/wait exit codes and quorum flags.
- HTTP status mapping, quorum body, 202 partial approvals, 403 non-approvers, and the demo policy.

No test uses real sleeps or the wall clock. Production code receives its clock, ID generator, and sleepers through dependency injection.

Build a wheel with:

```bash
uv build
```

## Layout

```text
src/approval_gate/
    models.py       domain models: quorum, votes, receipts, requests, outcomes
    payload.py      canonical JSON, FrozenJSON, digest verification
    state.py        pure reducer and transition table
    policy.py       PolicyContext, AutoApproveRule, PolicyEngine
    gate.py         facade, waits, validation, verified payloads
    clock.py        clocks, IDs, sync/async sleepers
    errors.py       typed error hierarchy
    serialization.py JSON-ready adapter helpers
    presentation.py human-readable action cards, quorum/tally labels, terminal escaping
    cli.py          human CLI, including interactive `review`
    stores/
        base.py     store protocol, result types, quorum validation
        migrations.py V1 -> V2 migration
        memory.py   in-memory store
        sqlite.py   durable SQLite store
        schema.sql  tables, indexes, triggers
examples/
    fastapi_app.py      bearer-token HTTP demo
    agent_tool.py       propose -> wait -> verify -> execute demo
    approval_console.py terminal human approval console
    agent_cli.py        non-blocking agent bridge (propose/status/wait)
    quorum_policy_demo.py end-to-end quorum + policy demo
tests/
docs/design.md
```

## Status

V2 is implemented in version `0.2.0`. The authoritative behavior, schema, API, and test contracts are in [docs/design.md](docs/design.md). V2 adds optional M-of-N quorum with append-only ballots and an always-allow policy engine, and migrates V1 databases in place. The terminal Approval Console and agent bridge are example adapters over the same public API; they are exercised by the test suite against a temporary SQLite database.

Deferred work includes delegation and escalation, a user-authored policy DSL, a core authorization hook, notification delivery and a transactional outbox, claim-based exactly-once execution, additional store backends, pub/sub or long-poll waiting, retention tooling, cursor pagination, batch approval, and editing a proposed payload inside the approval surface.

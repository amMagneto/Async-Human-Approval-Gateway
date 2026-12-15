from __future__ import annotations

from typing import Any

import pytest

from approval_gate.errors import InvalidRequest
from approval_gate.payload import canonicalize_action, freeze_canonical_action
from approval_gate.policy import (
    AutoApproveRule,
    PolicyContext,
    PolicyEngine,
)


def context(
    action: dict[str, Any] | None = None,
    *,
    workflow_id: str = "wf_1",
    requested_by: str = "agent:planner",
) -> PolicyContext:
    canonical = canonicalize_action(action or {})
    return PolicyContext(
        workflow_id=workflow_id,
        action=freeze_canonical_action(canonical),
        requested_by=requested_by,
    )


def test_dotted_paths_resolve_mappings_and_lists() -> None:
    ctx = context(
        {
            "tool": "write_file",
            "request": {"read_only": True},
            "files": [{"path": "/tmp/a"}, {"path": "/tmp/b"}],
        },
    )

    assert ctx.value_at("tool") == "write_file"
    assert ctx.value_at("request.read_only") is True
    assert ctx.value_at("files.1.path") == "/tmp/b"


@pytest.mark.parametrize(
    "path",
    [
        "missing",
        "files.2.path",
        "files.-1.path",
        "files.x.path",
        "count.child",
    ],
)
def test_unreachable_paths_do_not_match(path: str) -> None:
    rule = AutoApproveRule(
        rule_id="missing",
        reason="missing",
        field_equals={path: "sentinel"},
    )

    assert not rule.matches(
        context({"files": [{"path": "/tmp/a"}], "count": 3}),
    )


def test_rule_requires_at_least_one_criterion() -> None:
    with pytest.raises(InvalidRequest, match="no matching criteria"):
        AutoApproveRule(rule_id="empty", reason="nothing here")


def test_rule_validates_id_and_reason() -> None:
    with pytest.raises(InvalidRequest):
        AutoApproveRule(rule_id="", reason="x", workflow_ids=frozenset({"wf"}))
    with pytest.raises(InvalidRequest):
        AutoApproveRule(rule_id="r", reason="", workflow_ids=frozenset({"wf"}))


def test_all_specified_criteria_are_anded() -> None:
    rule = AutoApproveRule(
        rule_id="read-only",
        reason="safe read",
        workflow_ids=frozenset({"wf_1"}),
        field_equals={"tool": "read_file"},
        field_in={"scope": frozenset({"docs", "public"})},
        required_true=("request.read_only",),
    )

    assert rule.matches(
        context(
            {
                "tool": "read_file",
                "scope": "docs",
                "request": {"read_only": True},
            },
        ),
    )
    assert not rule.matches(
        context(
            {
                "tool": "read_file",
                "scope": "docs",
                "request": {"read_only": False},
            },
        ),
    )
    assert not rule.matches(
        context(
            {
                "tool": "read_file",
                "scope": "private",
                "request": {"read_only": True},
            },
        ),
    )
    assert not rule.matches(
        context(
            {
                "tool": "write_file",
                "scope": "docs",
                "request": {"read_only": True},
            },
        ),
    )
    assert not rule.matches(
        context(
            {
                "tool": "read_file",
                "scope": "docs",
                "request": {"read_only": True},
            },
            workflow_id="wf_2",
        ),
    )


def test_required_true_is_exactly_true() -> None:
    rule = AutoApproveRule(
        rule_id="true",
        reason="must be boolean true",
        required_true=("read_only",),
    )

    assert rule.matches(context({"read_only": True}))
    assert not rule.matches(context({"read_only": 1}))
    assert not rule.matches(context({"read_only": "true"}))
    assert not rule.matches(context({}))


def test_predicate_is_an_escape_hatch() -> None:
    rule = AutoApproveRule(
        rule_id="small-refund",
        reason="refund at or below 10 USD",
        predicate=lambda ctx: (
            ctx.action.get("currency") == "USD"
            and float(ctx.action.get("amount", 0)) <= 10.0
        ),
    )

    assert rule.matches(context({"currency": "USD", "amount": 10}))
    assert not rule.matches(context({"currency": "USD", "amount": 11}))
    assert not rule.matches(context({"currency": "EUR", "amount": 1}))


def test_field_in_requires_frozensets() -> None:
    with pytest.raises(InvalidRequest):
        AutoApproveRule(
            rule_id="bad",
            reason="bad",
            field_in={"tool": ["read_file"]},  # type: ignore[dict-item]
        )


def test_rule_mappings_are_immutable_after_construction() -> None:
    equals = {"tool": "read_file"}
    rule = AutoApproveRule(
        rule_id="immutable",
        reason="immutable",
        field_equals=equals,
    )
    equals["tool"] = "write_file"

    assert rule.matches(context({"tool": "read_file"}))
    with pytest.raises(TypeError):
        rule.field_equals["tool"] = "write_file"  # type: ignore[index]


def test_policy_engine_rejects_duplicates_and_bad_rules() -> None:
    rule = AutoApproveRule(
        rule_id="same",
        reason="same",
        workflow_ids=frozenset({"wf"}),
    )

    with pytest.raises(InvalidRequest, match="duplicate"):
        PolicyEngine((rule, rule))
    with pytest.raises(InvalidRequest):
        PolicyEngine((object(),))  # type: ignore[arg-type]


def test_first_matching_rule_wins() -> None:
    first = AutoApproveRule(
        rule_id="first",
        reason="first",
        workflow_ids=frozenset({"wf_1"}),
    )
    second = AutoApproveRule(
        rule_id="second",
        reason="second",
        workflow_ids=frozenset({"wf_1"}),
    )
    engine = PolicyEngine((first, second))

    match = engine.evaluate(context({"tool": "anything"}))

    assert match is not None
    assert match.rule_id == "first"
    assert match.reason == "first"


def test_no_match_returns_none() -> None:
    engine = PolicyEngine(
        (
            AutoApproveRule(
                rule_id="docs",
                reason="docs only",
                workflow_ids=frozenset({"docs"}),
            ),
        ),
    )

    assert engine.evaluate(context({"tool": "read_file"})) is None
    assert PolicyEngine().evaluate(context()) is None


def test_rule_exceptions_fail_closed_and_later_rules_still_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def explode(_context: PolicyContext) -> bool:
        raise RuntimeError("broken predicate")

    broken = AutoApproveRule(
        rule_id="broken",
        reason="broken",
        predicate=explode,
    )
    fallback = AutoApproveRule(
        rule_id="fallback",
        reason="still safe",
        field_equals={"tool": "read_file"},
    )
    engine = PolicyEngine((broken, fallback))

    with caplog.at_level("ERROR", logger="approval_gate.policy"):
        match = engine.evaluate(context({"tool": "read_file"}))

    assert match is not None
    assert match.rule_id == "fallback"
    assert "policy rule broken failed" in caplog.text


def test_context_rejects_invalid_persisted_fields() -> None:
    with pytest.raises(InvalidRequest):
        PolicyContext(
            workflow_id="",
            action=freeze_canonical_action(b"{}"),
            requested_by="agent",
        )
    with pytest.raises(InvalidRequest):
        PolicyContext(
            workflow_id="wf",
            action={"tool": "read_file"},  # type: ignore[arg-type]
            requested_by="agent",
        )

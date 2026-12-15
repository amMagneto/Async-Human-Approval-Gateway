"""Always-allow policy rules for non-blocking auto-approval.

The policy layer is deliberately small and fail-closed.  Rules are code (or
validated configuration treated as code), they see only fields that will be
persisted with the request, and a rule that raises is treated as no match.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from .errors import InvalidRequest
from .payload import FrozenJSON, is_frozen_json

__all__ = [
    "PolicyContext",
    "PolicyMatch",
    "AutoApproveRule",
    "PolicyEngine",
]

_LOG = logging.getLogger(__name__)

_MISSING = object()


@dataclass(frozen=True, slots=True)
class PolicyContext:
    """The persisted facts a rule may inspect."""

    workflow_id: str
    action: FrozenJSON
    requested_by: str

    def __post_init__(self) -> None:
        if not isinstance(self.workflow_id, str) or not self.workflow_id:
            raise InvalidRequest("policy workflow_id must be non-empty")
        if not isinstance(self.requested_by, str) or not self.requested_by:
            raise InvalidRequest("policy requested_by must be non-empty")
        if not is_frozen_json(self.action):
            raise InvalidRequest("policy action must be frozen JSON")

    def value_at(self, path: str) -> Any:
        """Resolve a dotted path in an immutable copy of the action."""

        return _value_at(self.action, path)


@dataclass(frozen=True, slots=True)
class PolicyMatch:
    """The rule that allowed an action."""

    rule_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class AutoApproveRule:
    """One conjunction of matching criteria.

    At least one criterion must be present.  All specified criteria must
    match.  An empty rule is rejected so a typo cannot become "approve
    everything".
    """

    rule_id: str
    reason: str
    workflow_ids: frozenset[str] | None = None
    field_equals: Mapping[str, Any] = field(default_factory=dict)
    field_in: Mapping[str, frozenset[Any]] = field(default_factory=dict)
    required_true: tuple[str, ...] = ()
    predicate: Callable[[PolicyContext], bool] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.rule_id, str) or not self.rule_id:
            raise InvalidRequest("rule_id must be a non-empty string")
        if not isinstance(self.reason, str) or not self.reason:
            raise InvalidRequest("rule reason must be a non-empty string")
        if self.workflow_ids is not None:
            if not isinstance(self.workflow_ids, frozenset) or not all(
                isinstance(item, str) and item for item in self.workflow_ids
            ):
                raise InvalidRequest(
                    "workflow_ids must be a frozenset of non-empty strings",
                )
        if not isinstance(self.field_equals, Mapping):
            raise InvalidRequest("field_equals must be a mapping")
        if not isinstance(self.field_in, Mapping):
            raise InvalidRequest("field_in must be a mapping")
        if not isinstance(self.required_true, tuple):
            raise InvalidRequest("required_true must be a tuple")
        if self.predicate is not None and not callable(self.predicate):
            raise InvalidRequest("predicate must be callable")
        if not all(
            isinstance(path, str) and path for path in self.field_equals
        ):
            raise InvalidRequest("field_equals paths must be non-empty strings")
        if not all(isinstance(path, str) and path for path in self.field_in):
            raise InvalidRequest("field_in paths must be non-empty strings")
        if not all(
            isinstance(path, str) and path for path in self.required_true
        ):
            raise InvalidRequest(
                "required_true paths must be non-empty strings",
            )

        normalized_in: dict[str, frozenset[Any]] = {}
        for path, allowed in self.field_in.items():
            if not isinstance(allowed, frozenset):
                raise InvalidRequest(
                    "field_in values must be frozensets of allowed values",
                )
            normalized_in[path] = allowed

        object.__setattr__(
            self,
            "field_equals",
            MappingProxyType(dict(self.field_equals)),
        )
        object.__setattr__(
            self,
            "field_in",
            MappingProxyType(normalized_in),
        )

        if not (
            self.workflow_ids is not None
            or self.field_equals
            or self.field_in
            or self.required_true
            or self.predicate is not None
        ):
            raise InvalidRequest(
                f"rule {self.rule_id!r} has no matching criteria",
            )

    def matches(self, context: PolicyContext) -> bool:
        if self.workflow_ids is not None:
            if context.workflow_id not in self.workflow_ids:
                return False

        for path, expected in self.field_equals.items():
            actual = context.value_at(path)
            if actual is _MISSING or actual != expected:
                return False

        for path, allowed in self.field_in.items():
            actual = context.value_at(path)
            if actual is _MISSING or actual not in allowed:
                return False

        for path in self.required_true:
            if context.value_at(path) is not True:
                return False

        if self.predicate is not None and not self.predicate(context):
            return False
        return True


class PolicyEngine:
    """Ordered rules; the first match wins and errors fail closed."""

    def __init__(self, rules: Iterable[AutoApproveRule] = ()) -> None:
        seen: list[AutoApproveRule] = []
        identifiers: set[str] = set()
        for rule in rules:
            if not isinstance(rule, AutoApproveRule):
                raise InvalidRequest("policy rules must be AutoApproveRule")
            if rule.rule_id in identifiers:
                raise InvalidRequest(
                    f"duplicate policy rule id: {rule.rule_id!r}",
                )
            identifiers.add(rule.rule_id)
            seen.append(rule)
        self._rules = tuple(seen)

    @property
    def rules(self) -> tuple[AutoApproveRule, ...]:
        return self._rules

    def evaluate(self, context: PolicyContext) -> PolicyMatch | None:
        for rule in self._rules:
            try:
                if rule.matches(context):
                    return PolicyMatch(
                        rule_id=rule.rule_id,
                        reason=rule.reason,
                    )
            except Exception:
                _LOG.exception(
                    "policy rule %s failed; treating it as no match",
                    rule.rule_id,
                )
        return None


def _value_at(value: FrozenJSON, path: str) -> Any:
    current: Any = value
    for part in path.split("."):
        if isinstance(current, Mapping):
            if part not in current:
                return _MISSING
            current = current[part]
            continue
        if isinstance(current, tuple):
            try:
                index = int(part)
            except ValueError:
                return _MISSING
            if index < 0 or index >= len(current):
                return _MISSING
            current = current[index]
            continue
        return _MISSING
    return current

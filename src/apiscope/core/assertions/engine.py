"""Assertion evaluation engine coordinating dispatch across specialized evaluators.

Implements the Strategy pattern, providing a centralized registry, isolated
error handling per assertion, and aggregate summary generation.
"""

import math
import re
from collections.abc import Sequence
from typing import Any

import jsonpath_ng

from apiscope.core.assertions.evaluators import (
    BaseAssertionEvaluator,
    HeaderAssertionEvaluator,
    JsonPathAssertionEvaluator,
    JsonSchemaAssertionEvaluator,
    ResponseTimeAssertionEvaluator,
    StatusAssertionEvaluator,
    local_schema_validator,
)
from apiscope.core.assertions.models import AssertionResult, AssertionSummary
from apiscope.core.contracts import AssertionEngineProtocol
from apiscope.core.models import HttpResponse


class AssertionEngine(AssertionEngineProtocol):
    """Core assertion evaluation engine implementing the Strategy design pattern.

    Dispatches declarative assertion definitions to registered evaluators, aggregates
    individual outcomes, and ensures evaluation failures never crash test execution.
    """

    def __init__(
        self,
        registry: dict[str, BaseAssertionEvaluator] | None = None,
    ) -> None:
        """Initialize engine with standard built-in evaluators."""
        self._registry: dict[str, BaseAssertionEvaluator] = {}
        self._register_defaults()
        if registry:
            for k, v in registry.items():
                self.register_evaluator(k, v)

    def _register_defaults(self) -> None:
        """Register default strategies for all supported assertion types."""
        status_evaluator = StatusAssertionEvaluator()
        time_evaluator = ResponseTimeAssertionEvaluator()
        header_evaluator = HeaderAssertionEvaluator()
        jsonpath_evaluator = JsonPathAssertionEvaluator()
        schema_evaluator = JsonSchemaAssertionEvaluator()

        self.register_evaluator("status", status_evaluator)
        self.register_evaluator("max_time_ms", time_evaluator)
        self.register_evaluator("header_exists", header_evaluator)
        self.register_evaluator("header_equals", header_evaluator)
        self.register_evaluator("header", header_evaluator)
        self.register_evaluator("jsonpath", jsonpath_evaluator)
        self.register_evaluator("json_schema", schema_evaluator)
        self.register_evaluator("schema", schema_evaluator)

    def register_evaluator(
        self,
        assertion_type: str,
        evaluator: BaseAssertionEvaluator,
    ) -> None:
        """Register or override an assertion evaluator strategy.

        Args:
            assertion_type: The identifier string (case-insensitive).
            evaluator: BaseAssertionEvaluator strategy instance.
        """
        self._registry[assertion_type.strip().lower()] = evaluator

    def get_evaluator(self, assertion_type: str) -> BaseAssertionEvaluator | None:
        """Retrieve registered evaluator for a given assertion type."""
        return self._registry.get(assertion_type.strip().lower())

    def _definition_error(self, rule: Any) -> str | None:
        if not isinstance(rule, dict):
            return "Assertion must be a dictionary mapping."
        raw_type = rule.get("type")
        if not isinstance(raw_type, str) or not raw_type.strip():
            return "Assertion is missing required 'type' field."
        kind = raw_type.strip().lower()
        if kind not in self._registry:
            return f"Unknown assertion type '{raw_type}'. Supported types: {', '.join(sorted(self._registry))}"
        if kind == "status":
            if "equals" in rule:
                code = rule["equals"]
                if type(code) is not int or not 100 <= code <= 599:
                    return "Status must be an integer between 100 and 599."
            elif "range" in rule:
                bounds = rule["range"]
                if (
                    not isinstance(bounds, (list, tuple))
                    or len(bounds) != 2
                    or not all(type(v) is int and 100 <= v <= 599 for v in bounds)
                ):
                    return (
                        "Invalid status range: expected two integer HTTP status codes."
                    )
                if bounds[0] > bounds[1]:
                    return (
                        "Invalid status range: lower bound cannot exceed upper bound."
                    )
            else:
                return "Status assertion missing required condition."
        elif kind == "max_time_ms":
            v = rule.get("value")
            if (
                type(v) not in (int, float)
                or v < 0
                or (isinstance(v, float) and not math.isfinite(v))
            ):
                return "Response time limit must be a non-negative number."
        elif kind in {"header", "header_exists", "header_equals"}:
            if not isinstance(rule.get("name"), str) or not rule["name"].strip():
                return "Header assertion missing required string 'name'."
            if kind == "header_equals" and "equals" not in rule:
                return "Header equality assertion requires 'equals'."
        elif kind == "jsonpath":
            try:
                if not isinstance(rule.get("path"), str):
                    return "Invalid JSONPath expression: missing path."
                jsonpath_ng.parse(rule["path"])
            except Exception:
                return "Invalid JSONPath expression."
            if not {
                "equals",
                "contains",
                "greater_than",
                "regex",
                "type_check",
            }.intersection(rule):
                return "JSONPath assertion missing condition."
            if "regex" in rule:
                try:
                    if not isinstance(rule["regex"], str):
                        return "Invalid regex pattern."
                    re.compile(rule["regex"])
                except (re.error, OverflowError):
                    return "Invalid regex pattern."
            if "greater_than" in rule:
                threshold = rule["greater_than"]
                if type(threshold) not in (int, float) or (
                    isinstance(threshold, float) and not math.isfinite(threshold)
                ):
                    return "greater_than requires a finite numeric threshold (excluding bool)."
            if "type_check" in rule and str(rule["type_check"]).strip().lower() not in {
                "string",
                "integer",
                "number",
                "boolean",
                "object",
                "array",
                "null",
            }:
                return "Unsupported type_check."
        elif kind in {"schema", "json_schema"}:
            schema = rule.get("schema")
            if not isinstance(schema, dict) or not schema:
                return "JSON Schema assertion missing required 'schema' dictionary."
            try:
                local_schema_validator(schema)
            except Exception:
                return "Invalid JSON Schema definition."
        return None

    def validate_rules(self, rules: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return indexed configuration errors without evaluating a response."""
        if (
            not isinstance(rules, Sequence)
            or isinstance(rules, (str, bytes))
            or not rules
        ):
            return [
                {
                    "index": None,
                    "message": "Expected a non-empty sequence of assertion rules.",
                }
            ]
        return [
            {"index": index, "message": issue}
            for index, rule in enumerate(rules)
            if (issue := self._definition_error(rule)) is not None
        ]

    def evaluate(
        self,
        response: HttpResponse,
        rules: Sequence[dict[str, Any]],
    ) -> AssertionSummary:
        """Evaluate declarative assertion rules against an observed HTTP response.

        Args:
            response: Observed HTTP response domain model.
            rules: Sequence of assertion definition dictionaries.

        Returns:
            AssertionSummary capturing aggregate status and individual results.
        """
        if not rules:
            return AssertionSummary(
                total=0,
                passed=0,
                failed=0,
                success=False,
                verified=False,
                message="No assertions configured - verification incomplete",
                results=[],
            )

        results: list[AssertionResult] = []

        for rule in rules:
            issue = self._definition_error(rule)
            raw_type = rule.get("type") if isinstance(rule, dict) else None
            if issue:
                results.append(
                    AssertionResult(
                        str(raw_type or "unknown"),
                        False,
                        "valid assertion definition",
                        None,
                        issue,
                        evaluation_error=True,
                    )
                )
                continue
            kind = raw_type.strip().lower()
            evaluator = self._registry[kind]
            try:
                result = evaluator.evaluate({**rule, "type": kind}, response)
                results.append(result)
            except Exception as err:
                results.append(
                    AssertionResult(
                        assertion_type=raw_type,
                        passed=False,
                        expected="successful evaluation",
                        actual=type(err).__name__,
                        evaluation_error=True,
                        message=(
                            f"Unexpected error evaluating '{raw_type}' assertion: {type(err).__name__}"
                        ),
                    )
                )

        total = len(results)
        passed = sum(1 for r in results if r.passed)
        failed = total - passed
        success = failed == 0 and total > 0
        verified = total > 0
        message = (
            f"All {total} assertions passed"
            if success
            else f"{failed} of {total} assertions failed"
        )

        return AssertionSummary(
            total=total,
            passed=passed,
            failed=failed,
            success=success,
            verified=verified,
            results=results,
            message=message,
        )

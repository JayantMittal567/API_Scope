"""Shared, conservative interpretation of stored execution evidence."""

from __future__ import annotations

from typing import Any


def case_evidence(case: Any) -> dict[str, Any]:
    status = getattr(
        getattr(case, "status", None), "value", getattr(case, "status", None)
    )
    passed = getattr(case, "assertion_passed", None)
    evaluation_error = getattr(case, "assertion_evaluation_error", None)
    verified = bool(getattr(case, "verified", False))
    dispatch = getattr(case, "dispatch_attempted", None)
    code = getattr(case, "status_code", None)
    blocked = getattr(case, "policy_blocked", None)
    contradictory_dispatch = dispatch is False and (
        code is not None or status not in {"BLOCKED", "SKIPPED"}
    )
    valid_response = type(code) is int and 100 <= code <= 599
    attempted = not contradictory_dispatch and (
        dispatch is True or (dispatch is None and valid_response)
    )
    uncertain_dispatch = (
        (dispatch is None and code is None)
        or contradictory_dispatch
        or (code is not None and not valid_response)
    )
    completed = attempted and valid_response
    extraction_failed = bool(getattr(case, "extraction_errors", None))
    if blocked is True or status == "BLOCKED":
        outcome = "blocked"
    elif status == "SKIPPED":
        outcome = "skipped"
    elif status == "ERROR" and dispatch is False and not valid_response:
        outcome = "pre_dispatch_error"
    elif contradictory_dispatch and status == "FAILED":
        outcome = "unverified_failure"
    elif contradictory_dispatch:
        outcome = "unknown"
    elif status == "CLEANUP_FAILED":
        outcome = "cleanup_failure"
    elif extraction_failed:
        outcome = "extraction_failure"
    elif evaluation_error is True:
        outcome = "evaluation_error"
    elif status == "ERROR" and not attempted:
        outcome = "pre_dispatch_error"
    elif status == "ERROR":
        outcome = "execution_error"
    elif (
        status not in {"BLOCKED", "SKIPPED"}
        and blocked is not True
        and passed is False
        and evaluation_error is False
        and attempted
        and valid_response
    ):
        outcome = "assertion_failure"
    elif (
        status == "FAILED"
        and passed is None
        and not verified
        and attempted
        and valid_response
    ):
        outcome = "unverified_failure"
    elif (
        status == "PASSED"
        and verified
        and passed is True
        and evaluation_error is False
        and attempted
        and valid_response
        and not extraction_failed
        and blocked is not True
    ):
        outcome = "verified_pass"
    elif status == "PASSED" and attempted and valid_response:
        outcome = "unverified_pass"
    elif status == "FAILED":
        outcome = "unverified_failure"
    else:
        outcome = "unknown"
    return {
        "status": status,
        "verified": verified,
        "assertion_passed": passed,
        "assertion_evaluation_error": evaluation_error,
        "dispatch_attempted": dispatch,
        "policy_blocked": blocked,
        "status_code": code,
        "extraction_failed": extraction_failed,
        "attempted": attempted,
        "completed": completed,
        "uncertain_dispatch": uncertain_dispatch,
        "outcome": outcome,
    }

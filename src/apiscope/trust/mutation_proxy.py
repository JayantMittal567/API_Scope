"""Deterministic offline response mutation and oracle qualification.

Trusted replay exchanges are supplied by the caller. This module never acquires
live baselines and its executor fails closed when a request does not match them.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from apiscope.core.assertions.engine import AssertionEngine
from apiscope.core.cancellation import JobCanceledError
from apiscope.core.exceptions import ExecutionSafetyError
from apiscope.core.logging_config import is_sensitive_header_name
from apiscope.core.models import (
    ApiKeyAuth,
    BasicAuth,
    BearerAuth,
    HttpRequest,
    HttpResponse,
)
from apiscope.core.results import CaseStatus, RunResult
from apiscope.core.run_service import RunService
from apiscope.core.safety import ExecutionSafetyPolicy
from apiscope.definitions.collection import TestCollection
from apiscope.definitions.environment import Environment
from apiscope.definitions.models import DefinitionStatus

REPORT_VERSION = "1.0"
CATALOGUE_VERSION = "1.0"
MAX_CANDIDATES = 100
MAX_RESPONSE_BYTES = 65536
MAX_JSON_DEPTH = 16
MAX_CAPTURE_COUNT = 1000
MAX_HEADER_COUNT = 100
MAX_HEADER_BYTES = 32768
MAX_JSON_WORK = 400
MAX_CAMPAIGN_SECONDS = 60.0
MAX_REQUEST_BODY_BYTES = 65536
MAX_REQUEST_HEADER_COUNT = 100
MAX_REQUEST_HEADER_BYTES = 32768
MAX_URL_PARAMS_BYTES = 65536
MAX_RETAINED_CAPTURE_BYTES = 16 * 1024 * 1024
_monotonic = time.monotonic


class MutantOutcome(StrEnum):
    KILLED = "KILLED"
    SURVIVED = "SURVIVED"
    INVALID = "INVALID"
    UNSUPPORTED = "UNSUPPORTED"
    EQUIVALENT = "EQUIVALENT"
    INCONCLUSIVE = "INCONCLUSIVE"
    CANCELED = "CANCELED"
    TIMED_OUT = "TIMED_OUT"


@dataclass(frozen=True)
class ReplayExchange:
    """Private trusted capture; request values and response body are never reported."""

    test_name: str
    module: str
    row_index: int | None
    ordinal: int
    request: HttpRequest = field(repr=False, compare=False)
    response: HttpResponse = field(repr=False, compare=False)
    generated_correlation_id: bool = False


class CaptureLimitError(ValueError):
    """A live request/response cannot be safely retained for offline replay."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


@dataclass(frozen=True, repr=False)
class _PendingCapture:
    test_name: str
    module: str
    row_index: int | None
    request: HttpRequest = field(repr=False)
    request_bytes: int
    generated_correlation_id: bool


class ReplayCapture:
    """Bounded transient observer for completed RunService executor calls."""

    def __init__(self) -> None:
        self.exchanges: list[ReplayExchange] = []
        self.retained_bytes = 0

    @staticmethod
    def _request_size(request: HttpRequest) -> int:
        header_size = sum(
            len(name.encode("utf-8")) + len(value.encode("utf-8"))
            for name, value in request.headers.items()
        )
        if (
            len(request.headers) > MAX_REQUEST_HEADER_COUNT
            or header_size > MAX_REQUEST_HEADER_BYTES
        ):
            raise CaptureLimitError("capture_request_headers_limit")
        try:
            url_params = json.dumps(
                [request.url, request.params],
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            if isinstance(request.body, (bytes, bytearray)):
                body_size = len(request.body)
            else:
                body_size = len(
                    json.dumps(
                        request.body,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode("utf-8")
                )
            auth = request.auth
            if isinstance(auth, BearerAuth):
                auth_data = ["bearer", auth.token]
            elif isinstance(auth, BasicAuth):
                auth_data = ["basic", auth.username, auth.password]
            elif isinstance(auth, ApiKeyAuth):
                auth_data = ["api_key", auth.name, auth.location.value, auth.value]
            elif auth is None:
                auth_data = None
            else:
                raise CaptureLimitError("capture_request_auth_unsupported")
            auth_size = len(
                json.dumps(
                    auth_data,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            )
        except CaptureLimitError:
            raise
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise CaptureLimitError("capture_request_representation_invalid") from exc
        if body_size > MAX_REQUEST_BODY_BYTES:
            raise CaptureLimitError("capture_request_body_limit")
        if len(url_params) > MAX_URL_PARAMS_BYTES:
            raise CaptureLimitError("capture_request_url_params_limit")
        return header_size + body_size + len(url_params) + auth_size

    @staticmethod
    def _response_size(response: HttpResponse) -> int:
        header_size = sum(
            len(name.encode("utf-8")) + len(value.encode("utf-8"))
            for name, value in response.headers.items()
        )
        if len(response.headers) > MAX_HEADER_COUNT or header_size > MAX_HEADER_BYTES:
            raise CaptureLimitError("capture_response_headers_limit")
        body_size = len(response.body.encode("utf-8"))
        if body_size > MAX_RESPONSE_BYTES:
            raise CaptureLimitError("capture_response_body_limit")
        return header_size + body_size

    def before_dispatch(
        self,
        *,
        test_name: str,
        module: str,
        row_index: int | None,
        request: HttpRequest,
        generated_correlation_id: bool,
    ) -> _PendingCapture:
        if len(self.exchanges) >= MAX_CAPTURE_COUNT:
            raise CaptureLimitError("capture_count_limit")
        request_bytes = self._request_size(request)
        if self.retained_bytes + request_bytes > MAX_RETAINED_CAPTURE_BYTES:
            raise CaptureLimitError("capture_total_bytes_limit")
        snapshot = copy.deepcopy(request)
        self.retained_bytes += request_bytes
        return _PendingCapture(
            test_name,
            module,
            row_index,
            snapshot,
            request_bytes,
            generated_correlation_id,
        )

    def after_response(self, pending: _PendingCapture, response: HttpResponse) -> None:
        try:
            response_bytes = self._response_size(response)
        except CaptureLimitError:
            self.retained_bytes -= pending.request_bytes
            raise
        if self.retained_bytes + response_bytes > MAX_RETAINED_CAPTURE_BYTES:
            self.retained_bytes -= pending.request_bytes
            raise CaptureLimitError("capture_total_bytes_limit")
        response_snapshot = copy.deepcopy(response)
        self.retained_bytes += response_bytes
        self.exchanges.append(
            ReplayExchange(
                pending.test_name,
                pending.module,
                pending.row_index,
                len(self.exchanges),
                pending.request,
                response_snapshot,
                pending.generated_correlation_id,
            )
        )

    def discard(self, pending: _PendingCapture | None) -> None:
        if pending is not None:
            self.retained_bytes -= pending.request_bytes

    def clear(self) -> None:
        self.exchanges.clear()
        self.retained_bytes = 0

    def __repr__(self) -> str:
        return f"ReplayCapture(exchange_count={len(self.exchanges)})"


@dataclass(frozen=True)
class MutationCandidate:
    mutation_id: str
    target_index: int
    category: str
    location: str
    status_code: int
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    body: str = field(repr=False)


@dataclass(frozen=True)
class MutantResult:
    mutation_id: str
    target_name: str
    category: str
    outcome: MutantOutcome
    reason_code: str
    diagnostic: str = ""


@dataclass(frozen=True)
class CandidateBatch:
    candidates: tuple[MutationCandidate, ...]
    truncated: bool
    omitted_lower_bound: int
    exclusions: dict[str, int]

    def __iter__(self):
        # Retain the original two-value helper unpacking convention.
        yield list(self.candidates)
        yield self.omitted_lower_bound


@dataclass(frozen=True)
class MutationReport:
    schema_version: str
    catalogue_version: str
    baseline_fingerprint: str
    target_identity: str
    complete: bool
    candidates_generated: int
    candidates_omitted: int
    truncated: bool
    killed: int
    survived: int
    excluded: dict[str, int]
    oracle_kill_score: float | None
    mutants: tuple[MutantResult, ...]
    settings: dict[str, Any] = field(default_factory=dict)
    campaign_reason: str | None = None
    generation_exclusions: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        targets: dict[str, dict[str, int]] = {}
        for mutant in self.mutants:
            counts = targets.setdefault(
                mutant.target_name,
                {"killed": 0, "survived": 0, "excluded": 0},
            )
            if mutant.outcome == MutantOutcome.KILLED:
                counts["killed"] += 1
            elif mutant.outcome == MutantOutcome.SURVIVED:
                counts["survived"] += 1
            else:
                counts["excluded"] += 1
        return {
            "schema_version": self.schema_version,
            "catalogue_version": self.catalogue_version,
            "baseline_fingerprint": self.baseline_fingerprint,
            "target_identity": self.target_identity,
            "settings": dict(self.settings),
            "complete": self.complete,
            "score_is_partial": self.oracle_kill_score is not None
            and not self.complete,
            "campaign_reason": self.campaign_reason,
            "generation_exclusions": dict(sorted(self.generation_exclusions.items())),
            "candidate_counts": {
                "generated": self.candidates_generated,
                "omitted_lower_bound": self.candidates_omitted,
                "truncated": self.truncated,
            },
            "outcome_counts": {
                "killed": self.killed,
                "survived": self.survived,
                "excluded": dict(sorted(self.excluded.items())),
            },
            "oracle_kill_score": self.oracle_kill_score,
            "targets": dict(sorted(targets.items())),
            "mutants": [
                {
                    "mutation_id": m.mutation_id,
                    "target": m.target_name,
                    "category": m.category,
                    "outcome": m.outcome.value,
                    "reason_code": m.reason_code,
                    "diagnostic": m.diagnostic[:240],
                }
                for m in self.mutants
            ],
        }


class ReplayMismatchError(RuntimeError):
    """Raised when the current request does not match a trusted replay exchange."""


def _request_key(
    request: HttpRequest, *, ignore_generated_correlation_id: bool = False
) -> tuple[Any, ...]:
    auth: tuple[Any, ...] | None = None
    if isinstance(request.auth, BearerAuth):
        auth = ("bearer", request.auth.token)
    elif isinstance(request.auth, BasicAuth):
        auth = ("basic", request.auth.username, request.auth.password)
    elif isinstance(request.auth, ApiKeyAuth):
        auth = (
            "api_key",
            request.auth.name,
            request.auth.location.value,
            request.auth.value,
        )
    elif request.auth is not None:
        raise ReplayMismatchError(
            "Unsupported authentication model for replay matching"
        )
    try:
        if isinstance(request.body, bytes):
            body = ("bytes", request.body.hex())
        elif isinstance(request.body, bytearray):
            body = ("bytes", bytes(request.body).hex())
        else:
            body = json.dumps(
                request.body,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        params = json.dumps(
            request.params,
            sort_keys=False,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ReplayMismatchError(
            "Unsupported request body for replay matching"
        ) from exc
    if not math.isfinite(float(request.timeout)):
        raise ReplayMismatchError("Unsupported request timeout for replay matching")
    return (
        request.method.value,
        request.url,
        tuple(
            (key.lower(), value)
            for key, value in request.headers.items()
            if not (
                ignore_generated_correlation_id and key.lower() == "x-correlation-id"
            )
        ),
        params,
        request.body_type.value,
        body,
        auth,
        request.timeout,
        request.max_retries,
        request.follow_redirects,
        request.retry_non_idempotent,
    )


class OfflineReplayExecutor:
    """RunService executor backed only by ordered, exact request captures."""

    def __init__(
        self,
        exchanges: Sequence[ReplayExchange],
        mutation: MutationCandidate | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> None:
        self._exchanges = tuple(exchanges)
        self._index = 0
        self._mutation = mutation
        self._cancel = cancel
        self.mutation_applied = False

    def execute(
        self,
        request: HttpRequest,
        safety_policy: ExecutionSafetyPolicy | None = None,
        environment: Any = None,
    ) -> HttpResponse:
        if self._cancel and self._cancel():
            raise JobCanceledError("Mutation replay canceled")
        if safety_policy is not None:
            decision = safety_policy.evaluate(request=request, environment=environment)
            if not decision.permitted:
                raise ExecutionSafetyError(
                    decision.reason or "Replay safety policy rejected request"
                )
        if self._index >= len(self._exchanges):
            raise ReplayMismatchError("Unexpected replay request")
        exchange = self._exchanges[self._index]
        if _request_key(
            request, ignore_generated_correlation_id=exchange.generated_correlation_id
        ) != _request_key(
            exchange.request,
            ignore_generated_correlation_id=exchange.generated_correlation_id,
        ):
            raise ReplayMismatchError("Replay request did not match trusted capture")
        index = self._index
        self._index += 1
        response = copy.deepcopy(exchange.response)
        if self._mutation is not None and index == self._mutation.target_index:
            self.mutation_applied = True
            response = HttpResponse(
                status_code=self._mutation.status_code,
                headers=dict(self._mutation.headers),
                body=self._mutation.body,
                elapsed_ms=response.elapsed_ms,
                url=response.url,
            )
        return response

    def assert_consumed(self) -> None:
        if self._index != len(self._exchanges):
            raise ReplayMismatchError("Replay ended before all captures were consumed")


def _json_depth(value: Any, depth: int = 0) -> int:
    if depth > MAX_JSON_DEPTH:
        return depth
    if isinstance(value, dict):
        return max((_json_depth(v, depth + 1) for v in value.values()), default=depth)
    if isinstance(value, list):
        return max((_json_depth(v, depth + 1) for v in value), default=depth)
    return depth


def _strict_json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is bool and type(right) is bool and left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return (
            not isinstance(left, bool) and not isinstance(right, bool) and left == right
        )
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _strict_json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _strict_json_equal(left[key], right[key]) for key in left
        )
    return left == right


def _valid_json_numbers(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_valid_json_numbers(child) for child in value.values())
    if isinstance(value, list):
        return all(_valid_json_numbers(child) for child in value)
    return True


def _path_text(tokens: tuple[str | int, ...]) -> str:
    if not tokens:
        return "$"
    return "/" + "/".join(
        str(token).replace("~", "~0").replace("/", "~1") for token in tokens
    )


def _iter_json_mutations(value: Any):
    """Yield bounded, assertion-independent semantic mutations lazily."""
    work = 0
    limit_reported = False

    def walk(node: Any, tokens: tuple[str | int, ...], depth: int):
        nonlocal work, limit_reported
        if depth > MAX_JSON_DEPTH:
            if not limit_reported:
                limit_reported = True
                yield ("__depth_limit__", (), None)
            return
        if work >= MAX_JSON_WORK:
            if not limit_reported:
                limit_reported = True
                yield ("__work_limit__", (), None)
            return
        if isinstance(node, dict):
            for key in sorted(node):
                work += 1
                if work > MAX_JSON_WORK:
                    if not limit_reported:
                        limit_reported = True
                        yield ("__work_limit__", (), None)
                    return
                child_tokens = (*tokens, key)
                yield (
                    "remove",
                    child_tokens,
                    _edit(value, child_tokens, "remove", None),
                )
                yield from walk(node[key], child_tokens, depth + 1)
            if not node:
                work += 1
                tokens_for_add = (*tokens, "apiscope_mutant")
                yield (
                    "add",
                    tokens_for_add,
                    _edit(value, tokens_for_add, "set", "mutated"),
                )
        elif isinstance(node, list):
            for index, child in enumerate(node):
                work += 1
                if work > MAX_JSON_WORK:
                    if not limit_reported:
                        limit_reported = True
                        yield ("__work_limit__", (), None)
                    return
                child_tokens = (*tokens, index)
                yield (
                    "remove",
                    child_tokens,
                    _edit(value, child_tokens, "remove", None),
                )
                yield from walk(child, child_tokens, depth + 1)
            if not node:
                work += 1
                tokens_for_add = (*tokens, 0)
                yield (
                    "append",
                    tokens_for_add,
                    _edit(value, tokens_for_add, "append", "mutated"),
                )
        else:
            if isinstance(node, bool):
                replacements = [("boolean", not node), ("number", int(node) + 2)]
            elif isinstance(node, (int, float)):
                replacements = [("number", node + 1), ("string", str(node))]
            elif isinstance(node, str):
                replacements = [
                    ("string", node + "_mutated"),
                    ("null", None),
                    ("number", 1),
                ]
            elif node is None:
                replacements = [("null", "mutated"), ("number", 1), ("boolean", True)]
            else:
                replacements = []
            for kind, new_value in replacements:
                work += 1
                if work > MAX_JSON_WORK:
                    if not limit_reported:
                        limit_reported = True
                        yield ("__work_limit__", (), None)
                    return
                yield (kind, tokens, _edit(value, tokens, "set", new_value))

    yield from walk(value, (), 0)


def _edit(
    root: Any, tokens: tuple[str | int, ...], operation: str, new_value: Any
) -> Any:
    cloned = copy.deepcopy(root)
    if not tokens:
        return new_value
    current = cloned
    for token in tokens[:-1]:
        current = current[token] if isinstance(current, (list, dict)) else None
    last = tokens[-1]
    if isinstance(current, list):
        if operation == "append":
            current.append(new_value)
        elif operation == "remove":
            current.pop(last)
        else:
            current[last] = new_value
    elif operation == "remove":
        del current[last]
    else:
        current[last] = new_value
    return cloned


def generate_candidates(
    exchanges: Sequence[ReplayExchange],
    max_candidates: int = MAX_CANDIDATES,
    should_stop: Callable[[], bool] | None = None,
) -> CandidateBatch:
    if type(max_candidates) is not int or not 0 <= max_candidates <= MAX_CANDIDATES:
        raise ValueError(
            f"max_candidates must be an integer from 0 to {MAX_CANDIDATES}"
        )
    if len(exchanges) > MAX_CAPTURE_COUNT:
        raise ValueError("Replay capture count exceeds campaign limit")
    candidates: list[MutationCandidate] = []
    seen: set[tuple[int, int, tuple[tuple[str, str], ...], str]] = set()
    omitted_seen: set[tuple[int, str]] = set()
    omitted = 0
    exclusions: dict[str, int] = {}
    truncated = False
    for target_index, exchange in enumerate(exchanges):
        if should_stop is not None and should_stop():
            raise JobCanceledError("Mutation generation canceled")
        response = exchange.response
        auth = exchange.request.auth
        custom_api_key_name = (
            auth.name
            if isinstance(auth, ApiKeyAuth) and auth.location.value == "header"
            else None
        )
        header_bytes = sum(
            len(str(key).encode("utf-8")) + len(str(value).encode("utf-8"))
            for key, value in response.headers.items()
        )
        if len(response.headers) > MAX_HEADER_COUNT or header_bytes > MAX_HEADER_BYTES:
            raise ValueError("Replay response headers exceed campaign limits")
        body_bytes = len(response.body.encode("utf-8"))
        # Do not retain or mutate an oversized body in any category.
        if body_bytes > MAX_RESPONSE_BYTES:
            exclusions["oversized_response"] = (
                exclusions.get("oversized_response", 0) + 1
            )
            continue

        def specs(
            response=response,
            target_index=target_index,
            custom_api_key_name=custom_api_key_name,
        ):
            nonlocal omitted
            for status in (400, 404, 500, 204):
                if status == response.status_code:
                    continue
                headers = dict(response.headers)
                body = response.body
                if status == 204:
                    body = ""
                    for key in list(headers):
                        if key.lower() in {
                            "content-length",
                            "transfer-encoding",
                            "content-encoding",
                            "connection",
                            "trailer",
                        }:
                            del headers[key]
                yield "status", f"status/{status}", status, headers, body

            content_type = next(
                (v for k, v in response.headers.items() if k.lower() == "content-type"),
                "",
            )
            if "json" in content_type.lower() and response.body:
                try:
                    data = json.loads(response.body)
                    if not _valid_json_numbers(data):
                        exclusions["invalid_json_capture"] = (
                            exclusions.get("invalid_json_capture", 0) + 1
                        )
                    elif _json_depth(data) > MAX_JSON_DEPTH:
                        exclusions["json_depth_exceeded"] = (
                            exclusions.get("json_depth_exceeded", 0) + 1
                        )
                    else:
                        for operator, tokens, mutated in _iter_json_mutations(data):
                            if should_stop is not None and should_stop():
                                raise JobCanceledError("Mutation generation canceled")
                            if operator == "__work_limit__":
                                exclusions["json_work_limit"] = (
                                    exclusions.get("json_work_limit", 0) + 1
                                )
                                break
                            if operator == "__depth_limit__":
                                exclusions["json_depth_exceeded"] = (
                                    exclusions.get("json_depth_exceeded", 0) + 1
                                )
                                continue
                            if _strict_json_equal(data, mutated):
                                continue
                            try:
                                encoded = json.dumps(
                                    mutated,
                                    sort_keys=True,
                                    separators=(",", ":"),
                                    ensure_ascii=False,
                                    allow_nan=False,
                                )
                            except (ValueError, TypeError, OverflowError):
                                omitted += 1
                                continue
                            if len(encoded.encode("utf-8")) > MAX_RESPONSE_BYTES:
                                headers = _coherent_mutated_headers(
                                    response.headers, encoded
                                )
                                signature = json.dumps(
                                    [
                                        response.status_code,
                                        sorted(headers.items()),
                                        encoded,
                                    ],
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                )
                                digest = hashlib.sha256(
                                    signature.encode("utf-8")
                                ).hexdigest()
                                if (target_index, digest) not in omitted_seen:
                                    omitted_seen.add((target_index, digest))
                                    omitted += 1
                                continue
                            headers = _coherent_mutated_headers(
                                response.headers, encoded
                            )
                            yield (
                                "json",
                                f"{operator}:{_path_text(tokens)}",
                                response.status_code,
                                headers,
                                encoded,
                            )
                except (ValueError, TypeError, RecursionError):
                    exclusions["invalid_json_capture"] = (
                        exclusions.get("invalid_json_capture", 0) + 1
                    )

            excluded_headers = {
                "authorization",
                "proxy-authorization",
                "cookie",
                "set-cookie",
                "www-authenticate",
                "x-api-key",
                "api-key",
                "apikey",
                "content-length",
                "transfer-encoding",
                "content-encoding",
                "connection",
                "host",
                "keep-alive",
                "proxy-connection",
                "te",
                "trailer",
                "upgrade",
            }
            for name, value in response.headers.items():
                if should_stop is not None and should_stop():
                    raise JobCanceledError("Mutation generation canceled")
                lower_name = name.lower()
                if lower_name in excluded_headers or is_sensitive_header_name(
                    name, custom_api_key_name
                ):
                    continue
                headers = dict(response.headers)
                headers[name] = "mutated" if value != "mutated" else ""
                yield (
                    "header",
                    f"header/{lower_name}",
                    response.status_code,
                    headers,
                    response.body,
                )

        stopped = False
        for category, location, status, headers, body in specs():
            signature = (target_index, status, tuple(sorted(headers.items())), body)
            if signature in seen:
                exclusions["equivalent_or_duplicate"] = (
                    exclusions.get("equivalent_or_duplicate", 0) + 1
                )
                continue
            seen.add(signature)
            if (
                status == response.status_code
                and headers == response.headers
                and body == response.body
            ):
                continue
            if len(candidates) >= max_candidates:
                truncated = True
                stopped = True
                break
            raw_id = f"{CATALOGUE_VERSION}:{target_index}:{category}:{location}:{len(candidates)}"
            mutation_id = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:20]
            candidates.append(
                MutationCandidate(
                    mutation_id,
                    target_index,
                    category,
                    location,
                    status,
                    tuple(sorted(headers.items())),
                    body,
                )
            )
        if stopped:
            break
    return CandidateBatch(tuple(candidates), truncated, omitted, exclusions)


def _coherent_mutated_headers(headers: dict[str, str], body: str) -> dict[str, str]:
    result = dict(headers)
    for key in list(result):
        if key.lower() in {"transfer-encoding", "content-encoding"}:
            del result[key]
        elif key.lower() == "content-length":
            result[key] = str(len(body.encode("utf-8")))
    return result


def _assertion_errors(case: Any) -> bool:
    return any(
        bool(result.get("evaluation_error")) for result in case.assertion_results
    )


def qualify_baseline(
    collection: TestCollection,
    baseline: RunResult,
    exchanges: Sequence[ReplayExchange],
    should_stop: Callable[[], bool] | None = None,
) -> tuple[str, str]:
    if should_stop is not None and should_stop():
        raise JobCanceledError("Baseline qualification canceled")
    if baseline.timed_out:
        return "invalid", "baseline_timed_out"
    if not isinstance(baseline.run_id, str) or not baseline.run_id.strip():
        return "invalid", "baseline_provenance_missing"
    if baseline.has_warnings:
        return "invalid", "baseline_has_warnings"
    if not baseline.results or baseline.total_tests != len(baseline.results):
        return "invalid", "baseline_incomplete"
    if baseline.total_tests > MAX_CAPTURE_COUNT:
        return "invalid", "baseline_capture_limit"
    if baseline.total_tests != (
        baseline.passed_tests
        + baseline.failed_tests
        + baseline.error_tests
        + baseline.skipped_tests
        + baseline.blocked_tests
    ):
        return "invalid", "baseline_counts_inconsistent"
    status_counts = {
        CaseStatus.PASSED: sum(
            case.status == CaseStatus.PASSED for case in baseline.results
        ),
        CaseStatus.FAILED: sum(
            case.status == CaseStatus.FAILED for case in baseline.results
        ),
        CaseStatus.ERROR: sum(
            case.status == CaseStatus.ERROR for case in baseline.results
        ),
        CaseStatus.SKIPPED: sum(
            case.status == CaseStatus.SKIPPED for case in baseline.results
        ),
        CaseStatus.BLOCKED: sum(
            case.status in {CaseStatus.BLOCKED, CaseStatus.CLEANUP_FAILED}
            for case in baseline.results
        ),
    }
    if (
        baseline.passed_tests,
        baseline.failed_tests,
        baseline.error_tests,
        baseline.skipped_tests,
        baseline.blocked_tests,
    ) != (
        status_counts[CaseStatus.PASSED],
        status_counts[CaseStatus.FAILED],
        status_counts[CaseStatus.ERROR],
        status_counts[CaseStatus.SKIPPED],
        status_counts[CaseStatus.BLOCKED],
    ):
        return "invalid", "baseline_counts_inconsistent"
    if not 0 <= len(exchanges) <= MAX_CAPTURE_COUNT:
        return "invalid", "replay_capture_limit"
    if len(exchanges) != len(baseline.results):
        return "invalid", "replay_evidence_incomplete"
    if any(
        case.extraction_errors or _assertion_errors(case) for case in baseline.results
    ):
        return "invalid", "baseline_diagnostic_failure"
    ordinals = [exchange.ordinal for exchange in exchanges]
    if ordinals != list(range(len(exchanges))):
        return "invalid", "capture_ordinals_invalid"
    identities = [
        (case.test_name, case.module, case.row_index) for case in baseline.results
    ]
    captured = [(item.test_name, item.module, item.row_index) for item in exchanges]
    if identities != captured:
        return "invalid", "replay_identity_mismatch"
    definition_keys = [(test.name, test.module) for test in collection.tests]
    if len(set(definition_keys)) != len(definition_keys):
        return "invalid", "duplicate_definition_identity"
    definitions = {(test.name, test.module): test for test in collection.tests}
    expected = set(definitions)
    observed = {(case.test_name, case.module) for case in baseline.results}
    if observed != expected:
        return "invalid", "baseline_prerequisite_missing"
    rows = {case.row_index for case in baseline.results}
    expected_order = [
        (definition.name, definition.module, row)
        for row in sorted(rows, key=lambda value: -1 if value is None else value)
        for definition in collection.tests
    ]
    if identities != expected_order:
        return "invalid", "baseline_execution_order_mismatch"
    for row in rows:
        row_cases = {
            (case.test_name, case.module)
            for case in baseline.results
            if case.row_index == row
        }
        if row_cases != expected:
            return "invalid", "baseline_prerequisite_missing"
    for case in baseline.results:
        if should_stop is not None and should_stop():
            raise JobCanceledError("Baseline qualification canceled")
        definition = definitions.get((case.test_name, case.module))
        if definition is None or not definition.assertions:
            return "invalid", "baseline_assertions_missing"
        if definition.status != DefinitionStatus.APPROVED:
            return "invalid", "proposed_definition_unauthorized"
        if AssertionEngine().validate_rules(definition.assertions):
            return "invalid", "baseline_assertions_invalid"
        if (
            case.status != CaseStatus.PASSED
            or case.verified is not True
            or case.dispatch_attempted is not True
            or case.assertion_passed is not True
            or not case.assertion_results
            or len(case.assertion_results) != len(definition.assertions)
            or any(not result.get("passed") for result in case.assertion_results)
        ):
            return "invalid", "baseline_case_not_verified_pass"
    for case, exchange in zip(baseline.results, exchanges, strict=True):
        if should_stop is not None and should_stop():
            raise JobCanceledError("Baseline qualification canceled")
        if len(exchange.response.body.encode("utf-8")) > MAX_RESPONSE_BYTES:
            return "invalid", "baseline_response_oversized"
        if (
            len(exchange.response.headers) > MAX_HEADER_COUNT
            or sum(
                len(str(key).encode("utf-8")) + len(str(value).encode("utf-8"))
                for key, value in exchange.response.headers.items()
            )
            > MAX_HEADER_BYTES
        ):
            return "invalid", "baseline_headers_oversized"
        if case.status_code != exchange.response.status_code:
            return "invalid", "capture_response_mismatch"
        method = getattr(exchange.request.method, "value", exchange.request.method)
        if case.method.upper() != str(method).upper():
            return "invalid", "capture_request_mismatch"
    if not any(
        (definition := definitions.get((case.test_name, case.module)))
        and definition.assertions
        and any(
            str(rule.get("type", "")).strip().lower()
            not in {"max_time_ms", "response_time"}
            for rule in definition.assertions
            if isinstance(rule, dict)
        )
        for case in baseline.results
    ):
        return "invalid", "timing_only_baseline"
    return "valid", "qualified"


def _target_label(exchange: ReplayExchange) -> str:
    identity = json.dumps(
        [exchange.test_name, exchange.module, exchange.row_index, exchange.ordinal],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]


def classify_mutant_outcome(
    run: RunResult,
    target: ReplayExchange,
    *,
    mutation_applied: bool,
    replay_consumed: bool,
    local_row_index: int | None = None,
    expected_assertion_count: int | None = None,
) -> tuple[MutantOutcome, str]:
    if not mutation_applied:
        return MutantOutcome.INCONCLUSIVE, "mutation_not_applied"
    if not replay_consumed:
        return MutantOutcome.INCONCLUSIVE, "replay_incomplete"
    if run.timed_out:
        return MutantOutcome.INCONCLUSIVE, "campaign_timed_out"
    target_cases = [
        case
        for case in run.results
        if (case.test_name, case.module, case.row_index)
        == (target.test_name, target.module, local_row_index)
    ]
    if len(target_cases) != 1:
        return MutantOutcome.INCONCLUSIVE, "target_identity_missing_or_ambiguous"
    target_case = target_cases[0]
    target_position = run.results.index(target_case)
    if any(
        case.status != CaseStatus.PASSED
        or case.assertion_passed is not True
        or case.extraction_errors
        or _assertion_errors(case)
        for case in run.results[:target_position]
    ):
        return MutantOutcome.INCONCLUSIVE, "prerequisite_failed"
    if target_case.status in {CaseStatus.ERROR, CaseStatus.SKIPPED, CaseStatus.BLOCKED}:
        return MutantOutcome.INCONCLUSIVE, "target_execution_not_completed"
    if not target_case.verified or target_case.dispatch_attempted is not True:
        return MutantOutcome.INCONCLUSIVE, "target_evidence_incomplete"
    if target_case.extraction_errors or _assertion_errors(target_case):
        return MutantOutcome.INCONCLUSIVE, "target_diagnostic_failure"
    if not target_case.assertion_results:
        return MutantOutcome.INCONCLUSIVE, "target_assertions_missing"
    if (
        expected_assertion_count is not None
        and len(target_case.assertion_results) != expected_assertion_count
    ):
        return MutantOutcome.INCONCLUSIVE, "target_assertion_count_mismatch"
    failed = [
        result for result in target_case.assertion_results if not result.get("passed")
    ]
    passed = [
        result for result in target_case.assertion_results if result.get("passed")
    ]
    if target_case.assertion_passed is False:
        if not failed:
            return MutantOutcome.INCONCLUSIVE, "target_assertion_evidence_conflict"
        if target_case.status != CaseStatus.FAILED:
            return MutantOutcome.INCONCLUSIVE, "target_status_evidence_conflict"
        return MutantOutcome.KILLED, "target_assertion_failed"
    if target_case.assertion_passed is True:
        if failed or target_case.status != CaseStatus.PASSED or not passed:
            return MutantOutcome.INCONCLUSIVE, "target_assertion_evidence_conflict"
        return MutantOutcome.SURVIVED, "target_assertions_passed"
    return MutantOutcome.INCONCLUSIVE, "target_assertion_outcome_missing"


def run_mutation_campaign(
    collection: TestCollection,
    baseline: RunResult,
    exchanges: Sequence[ReplayExchange],
    *,
    max_candidates: int = MAX_CANDIDATES,
    safety_policy: ExecutionSafetyPolicy | None = None,
    should_abort: Callable[[], bool] | None = None,
    environment: Environment | None = None,
    data_rows: list[dict[str, Any]] | None = None,
    timeout_seconds: float = MAX_CAMPAIGN_SECONDS,
    deadline_at: float | None = None,
    on_qualified: Callable[[], None] | None = None,
    on_candidates_discovered: Callable[[int], None] | None = None,
    on_candidate_processed: Callable[[], None] | None = None,
) -> MutationReport:
    started = _monotonic()
    if (
        type(timeout_seconds) not in (int, float)
        or (isinstance(timeout_seconds, float) and not math.isfinite(timeout_seconds))
        or timeout_seconds <= 0
        or timeout_seconds > MAX_CAMPAIGN_SECONDS
    ):
        raise ValueError("timeout_seconds must be a positive finite number")
    if type(max_candidates) is not int or not 0 <= max_candidates <= MAX_CANDIDATES:
        raise ValueError(
            f"max_candidates must be an integer from 0 to {MAX_CANDIDATES}"
        )
    if data_rows is not None and (not data_rows or len(data_rows) > MAX_CAPTURE_COUNT):
        raise ValueError("data_rows must be nonempty and within the campaign limit")
    policy = safety_policy or ExecutionSafetyPolicy.read_only()
    environment_fingerprint = (
        hashlib.sha256(environment.name.encode("utf-8")).hexdigest()[:16]
        if environment is not None
        else None
    )
    base_identity = {
        "run_id": baseline.run_id,
        "schema_version": REPORT_VERSION,
        "catalogue_version": CATALOGUE_VERSION,
        "max_candidates": max_candidates,
        "timeout_seconds": timeout_seconds,
        "safety_mode": policy.mode.value,
        "allow_mutations": policy.allow_mutations,
        "allow_destructive": policy.allow_destructive,
        "environment_fingerprint": environment_fingerprint,
        "rows": len(data_rows) if data_rows is not None else 1,
        "cases": [
            (item.ordinal, item.test_name, item.module, item.row_index)
            for item in exchanges
        ],
    }
    provenance = hashlib.sha256(
        json.dumps(
            base_identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    target_id = hashlib.sha256(collection.name.encode("utf-8")).hexdigest()[:16]
    sticky_cancel = False
    timed_out = False

    def stop_reason() -> str | None:
        nonlocal sticky_cancel, timed_out
        if sticky_cancel:
            return "canceled"
        if timed_out:
            return "timed_out"
        if should_abort is not None and should_abort():
            sticky_cancel = True
            return "canceled"
        if _monotonic() - started >= timeout_seconds or (
            deadline_at is not None and _monotonic() >= deadline_at
        ):
            timed_out = True
            return "timed_out"
        return None

    def report_empty(reason: str) -> MutationReport:
        return MutationReport(
            REPORT_VERSION,
            CATALOGUE_VERSION,
            provenance,
            target_id,
            False,
            0,
            0,
            False,
            0,
            0,
            {},
            None,
            (),
            {"max_candidates": max_candidates, "timeout_seconds": timeout_seconds},
            reason,
        )

    reason = stop_reason()
    if reason:
        return report_empty(f"campaign_{reason}")
    try:
        state, baseline_reason = qualify_baseline(
            collection,
            baseline,
            exchanges,
            should_stop=lambda: stop_reason() is not None,
        )
    except JobCanceledError:
        return report_empty("campaign_timed_out" if timed_out else "campaign_canceled")
    if state != "valid":
        return report_empty(baseline_reason)
    expected_rows = set(range(len(data_rows))) if data_rows is not None else {None}
    actual_rows = {exchange.row_index for exchange in exchanges}
    if actual_rows != expected_rows:
        return report_empty("baseline_rows_mismatch")
    expected_environment = environment.name if environment is not None else None
    if baseline.environment_name != expected_environment:
        return report_empty("baseline_environment_mismatch")
    try:
        qualification_executor = OfflineReplayExecutor(
            exchanges, cancel=lambda: stop_reason() is not None
        )
        qualification_run = RunService(executor=qualification_executor).run_collection(
            copy.deepcopy(collection),
            environment=copy.deepcopy(environment),
            data_rows=copy.deepcopy(data_rows),
            safety_policy=policy,
        )
        qualification_executor.assert_consumed()
        if stop_reason() is not None:
            return report_empty(
                "campaign_timed_out" if timed_out else "campaign_canceled"
            )
        if not _run_is_clean_requalification(baseline, qualification_run):
            return report_empty("baseline_requalification_failed")
    except JobCanceledError:
        return report_empty("campaign_timed_out" if timed_out else "campaign_canceled")
    except Exception as exc:
        return report_empty(f"baseline_replay_{type(exc).__name__}")

    if on_qualified is not None:
        on_qualified()

    try:
        candidate_batch = generate_candidates(
            exchanges, max_candidates, should_stop=lambda: stop_reason() is not None
        )
    except JobCanceledError:
        return report_empty("campaign_timed_out" if timed_out else "campaign_canceled")
    except (ValueError, TypeError, RecursionError) as exc:
        return report_empty(f"candidate_generation_{type(exc).__name__}")
    candidates = list(candidate_batch.candidates)
    if on_candidates_discovered is not None:
        on_candidates_discovered(len(candidates))
    omitted = candidate_batch.omitted_lower_bound
    results: list[MutantResult] = []
    row_contexts = data_rows if data_rows is not None else [None]
    generation_stop = stop_reason()
    if generation_stop:
        results.extend(
            MutantResult(
                candidate.mutation_id,
                _target_label(exchanges[candidate.target_index]),
                candidate.category,
                MutantOutcome.CANCELED
                if generation_stop == "canceled"
                else MutantOutcome.TIMED_OUT,
                f"campaign_{generation_stop}",
            )
            for candidate in candidates
        )
    for candidate in () if generation_stop else candidates:
        stop = stop_reason()
        exchange = exchanges[candidate.target_index]
        target_label = _target_label(exchange)
        if stop:
            results.extend(
                MutantResult(
                    remaining.mutation_id,
                    _target_label(exchanges[remaining.target_index]),
                    remaining.category,
                    MutantOutcome.CANCELED
                    if stop == "canceled"
                    else MutantOutcome.TIMED_OUT,
                    f"campaign_{stop}",
                )
                for remaining in candidates[len(results) :]
            )
            break
        definition_index = next(
            index
            for index, item in enumerate(collection.tests)
            if (item.name, item.module) == (exchange.test_name, exchange.module)
        )
        eligible_rules = [
            rule
            for rule in collection.tests[definition_index].assertions
            if str(rule.get("type", "")).strip().lower()
            not in {"max_time_ms", "response_time"}
        ]
        if not eligible_rules:
            results.append(
                MutantResult(
                    candidate.mutation_id,
                    target_label,
                    candidate.category,
                    MutantOutcome.UNSUPPORTED,
                    "timing_only_target",
                )
            )
            if on_candidate_processed is not None:
                on_candidate_processed()
            continue
        row_exchanges = [
            item for item in exchanges if item.row_index == exchange.row_index
        ]
        row_target_pos = next(
            index for index, item in enumerate(row_exchanges) if item is exchange
        )
        prefix_exchanges = row_exchanges[: row_target_pos + 1]
        local_mutation = replace(candidate, target_index=row_target_pos)
        prefix_definitions = copy.deepcopy(collection.tests[: definition_index + 1])
        prefix_definitions[-1].assertions = copy.deepcopy(eligible_rules)
        prefix_collection = TestCollection(
            name=collection.name,
            module=collection.module,
            tags=list(collection.tags),
            tests=prefix_definitions,
            base_dir=collection.base_dir,
            file_path=collection.file_path,
        )
        row_index = exchange.row_index
        if data_rows is None:
            replay_rows = None
            local_row = None
        else:
            if row_index is None or not 0 <= row_index < len(row_contexts):
                results.append(
                    MutantResult(
                        candidate.mutation_id,
                        target_label,
                        candidate.category,
                        MutantOutcome.INCONCLUSIVE,
                        "row_identity_invalid",
                    )
                )
                if on_candidate_processed is not None:
                    on_candidate_processed()
                continue
            replay_rows = [copy.deepcopy(row_contexts[row_index])]
            local_row = 0
        executor = OfflineReplayExecutor(
            prefix_exchanges,
            local_mutation,
            cancel=lambda: stop_reason() is not None,
        )
        processed_candidate = False
        try:
            run = RunService(executor=executor).run_collection(
                prefix_collection,
                environment=copy.deepcopy(environment),
                data_rows=replay_rows,
                safety_policy=policy,
                should_abort=lambda: stop_reason() is not None,
            )
            executor.assert_consumed()
            after_run = stop_reason()
            if after_run == "canceled":
                outcome, outcome_reason = MutantOutcome.CANCELED, "campaign_canceled"
            elif after_run == "timed_out":
                outcome, outcome_reason = MutantOutcome.TIMED_OUT, "campaign_timed_out"
            else:
                outcome, outcome_reason = classify_mutant_outcome(
                    run,
                    exchange,
                    mutation_applied=executor.mutation_applied,
                    replay_consumed=True,
                    local_row_index=local_row,
                    expected_assertion_count=len(eligible_rules),
                )
            results.append(
                MutantResult(
                    candidate.mutation_id,
                    target_label,
                    candidate.category,
                    outcome,
                    outcome_reason,
                )
            )
            processed_candidate = True
        except JobCanceledError:
            after_error = stop_reason()
            outcome = (
                MutantOutcome.TIMED_OUT
                if after_error == "timed_out"
                else MutantOutcome.CANCELED
            )
            results.append(
                MutantResult(
                    candidate.mutation_id,
                    target_label,
                    candidate.category,
                    outcome,
                    f"campaign_{after_error or 'canceled'}",
                )
            )
        except Exception as exc:
            results.append(
                MutantResult(
                    candidate.mutation_id,
                    target_label,
                    candidate.category,
                    MutantOutcome.INCONCLUSIVE,
                    "replay_invalid",
                    type(exc).__name__,
                )
            )
            processed_candidate = True
        if processed_candidate and on_candidate_processed is not None:
            on_candidate_processed()

    killed_count = sum(item.outcome == MutantOutcome.KILLED for item in results)
    survived_count = sum(item.outcome == MutantOutcome.SURVIVED for item in results)
    denominator = killed_count + survived_count
    excluded: dict[str, int] = {}
    for item in results:
        if item.outcome not in {MutantOutcome.KILLED, MutantOutcome.SURVIVED}:
            excluded[item.reason_code] = excluded.get(item.reason_code, 0) + 1
    return MutationReport(
        REPORT_VERSION,
        CATALOGUE_VERSION,
        provenance,
        target_id,
        not sticky_cancel
        and not timed_out
        and omitted == 0
        and not candidate_batch.truncated
        and not any(
            name != "equivalent_or_duplicate" for name in candidate_batch.exclusions
        )
        and not any(
            item.outcome
            in {
                MutantOutcome.INCONCLUSIVE,
                MutantOutcome.TIMED_OUT,
                MutantOutcome.CANCELED,
            }
            for item in results
        ),
        len(candidates),
        omitted,
        candidate_batch.truncated,
        killed_count,
        survived_count,
        excluded,
        round(100 * killed_count / denominator, 2) if denominator else None,
        tuple(results),
        {
            "max_candidates": max_candidates,
            "timeout_seconds": timeout_seconds,
            "safety_mode": policy.mode.value,
            "allow_mutations": policy.allow_mutations,
            "allow_destructive": policy.allow_destructive,
            "environment_fingerprint": environment_fingerprint,
        },
        "campaign_canceled"
        if sticky_cancel
        else "campaign_timed_out"
        if timed_out
        else "candidate_limit_reached"
        if candidate_batch.truncated
        else "candidate_omissions"
        if omitted
        else "generation_exclusions"
        if any(name != "equivalent_or_duplicate" for name in candidate_batch.exclusions)
        else None,
        candidate_batch.exclusions,
    )


def _run_is_clean_requalification(baseline: RunResult, replay: RunResult) -> bool:
    if (
        replay.timed_out
        or replay.has_warnings
        or replay.total_tests != baseline.total_tests
    ):
        return False
    if (
        replay.total_tests != replay.passed_tests
        or replay.failed_tests
        or replay.error_tests
        or replay.skipped_tests
        or replay.blocked_tests
    ):
        return False
    expected = [
        (case.test_name, case.module, case.row_index) for case in baseline.results
    ]
    actual = [(case.test_name, case.module, case.row_index) for case in replay.results]
    return (
        expected == actual
        and all(
            case.status == CaseStatus.PASSED
            and case.verified
            and case.assertion_passed is True
            and case.dispatch_attempted is True
            and case.assertion_results
            and not case.extraction_errors
            and not _assertion_errors(case)
            for case in replay.results
        )
        and all(
            (
                original.test_name,
                original.module,
                original.row_index,
                original.method,
                original.status_code,
                original.url,
                original.response_body,
                original.response_headers,
            )
            == (
                current.test_name,
                current.module,
                current.row_index,
                current.method,
                current.status_code,
                current.url,
                current.response_body,
                current.response_headers,
            )
            for original, current in zip(baseline.results, replay.results, strict=True)
        )
    )

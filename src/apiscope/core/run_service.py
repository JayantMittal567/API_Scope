"""Run service orchestrating multi-step test suites and request chaining.

Coordinates VariableResolver, RequestExecutor, Extractor, and AssertionEngine
to execute test collections with fault tolerance, runtime secret protection,
deterministic dependency skip logic, and per-row dataset parameterization.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from apiscope.definitions.collection import TestCollection
    from apiscope.definitions.environment import Environment

from apiscope.core.assertions.engine import AssertionEngine
from apiscope.core.cancellation import JobCanceledError
from apiscope.core.config import AppConfig
from apiscope.core.contracts import (
    AssertionEngineProtocol,
    ExtractorProtocol,
    RequestExecutorProtocol,
    VariableResolverProtocol,
)
from apiscope.core.exceptions import (
    DefinitionError,
    ExecutionSafetyError,
    InvalidRequestError,
    VariableResolutionError,
)
from apiscope.core.executor import (
    DISPATCH_ATTEMPTED_ATTRIBUTE,
    POLICY_BLOCKED_ATTRIBUTE,
    RequestExecutor,
    _sanitize_url,
)
from apiscope.core.extractor import Extractor
from apiscope.core.logging_config import (
    get_logger,
    is_sensitive_header_name,
    mask_public_headers,
    redact_sensitive_text,
)
from apiscope.core.models import ApiKeyAuth, ApiKeyLocation, BasicAuth, BearerAuth
from apiscope.core.provenance import canonical_fingerprint, workspace_reference
from apiscope.core.results import CaseResult, CaseStatus, RunResult
from apiscope.core.safety import (
    DryRunReport,
    ExecutionSafetyPolicy,
    OperationRisk,
    PlannedOperation,
)
from apiscope.core.variables import VariableResolver
from apiscope.definitions.environment import Environment
from apiscope.definitions.models import (
    DefinitionStatus,
    TestDefinition,
    TestRequestDefinition,
)

_VARIABLE_PATTERN = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")

_SECRET_KEYWORDS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "passwd",
    "credential",
)


def _is_secret_key(key: str) -> bool:
    """Check if a variable or header key name implies sensitive credential data."""
    k_lower = key.lower()
    return any(secret_term in k_lower for secret_term in _SECRET_KEYWORDS)


def _header_api_key_name(auth: Any) -> str | None:
    if isinstance(auth, ApiKeyAuth) and auth.location == ApiKeyLocation.HEADER:
        return auth.name
    return None


def _find_referenced_variables(data: Any) -> set[str]:
    """Recursively discover all {{var_name}} references in strings, dicts, and lists."""
    found: set[str] = set()
    if isinstance(data, str):
        for match in _VARIABLE_PATTERN.finditer(data):
            found.add(match.group(1))
    elif isinstance(data, dict):
        for k, v in data.items():
            if isinstance(k, str):
                found |= _find_referenced_variables(k)
            found |= _find_referenced_variables(v)
    elif isinstance(data, (list, tuple)):
        for item in data:
            found |= _find_referenced_variables(item)
    return found


def _auth_variables(request: TestRequestDefinition) -> set[str]:
    auth = request.auth
    if isinstance(auth, BearerAuth):
        return _find_referenced_variables(auth.token)
    if isinstance(auth, ApiKeyAuth):
        return _find_referenced_variables(auth.value)
    if isinstance(auth, BasicAuth):
        return _find_referenced_variables((auth.username, auth.password))
    return set()


def _non_secret_identity(value: Any) -> Any:
    """Keep only reliably non-secret fields in parameter identity material."""
    if isinstance(value, dict):
        return {
            key: _non_secret_identity(item)
            for key, item in value.items()
            if isinstance(key, str) and not _is_secret_key(key)
        }
    if isinstance(value, (list, tuple)):
        return [_non_secret_identity(item) for item in value]
    return value


def _request_variables(request: TestRequestDefinition) -> set[str]:
    fields = (request.url, request.headers, request.params, request.body)
    return _find_referenced_variables(fields) | _auth_variables(request)


class RunService:
    """Application service for orchestrating automated API test runs."""

    def __init__(
        self,
        executor: RequestExecutorProtocol | None = None,
        resolver: VariableResolverProtocol | None = None,
        assertion_engine: AssertionEngineProtocol | None = None,
        extractor: ExtractorProtocol | None = None,
        clock: Callable[[], datetime] | None = None,
        id_generator: Callable[[], str] | None = None,
        correlation_id_generator: Callable[[], str] | None = None,
        max_run_duration_seconds: float = 300.0,
        safety_policy: ExecutionSafetyPolicy | None = None,
        config: AppConfig | None = None,
        sleep_func: Callable[[float], None] = time.sleep,
    ) -> None:
        """Initialize RunService with pluggable execution dependencies.

        Args:
            executor: Request executor conforming to RequestExecutorProtocol.
            resolver: Variable resolver conforming to VariableResolverProtocol.
            assertion_engine: Assertion engine conforming to AssertionEngineProtocol.
            extractor: Response extractor conforming to ExtractorProtocol.
            clock: Time provider returning timezone-aware UTC datetime.
            id_generator: Generator returning unique run ID string.
            correlation_id_generator: Generator returning unique correlation ID string.
            max_run_duration_seconds: Hard ceiling on suite run duration in seconds.
            safety_policy: Optional execution safety policy (defaults to read-only).
            config: Optional already-resolved application configuration injected into
                the default RequestExecutor so it is not re-loaded from the
                environment.
        """
        self._configured_policy = safety_policy or (
            executor.safety_policy if isinstance(executor, RequestExecutor) else None
        )
        self.safety_policy = (
            self._configured_policy or ExecutionSafetyPolicy.read_only()
        )
        self._owns_executor = executor is None
        self._executor = (
            RequestExecutor(
                config=config, sleep_func=sleep_func, safety_policy=self.safety_policy
            )
            if executor is None
            else executor
        )
        try:
            self._resolver = resolver or VariableResolver()
            self._assertion_engine = assertion_engine or AssertionEngine()
            self._extractor = extractor or Extractor()
        except Exception:
            if self._owns_executor:
                self._executor.close()
            raise
        self._clock = clock or (lambda: datetime.now(UTC))
        self._id_generator = id_generator or (lambda: str(uuid.uuid4()))
        self._correlation_id_generator = correlation_id_generator or (
            lambda: f"corr-{uuid.uuid4().hex[:12]}"
        )
        self._max_run_duration_seconds = max_run_duration_seconds
        self.logger = get_logger("apiscope.services.run_service")

    def _get_secret_values(
        self,
        known_secrets: set[str],
        runtime_vars: dict[str, Any],
        contextual_credentials: list[str] | None = None,
    ) -> list[str]:
        """Collect all active raw secret string values for output masking."""
        values: list[str] = []
        for k, v in runtime_vars.items():
            if (k in known_secrets or _is_secret_key(k)) and v is not None:
                str_v = str(v).strip()
                if str_v:
                    values.append(str_v)
        values.extend(
            value.strip()
            for value in contextual_credentials or []
            if isinstance(value, str) and value.strip()
        )
        values = list(dict.fromkeys(values))
        # Sort longest first to avoid partial string replacements
        values.sort(key=len, reverse=True)
        return values

    def _mask_text(self, text: str, secret_values: list[str]) -> str:
        """Mask explicit secret strings and regex credential patterns in text."""
        if not text:
            return text
        sanitized = text
        for s in secret_values:
            if len(s) >= 4 and s in sanitized:
                sanitized = sanitized.replace(s, "***")
            elif len(s) < 4 and sanitized == s:
                sanitized = "***"
        if any(len(secret) < 4 and secret in sanitized for secret in secret_values):
            return "***"
        return redact_sensitive_text(sanitized)

    def _mask_url(
        self,
        url: str,
        known_secrets: set[str],
        runtime_vars: dict[str, Any],
        contextual_credentials: list[str] | None = None,
    ) -> str:
        """Sanitize URL userinfo and mask query params containing secret values."""
        clean_url = _sanitize_url(url)
        secret_values = self._get_secret_values(
            known_secrets, runtime_vars, contextual_credentials
        )
        return self._mask_text(clean_url, secret_values)

    def _mask_headers(
        self,
        headers: dict[str, str],
        known_secrets: set[str],
        runtime_vars: dict[str, Any],
        auth: Any = None,
        contextual_credentials: list[str] | None = None,
    ) -> dict[str, str]:
        """Return a copy of headers with sensitive keys and secret values masked."""
        secret_values = self._get_secret_values(
            known_secrets, runtime_vars, contextual_credentials
        )
        api_key_name = _header_api_key_name(auth)
        public_headers = mask_public_headers(headers, api_key_name)
        masked: dict[str, str] = {}
        for k, v in public_headers.items():
            if is_sensitive_header_name(k, api_key_name):
                masked[k] = v
            else:
                masked[k] = self._mask_text(v, secret_values)
        return masked

    def _mask_extracted(
        self,
        extracted: dict[str, Any],
        known_secrets: set[str],
        runtime_vars: dict[str, Any],
        contextual_credentials: list[str] | None = None,
    ) -> dict[str, Any]:
        """Return a copy of extracted variables with sensitive values masked."""
        secret_values = self._get_secret_values(
            known_secrets, runtime_vars, contextual_credentials
        )
        masked: dict[str, Any] = {}

        def mask_value(value: Any) -> Any:
            if isinstance(value, str):
                if any(value == secret for secret in secret_values):
                    return "***"
                masked = value
                for secret in secret_values:
                    if len(secret) >= 4:
                        masked = masked.replace(secret, "***")
                return masked
            if isinstance(value, list):
                return [mask_value(item) for item in value]
            if isinstance(value, dict):
                return {key: mask_value(item) for key, item in value.items()}
            return value

        for k, v in extracted.items():
            if (
                k in known_secrets
                or _is_secret_key(k)
                or isinstance(v, str)
                and any(s == v for s in secret_values)
            ):
                masked[k] = "***"
            else:
                masked[k] = mask_value(v)
        return masked

    def _mask_assertion_dict(
        self,
        res_dict: dict[str, Any],
        known_secrets: set[str],
        runtime_vars: dict[str, Any],
        *,
        sensitive_header: bool = False,
        contextual_credentials: list[str] | None = None,
    ) -> dict[str, Any]:
        """Mask sensitive strings in assertion result dictionaries."""
        secret_values = self._get_secret_values(
            known_secrets, runtime_vars, contextual_credentials
        )
        cleaned = dict(res_dict)

        if sensitive_header:
            if cleaned.get("actual") is not None:
                cleaned["actual"] = "***"
            if cleaned.get("expected") is not None:
                cleaned["expected"] = "***"
            cleaned["message"] = "Sensitive header assertion evaluated."
            return cleaned

        def mask_nested(value: Any) -> Any:
            if isinstance(value, str):
                return self._mask_text(value, secret_values)
            if isinstance(value, list):
                return [mask_nested(item) for item in value]
            if isinstance(value, dict):
                return {key: mask_nested(item) for key, item in value.items()}
            return value

        for key, value in cleaned.items():
            cleaned[key] = mask_nested(value)

        return cleaned

    def _mask_response_preview(self, body: str, secret_values: list[str]) -> str:
        """Build a separate public preview while retaining the raw response."""
        if not body:
            return ""
        try:
            value = json.loads(body)
        except (TypeError, ValueError):
            return self._mask_text(body, secret_values)[:4096]

        def mask_value(item: Any) -> Any:
            if isinstance(item, dict):
                return {
                    key: "***" if is_sensitive_header_name(key) else mask_value(child)
                    for key, child in item.items()
                }
            if isinstance(item, list):
                return [mask_value(child) for child in item]
            if isinstance(item, str):
                if any(item == secret for secret in secret_values):
                    return "***"
                masked = item
                for secret in secret_values:
                    if len(secret) >= 4:
                        masked = masked.replace(secret, "***")
                return masked
            return item

        try:
            preview = json.dumps(
                mask_value(value), ensure_ascii=False, separators=(",", ":")
            )
        except (TypeError, ValueError, RecursionError):
            return "[response preview suppressed]"
        return preview[:4096]

    def _resolve_policy(
        self, safety_policy: ExecutionSafetyPolicy | None, allow_mutation: bool | None
    ) -> ExecutionSafetyPolicy:
        explicit = safety_policy or self._configured_policy
        policy = explicit or self.safety_policy
        if allow_mutation is None:
            return policy
        if explicit is not None:
            if (policy.allow_mutations, policy.allow_destructive) != (
                allow_mutation,
                allow_mutation,
            ):
                raise ValueError("allow_mutation conflicts with explicit safety_policy")
            return policy
        return policy.clone(
            allow_mutations=allow_mutation, allow_destructive=allow_mutation
        )

    def run_collection(
        self,
        collection: TestCollection,
        environment: Environment | None = None,
        module: str | None = None,
        tags: list[str] | None = None,
        data_rows: list[dict[str, Any]] | None = None,
        data_file: str | Path | None = None,
        environment_file: str | Path | None = None,
        base_dir: Path | None = None,
        include_proposed: bool = False,
        allow_mutation: bool | None = None,
        safety_policy: ExecutionSafetyPolicy | None = None,
        *,
        on_progress: Callable[[int, int, str], None] | None = None,
        should_abort: Callable[[], bool] | None = None,
        capture_observer: Any | None = None,
    ) -> RunResult:
        """Execute a test collection across environments and parameter datasets.

        Args:
            collection: The TestCollection containing tests to execute.
            environment: Optional Environment providing base variable bindings.
            module: Optional module filter to run only matching tests.
            tags: Optional tags filter to run tests matching at least one tag.
            data_rows: Optional explicit list of parameter dictionaries.
            data_file: Optional path to .csv or .json data file for parameterization.
            base_dir: Optional base directory for data_file traversal validation.
            include_proposed: Whether to execute tests with status 'proposed'
                (default False).
            allow_mutation: Whether mutating operations are explicitly authorized.
            safety_policy: Optional override safety policy.

        Returns:
            Aggregated RunResult containing structured CaseResult objects.

        Raises:
            DefinitionError: If arguments conflict, datasets exceed limits, or
                data files are malformed.
        """
        from apiscope.definitions.data_loader import MAX_DATA_ROWS, load_data_rows

        # 1. Validate data source arguments
        if data_rows is not None and data_file is not None:
            raise DefinitionError("Specify either data_rows or data_file, not both")

        if data_file is not None:
            effective_base = base_dir if base_dir is not None else collection.base_dir
            data_rows = load_data_rows(data_file, base_dir=effective_base)

        if data_rows is not None:
            if len(data_rows) == 0:
                raise DefinitionError("data_rows must not be empty when provided")
            if len(data_rows) > MAX_DATA_ROWS:
                raise DefinitionError(
                    f"data_rows contains {len(data_rows)} rows, "
                    f"exceeding maximum limit of {MAX_DATA_ROWS}"
                )

        # 2. Filter tests
        if len(collection.tests) == 0 and len(collection.test_files) > 0:
            collection.load_all_tests()

        tests_to_run = list(collection.tests)
        if module is not None and module.strip():
            target_module = module.strip().lower()
            tests_to_run = [
                t for t in tests_to_run if t.module.strip().lower() == target_module
            ]

        if tags is not None and len(tags) > 0:
            tag_set = {t.strip().lower() for t in tags if t.strip()}
            tests_to_run = [
                t
                for t in tests_to_run
                if any(t_tag.strip().lower() in tag_set for t_tag in t.tags)
            ]

        # 3. Setup execution metrics and safety policy
        started_at = self._clock()
        run_id = self._id_generator()
        env_name = environment.name if environment else None

        provenance_sources: dict[str, str] = {}
        definition_fingerprints: dict[int, tuple[str | None, str]] = {}
        for definition in tests_to_run:
            source_ref = workspace_reference(definition.file_path, base_dir)
            if source_ref is None:
                source_ref = workspace_reference(
                    definition.file_path, collection.base_dir
                )
            fingerprint = canonical_fingerprint(
                {
                    "name": definition.name,
                    "module": definition.module,
                    "tags": definition.tags,
                    "request": definition.request,
                    "extract": definition.extract,
                    "assertions": definition.assertions,
                    "source": definition.source,
                    "status": definition.status,
                }
            )
            definition_fingerprints[id(definition)] = (source_ref, fingerprint)
            if source_ref is not None:
                provenance_sources[source_ref] = fingerprint
        collection_ref = workspace_reference(
            collection.file_path, base_dir or collection.base_dir
        )
        if collection_ref is not None:
            provenance_sources[collection_ref] = canonical_fingerprint(
                {
                    "name": collection.name,
                    "module": collection.module,
                    "tags": collection.tags,
                    "definitions": [
                        definition_fingerprints[id(item)][1] for item in tests_to_run
                    ],
                }
            )
        data_ref = workspace_reference(data_file, base_dir or collection.base_dir)
        if data_ref is not None and data_rows is not None:
            provenance_sources[data_ref] = canonical_fingerprint(data_rows)
        environment_ref = workspace_reference(
            environment_file, base_dir or collection.base_dir
        )
        if environment_ref is not None and environment is not None:
            provenance_sources[environment_ref] = canonical_fingerprint(
                {
                    "name": environment.name,
                    "variables": environment.variables,
                    "secrets": environment.secrets,
                    "is_production": environment.is_production,
                }
            )
        safe_environment = None
        if environment is not None:
            safe_environment = {
                key: _non_secret_identity(value)
                for key, value in environment.variables.items()
                if key not in environment.secrets and not _is_secret_key(key)
            }
        environment_fingerprint = (
            canonical_fingerprint(
                {
                    "name": env_name,
                    "is_production": environment.is_production,
                    "variables": safe_environment,
                }
            )
            if environment is not None
            else None
        )
        selection_fingerprint = canonical_fingerprint(
            {
                "module": module.strip().casefold() if module else None,
                "tags": sorted(
                    {tag.strip().casefold() for tag in tags or [] if tag.strip()}
                ),
                "tests": [(item.name, item.module) for item in tests_to_run],
            }
        )

        effective_safety = self._resolve_policy(safety_policy, allow_mutation)

        # Build execution sequence list
        if data_rows is None:
            sequences: list[tuple[int | None, dict[str, Any]]] = [(None, {})]
        else:
            sequences = [(idx, dict(row)) for idx, row in enumerate(data_rows)]

        all_case_results: list[CaseResult] = []
        timed_out = False
        resolved_total = len(tests_to_run) * len(sequences)

        def record_case(test_def: TestDefinition, result: CaseResult) -> None:
            if result.status != CaseStatus.PASSED:
                for var in test_def.extract:
                    runtime_vars.pop(var, None)
                    failed_chain_variables.add(var)
            source_ref, source_fingerprint = definition_fingerprints.get(
                id(test_def), (None, canonical_fingerprint(test_def.name))
            )
            all_case_results.append(
                replace(
                    result,
                    source_ref=source_ref,
                    source_fingerprint=source_fingerprint,
                    parameter_fingerprint=(
                        canonical_fingerprint(_non_secret_identity(row_vars))
                        if row_index is not None
                        else None
                    ),
                )
            )
            if on_progress is not None:
                on_progress(len(all_case_results), resolved_total, result.test_name)

        # 4. Execute test sequences with strict row variable isolation
        auth_variables = {
            name for test in tests_to_run for name in _auth_variables(test.request)
        }
        for row_index, row_vars in sequences:
            # Construct fresh runtime variable context for this sequence
            runtime_vars: dict[str, Any] = {}
            if environment is not None:
                runtime_vars.update(environment.variables)
            runtime_vars.update(row_vars)

            known_secrets = auth_variables.copy()
            if environment is not None:
                known_secrets.update(environment.secrets)
            for k in runtime_vars:
                if _is_secret_key(k):
                    known_secrets.add(k)

            contextual_credentials: list[str] = []

            def secret_values(
                secrets=known_secrets,
                variables=runtime_vars,
                contextual=contextual_credentials,
            ) -> list[str]:
                return self._get_secret_values(secrets, variables, contextual)

            failed_chain_variables: set[str] = set()

            for test_def in tests_to_run:
                if should_abort is not None and should_abort():
                    raise JobCanceledError("Job cancellation requested")
                # 4.0. Governance enforcement on proposed tests (FR-54)
                if (
                    test_def.status == DefinitionStatus.PROPOSED
                    and not include_proposed
                ):
                    record_case(
                        test_def,
                        CaseResult(
                            test_name=test_def.name,
                            module=test_def.module,
                            tags=list(test_def.tags),
                            status=CaseStatus.SKIPPED,
                            verified=False,
                            method=str(
                                test_def.request.method.value
                                if hasattr(test_def.request.method, "value")
                                else test_def.request.method
                            ),
                            url=self._mask_url(
                                test_def.request.url,
                                known_secrets,
                                runtime_vars,
                                contextual_credentials,
                            ),
                            status_code=None,
                            elapsed_ms=None,
                            request_headers={},
                            response_headers={},
                            assertion_results=[],
                            extracted_variables={},
                            extraction_errors=[],
                            error_message=None,
                            skip_reason=(
                                "Skipped because test status is 'proposed' "
                                "(approve via 'apiscope approve' or "
                                "pass --include-proposed)"
                            ),
                            row_index=row_index,
                            response_body="",
                        ),
                    )
                    continue

                # 4.1. Run duration ceiling enforcement
                current_time = self._clock()
                if (
                    current_time - started_at
                ).total_seconds() > self._max_run_duration_seconds:
                    timed_out = True
                    record_case(
                        test_def,
                        CaseResult(
                            test_name=test_def.name,
                            module=test_def.module,
                            tags=list(test_def.tags),
                            status=CaseStatus.SKIPPED,
                            verified=False,
                            method=str(test_def.request.method),
                            url=self._mask_url(
                                test_def.request.url,
                                known_secrets,
                                runtime_vars,
                                contextual_credentials,
                            ),
                            status_code=None,
                            elapsed_ms=None,
                            request_headers={},
                            response_headers={},
                            assertion_results=[],
                            extracted_variables={},
                            extraction_errors=[],
                            error_message=None,
                            skip_reason=(
                                f"Run duration exceeded maximum limit "
                                f"of {self._max_run_duration_seconds}s"
                            ),
                            row_index=row_index,
                        ),
                    )
                    continue

                # 4.2. Discover variables and check upstream chaining failures
                needed_vars = _request_variables(test_def.request)

                missing = sorted(needed_vars - runtime_vars.keys())
                chained = sorted(failed_chain_variables.intersection(missing))
                skip_reason = None
                error_message = None
                if chained:
                    skip_reason = f"Skipped because upstream chained variable '{{{{{chained[0]}}}}}' was not extracted"
                elif missing:
                    error_message = f"Missing required variable: '{missing[0]}'"
                else:
                    runtime_env = Environment(
                        name=env_name or "runtime",
                        variables=dict(runtime_vars),
                        secrets=set(known_secrets),
                    )
                    try:
                        http_request = test_def.to_http_request(
                            environment=runtime_env, resolver=self._resolver
                        )
                    except (VariableResolutionError, InvalidRequestError):
                        error_message = "Unable to resolve request configuration."
                if skip_reason or error_message:
                    record_case(
                        test_def,
                        CaseResult(
                            test_name=test_def.name,
                            module=test_def.module,
                            tags=list(test_def.tags),
                            status=CaseStatus.SKIPPED
                            if skip_reason
                            else CaseStatus.ERROR,
                            verified=False,
                            method=str(test_def.request.method),
                            url=self._mask_url(
                                test_def.request.url,
                                known_secrets,
                                runtime_vars,
                                contextual_credentials,
                            ),
                            status_code=None,
                            elapsed_ms=None,
                            request_headers={},
                            response_headers={},
                            assertion_results=[],
                            extracted_variables={},
                            extraction_errors=[],
                            error_message=error_message,
                            skip_reason=skip_reason,
                            dispatch_attempted=False,
                            row_index=row_index,
                        ),
                    )
                    continue

                # Ensure X-Correlation-ID trace header is set (FR-39, NFR-06)
                existing_corr = next(
                    (
                        v
                        for k, v in http_request.headers.items()
                        if k.lower() == "x-correlation-id"
                    ),
                    None,
                )
                if existing_corr is not None:
                    corr_id = existing_corr
                else:
                    corr_id = self._correlation_id_generator()
                    http_request.headers["X-Correlation-ID"] = corr_id

                active_auth = http_request.auth
                credentials = [
                    value
                    for name, value in http_request.headers.items()
                    if is_sensitive_header_name(name, _header_api_key_name(active_auth))
                    and isinstance(value, str)
                    and value
                ]
                if isinstance(active_auth, (BearerAuth, BasicAuth)):
                    credentials.extend(
                        value
                        for value in (
                            getattr(active_auth, "token", None),
                            getattr(active_auth, "password", None),
                        )
                        if isinstance(value, str) and value
                    )
                elif isinstance(active_auth, ApiKeyAuth) and active_auth.value:
                    credentials.append(active_auth.value)
                contextual_credentials.extend(credentials)
                contextual_credentials[:] = list(dict.fromkeys(contextual_credentials))

                # 4.35. Execution safety policy evaluation
                permit = effective_safety.evaluate(
                    test_def=test_def,
                    request=http_request,
                    environment=environment or runtime_env,
                )
                if not permit.permitted:
                    record_case(
                        test_def,
                        CaseResult(
                            test_name=test_def.name,
                            module=test_def.module,
                            tags=list(test_def.tags),
                            status=CaseStatus.SKIPPED,
                            verified=False,
                            method=http_request.method.value
                            if hasattr(http_request.method, "value")
                            else str(http_request.method),
                            url=self._mask_url(
                                http_request.url,
                                known_secrets,
                                runtime_vars,
                                contextual_credentials,
                            ),
                            status_code=None,
                            elapsed_ms=None,
                            request_headers=self._mask_headers(
                                http_request.headers,
                                known_secrets,
                                runtime_vars,
                                http_request.auth,
                                contextual_credentials,
                            ),
                            response_headers={},
                            assertion_results=[],
                            extracted_variables={},
                            extraction_errors=[],
                            error_message=None,
                            skip_reason=permit.reason,
                            row_index=row_index,
                            correlation_id=corr_id,
                            dispatch_attempted=False,
                            policy_blocked=True,
                        ),
                    )
                    continue

                # 4.4. Execute HTTP Request via RequestExecutor
                if should_abort is not None and should_abort():
                    raise JobCanceledError("Job cancellation requested")
                generated_correlation_id = existing_corr is None
                capture_token = (
                    capture_observer.before_dispatch(
                        test_name=test_def.name,
                        module=test_def.module,
                        row_index=row_index,
                        request=http_request,
                        generated_correlation_id=generated_correlation_id,
                    )
                    if capture_observer is not None
                    else None
                )
                try:
                    execute_options = {
                        "safety_policy": effective_safety,
                        "environment": environment or runtime_env,
                    }
                    if should_abort is not None and isinstance(
                        self._executor, RequestExecutor
                    ):
                        execute_options["should_abort"] = should_abort
                    response = self._executor.execute(http_request, **execute_options)
                except JobCanceledError:
                    if capture_observer is not None:
                        capture_observer.discard(capture_token)
                    raise
                except Exception as exc:
                    if capture_observer is not None:
                        capture_observer.discard(capture_token)
                    sanitized_err = self._mask_text(str(exc), secret_values())
                    dispatch_evidence = getattr(exc, DISPATCH_ATTEMPTED_ATTRIBUTE, None)
                    policy_blocked = isinstance(exc, ExecutionSafetyError) or bool(
                        getattr(exc, POLICY_BLOCKED_ATTRIBUTE, False)
                    )
                    record_case(
                        test_def,
                        CaseResult(
                            test_name=test_def.name,
                            module=test_def.module,
                            tags=list(test_def.tags),
                            status=CaseStatus.ERROR,
                            verified=False,
                            method=http_request.method.value
                            if hasattr(http_request.method, "value")
                            else str(http_request.method),
                            url=self._mask_url(
                                http_request.url,
                                known_secrets,
                                runtime_vars,
                                contextual_credentials,
                            ),
                            status_code=None,
                            elapsed_ms=None,
                            request_headers=self._mask_headers(
                                http_request.headers,
                                known_secrets,
                                runtime_vars,
                                http_request.auth,
                                contextual_credentials,
                            ),
                            response_headers={},
                            assertion_results=[],
                            extracted_variables={},
                            extraction_errors=[],
                            error_message=sanitized_err,
                            skip_reason=None,
                            row_index=row_index,
                            correlation_id=corr_id,
                            dispatch_attempted=(
                                None
                                if dispatch_evidence is None
                                else bool(dispatch_evidence)
                            ),
                            policy_blocked=policy_blocked,
                        ),
                    )
                    continue

                if capture_observer is not None:
                    capture_observer.after_response(capture_token, response)

                response_credentials = [
                    value
                    for name, value in (
                        *http_request.headers.items(),
                        *response.headers.items(),
                    )
                    if is_sensitive_header_name(
                        name, _header_api_key_name(http_request.auth)
                    )
                    and isinstance(value, str)
                    and value
                ]
                auth = http_request.auth
                if isinstance(auth, (BearerAuth, BasicAuth)):
                    contextual_credentials.extend(
                        value
                        for value in (
                            getattr(auth, "token", None),
                            getattr(auth, "password", None),
                        )
                        if isinstance(value, str) and value
                    )
                elif isinstance(auth, ApiKeyAuth) and auth.value:
                    response_credentials.append(auth.value)
                contextual_credentials.extend(response_credentials)
                contextual_credentials[:] = list(dict.fromkeys(contextual_credentials))

                # 4.5. Assertion Evaluation
                assertion_summary = self._assertion_engine.evaluate(
                    response,
                    test_def.assertions,
                )

                # 4.6. Response Extraction
                if hasattr(self._extractor, "extract_all"):
                    extracted_dict, extraction_errors = self._extractor.extract_all(
                        response,
                        test_def.extract,
                    )
                else:
                    extracted_dict = {}
                    extraction_errors = []
                    for v_name, v_expr in test_def.extract.items():
                        extracted_val = self._extractor.extract(response, v_expr)
                        if extracted_val is not None:
                            extracted_dict[v_name] = extracted_val
                        else:
                            extraction_errors.append(
                                f"No value extracted for variable '{v_name}'"
                            )

                # 4.7. Outcome Assessment
                if not assertion_summary.verified:
                    status = CaseStatus.FAILED
                    error_message = "Test has no assertions (unverified)"
                elif not assertion_summary.success:
                    status = CaseStatus.FAILED
                    error_message = assertion_summary.message or "Assertions failed"
                elif extraction_errors:
                    status = CaseStatus.FAILED
                    error_message = "; ".join(extraction_errors)
                else:
                    status = CaseStatus.PASSED
                    error_message = None

                # 4.8. Context Propagation (RAW values passed forward only if PASSED)
                if status == CaseStatus.PASSED:
                    for k, v in extracted_dict.items():
                        runtime_vars[k] = v
                        failed_chain_variables.discard(k)
                        if (
                            _is_secret_key(k)
                            or k in known_secrets
                            or isinstance(v, str)
                            and any(v == secret for secret in secret_values())
                        ):
                            known_secrets.add(k)

                # 4.9. Assemble Masked CaseResult
                serialized_assertions = []
                for assertion_index, result in enumerate(assertion_summary.results):
                    rule = (
                        test_def.assertions[assertion_index]
                        if assertion_index < len(test_def.assertions)
                        else {}
                    )
                    header_name = rule.get("name") if isinstance(rule, dict) else None
                    sensitive_header = isinstance(
                        header_name, str
                    ) and is_sensitive_header_name(
                        header_name, _header_api_key_name(http_request.auth)
                    )
                    serialized_assertions.append(
                        self._mask_assertion_dict(
                            result.to_dict()
                            if hasattr(result, "to_dict")
                            else dict(result),
                            known_secrets,
                            runtime_vars,
                            sensitive_header=sensitive_header,
                            contextual_credentials=contextual_credentials,
                        )
                    )

                resp_body_str = response.body or "" if hasattr(response, "body") else ""
                masked_body = self._mask_response_preview(
                    resp_body_str, secret_values()
                )

                record_case(
                    test_def,
                    CaseResult(
                        test_name=test_def.name,
                        module=test_def.module,
                        tags=list(test_def.tags),
                        status=status,
                        verified=assertion_summary.verified,
                        assertion_passed=assertion_summary.success
                        if assertion_summary.verified
                        and not assertion_summary.has_evaluation_errors
                        else None,
                        assertion_evaluation_error=assertion_summary.has_evaluation_errors,
                        method=http_request.method.value
                        if hasattr(http_request.method, "value")
                        else str(http_request.method),
                        url=self._mask_url(
                            http_request.url,
                            known_secrets,
                            runtime_vars,
                            contextual_credentials,
                        ),
                        status_code=response.status_code,
                        elapsed_ms=response.elapsed_ms,
                        request_headers=self._mask_headers(
                            http_request.headers,
                            known_secrets,
                            runtime_vars,
                            http_request.auth,
                            contextual_credentials,
                        ),
                        response_headers=self._mask_headers(
                            response.headers,
                            known_secrets,
                            runtime_vars,
                            http_request.auth,
                            contextual_credentials,
                        ),
                        assertion_results=serialized_assertions,
                        extracted_variables=self._mask_extracted(
                            extracted_dict,
                            known_secrets,
                            runtime_vars,
                            contextual_credentials,
                        ),
                        extraction_errors=[
                            self._mask_text(
                                error,
                                secret_values(),
                            )
                            for error in extraction_errors
                        ],
                        error_message=self._mask_text(
                            error_message,
                            secret_values(),
                        )
                        if error_message
                        else None,
                        skip_reason=None,
                        row_index=row_index,
                        response_body=masked_body,
                        correlation_id=corr_id,
                        dispatch_attempted=True,
                    ),
                )

        # 5. Compile aggregate RunResult
        if on_progress is not None and resolved_total == 0:
            on_progress(resolved_total, resolved_total, "completed")
        finished_at = self._clock()
        duration_ms = max(0.0, (finished_at - started_at).total_seconds() * 1000.0)

        passed_count = sum(1 for r in all_case_results if r.status == CaseStatus.PASSED)
        failed_count = sum(1 for r in all_case_results if r.status == CaseStatus.FAILED)
        error_count = sum(1 for r in all_case_results if r.status == CaseStatus.ERROR)
        skipped_count = sum(
            1 for r in all_case_results if r.status == CaseStatus.SKIPPED
        )

        timed_out = timed_out or duration_ms > self._max_run_duration_seconds * 1000
        return RunResult(
            run_id=run_id,
            environment_name=env_name,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            total_tests=len(all_case_results),
            passed_tests=passed_count,
            failed_tests=failed_count,
            error_tests=error_count,
            skipped_tests=skipped_count,
            results=all_case_results,
            timed_out=timed_out,
            has_warnings=timed_out,
            source_fingerprints=provenance_sources or None,
            environment_fingerprint=environment_fingerprint,
            selection_fingerprint=selection_fingerprint,
        )

    def close(self) -> None:
        """Close the internally owned request executor, if any."""
        if self._owns_executor:
            self._executor.close()

    def isolated_for_manual(self, safety_policy: ExecutionSafetyPolicy) -> RunService:
        """Create an independent Manual Lab service with isolated cookies."""
        if not isinstance(self._executor, RequestExecutor):
            raise DefinitionError("Manual Lab requires an isolatable RequestExecutor")
        service = RunService(
            executor=self._executor.isolated_copy(safety_policy),
            safety_policy=safety_policy,
            max_run_duration_seconds=min(self._max_run_duration_seconds, 60.0),
        )
        service._owns_executor = True
        return service

    def dry_run(
        self,
        collection: TestCollection,
        environment: Environment | None = None,
        module: str | None = None,
        tags: list[str] | None = None,
        include_proposed: bool = False,
        allow_mutation: bool | None = None,
        safety_policy: ExecutionSafetyPolicy | None = None,
    ) -> DryRunReport:
        """Simulate and preview execution without making network calls or DB writes.

        Evaluates governance gates, variable dependencies, secrets masking, risk
        categories, and safety policy permissions for all target test definitions.

        Args:
            collection: The TestCollection containing tests to evaluate.
            environment: Optional Environment providing variable and secret bindings.
            module: Optional module filter to evaluate only matching tests.
            tags: Optional tags filter to evaluate tests matching at least one tag.
            include_proposed: Whether tests with status 'proposed' are permitted.
            allow_mutation: Whether mutating operations are authorized.
            safety_policy: Optional override safety policy.

        Returns:
            DryRunReport detailing planned operations, risk counts, and missing vars.
        """
        if len(collection.tests) == 0 and len(collection.test_files) > 0:
            collection.load_all_tests()

        tests_to_plan = list(collection.tests)
        if module is not None and module.strip():
            target_module = module.strip().lower()
            tests_to_plan = [
                t for t in tests_to_plan if t.module.strip().lower() == target_module
            ]

        if tags is not None and len(tags) > 0:
            tag_set = {t.strip().lower() for t in tags if t.strip()}
            tests_to_plan = [
                t
                for t in tests_to_plan
                if any(t_tag.strip().lower() in tag_set for t_tag in t.tags)
            ]

        effective_safety = self._resolve_policy(safety_policy, allow_mutation)

        runtime_vars: dict[str, Any] = {}
        if environment is not None:
            runtime_vars.update(environment.variables)

        known_secrets = {
            name for test in tests_to_plan for name in _auth_variables(test.request)
        }
        if environment is not None:
            known_secrets.update(environment.secrets)
        for k in runtime_vars:
            if _is_secret_key(k):
                known_secrets.add(k)

        read_only_count = 0
        mutating_count = 0
        destructive_count = 0
        unknown_count = 0
        approved_count = 0
        proposed_count = 0
        executable_count = 0
        blocked_count = 0
        all_missing_vars: set[str] = set()
        planned_ops: list[PlannedOperation] = []

        for test_def in tests_to_plan:
            status_val = (
                test_def.status.value
                if hasattr(test_def.status, "value")
                else str(test_def.status)
            )
            if test_def.status == DefinitionStatus.APPROVED:
                approved_count += 1
            else:
                proposed_count += 1

            needed_vars = _request_variables(test_def.request)
            test_missing = sorted([v for v in needed_vars if v not in runtime_vars])
            all_missing_vars.update(test_missing)

            # Resolve URL using resolver if variables are available
            resolved_url = test_def.request.url
            with contextlib.suppress(Exception):
                resolved_url = self._resolver.resolve_text(
                    test_def.request.url, runtime_vars
                )

            masked_url = self._mask_url(resolved_url, known_secrets, runtime_vars)
            masked_headers = self._mask_headers(
                test_def.request.headers,
                known_secrets,
                runtime_vars,
                test_def.request.auth,
            )

            method_str = (
                test_def.request.method.value
                if hasattr(test_def.request.method, "value")
                else str(test_def.request.method)
            ).upper()

            risk = effective_safety.classify_operation(
                method=method_str,
                url=resolved_url,
                tags=test_def.tags,
            )

            if risk == OperationRisk.READ_ONLY:
                read_only_count += 1
            elif risk == OperationRisk.MUTATING:
                mutating_count += 1
            elif risk == OperationRisk.DESTRUCTIVE:
                destructive_count += 1
            else:
                unknown_count += 1

            block_reason: str | None = None
            will_execute = True

            if test_def.status == DefinitionStatus.PROPOSED and not include_proposed:
                will_execute = False
                block_reason = (
                    "Skipped because test status is 'proposed' "
                    "(approve via 'apiscope approve' or pass --include-proposed)"
                )
            else:
                preview_request = replace(test_def.request, url=resolved_url)
                permit = effective_safety.evaluate(
                    test_def=test_def,
                    request=preview_request,
                    environment=environment,
                )
                if permit.permitted:
                    permit = effective_safety.evaluate(
                        request=preview_request, environment=environment
                    )
                if not permit.permitted:
                    will_execute = False
                    block_reason = permit.reason

            if will_execute:
                executable_count += 1
            else:
                blocked_count += 1

            planned_ops.append(
                PlannedOperation(
                    test_name=test_def.name,
                    module=test_def.module,
                    method=method_str,
                    url=masked_url,
                    risk=risk,
                    status=status_val,
                    will_execute=will_execute,
                    block_reason=block_reason,
                    missing_variables=test_missing,
                    masked_headers=masked_headers,
                )
            )

        env_name = environment.name if environment else None
        return DryRunReport(
            suite_name=collection.name or "Unnamed Suite",
            environment_name=env_name,
            total_operations=len(tests_to_plan),
            read_only_count=read_only_count,
            mutating_count=mutating_count,
            destructive_count=destructive_count,
            unknown_count=unknown_count,
            approved_count=approved_count,
            proposed_count=proposed_count,
            executable_count=executable_count,
            blocked_count=blocked_count,
            operations=planned_ops,
            missing_variables=sorted(all_missing_vars),
        )

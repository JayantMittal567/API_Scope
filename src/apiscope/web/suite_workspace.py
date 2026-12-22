"""Bounded workspace suite discovery and optimistic inline-suite editing."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import threading
import urllib.parse
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    field_validator,
)

from apiscope.core.assertions.engine import AssertionEngine
from apiscope.core.logging_config import is_sensitive_header_name
from apiscope.definitions.collection import parse_collection, validate_safe_path
from apiscope.definitions.yaml_loader import parse_test_definition

_locks_guard = threading.Lock()
_locks: dict[str, threading.RLock] = {}
_MAX_FILE = 1_000_000
_MAX_TESTS = 500
_SECRET_KEY = re.compile(
    r"(?:authorization|cookie|token|secret|password|passwd|session|api.?key|credential|^auth$)",
    re.I,
)
_REF = re.compile(r"\{\{[A-Za-z_][A-Za-z0-9_.-]*\}\}")
_FORBIDDEN_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".cache",
    "cache",
    "caches",
    "node_modules",
    ".tox",
    ".apiscope",
    "specs",
    "environments",
    "benchmarks",
    "sample_app",
}
_MAX_YAML_NODES = 20_000
_MAX_YAML_DEPTH = 40


def _lock(path: Path) -> threading.RLock:
    key = os.path.normcase(str(path.resolve()))
    with _locks_guard:
        return _locks.setdefault(key, threading.RLock())


def _safe_ref(
    root: Path,
    ref: str,
    *,
    writing: bool = False,
    forbidden_dirs: set[str] | None = None,
    forbidden_files: set[str] | None = None,
) -> Path:
    if (
        not ref
        or Path(ref).is_absolute()
        or ":" in ref
        or "\\" in ref
        or ".." in ref.split("/")
    ):
        raise HTTPException(422, detail={"code": "invalid_workspace_reference"})
    try:
        path = validate_safe_path(root, ref)
    except Exception:
        raise HTTPException(
            422, detail={"code": "invalid_workspace_reference"}
        ) from None
    if path.suffix.lower() not in {".yaml", ".yml"}:
        raise HTTPException(422, detail={"code": "unsupported_extension"})
    rel_parts = [part.casefold() for part in path.relative_to(root.resolve()).parts]
    blocked_dirs = _FORBIDDEN_DIRS | {d.casefold() for d in (forbidden_dirs or ())}
    blocked_files = {f.casefold() for f in (forbidden_files or ())}
    if rel_parts and rel_parts[-1] in blocked_files:
        raise HTTPException(422, detail={"code": "reserved_workspace_path"})
    if writing and blocked_dirs.intersection(rel_parts):
        raise HTTPException(422, detail={"code": "reserved_workspace_path"})
    if not writing and (
        blocked_dirs.intersection(rel_parts[:-1])
        or (rel_parts and rel_parts[-1] in blocked_files)
    ):
        raise HTTPException(422, detail={"code": "reserved_workspace_path"})
    return path


def bounded_yaml_load(
    raw: bytes | str,
    *,
    max_nodes: int = _MAX_YAML_NODES,
    max_depth: int = _MAX_YAML_DEPTH,
) -> Any:
    root_node = yaml.compose(raw, Loader=yaml.SafeLoader)
    stack: list[tuple[Any, int, frozenset[int]]] = [(root_node, 0, frozenset())]
    count = 0
    while stack:
        node, depth, ancestors = stack.pop()
        if node is None:
            continue
        count += 1
        if count > max_nodes or depth > max_depth or id(node) in ancestors:
            raise ValueError("YAML structure exceeds supported bounds")
        next_ancestors = ancestors | {id(node)}
        children = getattr(node, "value", ())
        if isinstance(children, list):
            for child in children:
                if isinstance(child, tuple):
                    stack.extend((part, depth + 1, next_ancestors) for part in child)
                else:
                    stack.append((child, depth + 1, next_ancestors))
    return yaml.safe_load(raw)


def _bounded_yaml(raw: bytes) -> Any:
    return bounded_yaml_load(raw)


def _revision(raw: bytes, secret: bytes) -> str:
    return hmac.new(secret, raw, hashlib.sha256).hexdigest()


def _walk_files(
    base: Path, extensions: set[str], limit: int = 201
) -> tuple[list[Path], bool]:
    files: list[Path] = []
    for visited, (current, dirs, names) in enumerate(
        os.walk(base, followlinks=False), 1
    ):
        dirs[:] = [
            name
            for name in dirs
            if name.casefold() not in _FORBIDDEN_DIRS
            and not (Path(current) / name).is_symlink()
        ]
        if visited > 5_000:
            return files, True
        for name in names:
            if Path(name).suffix.casefold() in extensions:
                files.append(Path(current) / name)
                if len(files) >= limit:
                    return files, True
    return files, False


def _contains_sensitive(value: Any) -> bool:
    if isinstance(value, str):
        try:
            parsed = urllib.parse.urlsplit(value)
            return parsed.username is not None or any(
                _SECRET_KEY.search(name)
                for name, _ in urllib.parse.parse_qsl(
                    parsed.query, keep_blank_values=True
                )
            )
        except ValueError:
            return False
    if isinstance(value, dict):
        return any(
            _SECRET_KEY.search(str(key))
            or is_sensitive_header_name(str(key))
            or _contains_sensitive(child)
            for key, child in value.items()
        )
    if isinstance(value, list):
        return any(_contains_sensitive(child) for child in value)
    return False


def _read(root: Path, ref: str, secret: bytes) -> tuple[Path, dict[str, Any], str]:
    path = _safe_ref(root, ref)
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_FILE + 1)
        if len(raw) > _MAX_FILE:
            raise ValueError
        data = _bounded_yaml(raw)
        if not isinstance(data, dict) or not isinstance(data.get("tests"), list):
            raise ValueError
        if len(data["tests"]) > _MAX_TESTS:
            raise ValueError
        # Multi-file collections are read-only: never flatten or replace includes.
        if any(isinstance(x, str) for x in data["tests"]):
            raise HTTPException(
                409, detail={"code": "unsupported_read_only_collection"}
            )
        if any(not isinstance(x, dict) for x in data["tests"]):
            raise ValueError
        collection = parse_collection(data, load_tests=False)
        for test_def in collection.tests:
            if test_def.assertions and AssertionEngine().validate_rules(
                test_def.assertions
            ):
                raise ValueError
        return path, data, _revision(raw, secret)
    except HTTPException:
        raise
    except FileNotFoundError:
        raise HTTPException(404, detail={"code": "suite_not_found"}) from None
    except Exception:
        raise HTTPException(
            422, detail={"code": "invalid_or_unsupported_suite"}
        ) from None


def _projection(value: Any, key: str = "") -> Any:
    if key.casefold() == "auth" and isinstance(value, dict):
        projected = {}
        for child_key, child_value in value.items():
            if child_key in {"token", "password", "username", "value"}:
                projected[child_key] = {"protected": True, "redacted": True}
            else:
                projected[child_key] = _projection(child_value, child_key)
        return projected
    if _SECRET_KEY.search(key) or is_sensitive_header_name(key):
        return (
            {"protected": True, "redacted": True}
            if isinstance(value, (str, dict))
            else value
        )
    if key.casefold() == "url" and isinstance(value, str):
        parsed = urllib.parse.urlsplit(value)
        if parsed.username is not None or any(
            _SECRET_KEY.search(k)
            for k, _ in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        ):
            return {"protected": True, "redacted": True}
        return value
    if isinstance(value, dict):
        return {str(k): _projection(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_projection(v, key) for v in value]
    return value


def _project_test(value: dict[str, Any]) -> dict[str, Any]:
    projected = _projection(value)
    request_raw = value.get("request")
    auth = request_raw.get("auth") if isinstance(request_raw, dict) else None
    request = projected.get("request") if isinstance(projected, dict) else None
    if not isinstance(auth, dict) or not isinstance(request, dict):
        return projected
    header_name = _api_key_header(auth)
    if header_name:
        headers = request.get("headers")
        if isinstance(headers, dict):
            target_cf = header_name.casefold()
            for hdr_key in list(headers.keys()):
                if hdr_key.casefold() == target_cf and isinstance(
                    headers[hdr_key], (str, dict)
                ):
                    headers[hdr_key] = {"protected": True, "redacted": True}
    query_name = _api_key_query(auth)
    if query_name:
        url = request.get("url")
        if isinstance(url, str):
            parsed = urllib.parse.urlsplit(url)
            if any(
                name == query_name
                for name, _ in urllib.parse.parse_qsl(
                    parsed.query, keep_blank_values=True
                )
            ):
                request["url"] = {"protected": True, "redacted": True}
        params = request.get("params")
        if (
            isinstance(params, dict)
            and query_name in params
            and isinstance(params[query_name], (str, dict))
        ):
            params[query_name] = {"protected": True, "redacted": True}
    return projected


def _api_key_header(value: Any) -> str | None:
    if (
        not isinstance(value, dict)
        or str(value.get("type", "")).casefold() != "api_key"
    ):
        return None
    if str(value.get("location", "header")).casefold() != "header":
        return None
    name = value.get("name")
    return name.strip() if isinstance(name, str) and name.strip() else None


def _api_key_query(value: Any) -> str | None:
    if (
        not isinstance(value, dict)
        or str(value.get("type", "")).casefold() != "api_key"
    ):
        return None
    if str(value.get("location", "header")).casefold() != "query":
        return None
    name = value.get("name")
    return name.strip() if isinstance(name, str) and name.strip() else None


def _restore_test(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    old_request = old.get("request", {}) if isinstance(old.get("request"), dict) else {}
    new = dict(new)
    old_query = _api_key_query(old_request.get("auth"))
    old_header = _api_key_header(old_request.get("auth"))
    new_req_raw = dict(new["request"]) if isinstance(new.get("request"), dict) else None
    new_query = (
        _api_key_query(new_req_raw.get("auth")) if new_req_raw is not None else None
    )
    new_header = (
        _api_key_header(new_req_raw.get("auth")) if new_req_raw is not None else None
    )
    protected_headers_cf = {n.casefold() for n in (old_header, new_header) if n}
    protected_queries = {n for n in (old_query, new_query) if n}

    if new_req_raw is not None:
        old_url = old_request.get("url")
        if (
            old_query
            and isinstance(old_url, str)
            and new_req_raw.get("url") == {"protected": True, "redacted": True}
            and any(
                name == old_query
                for name, _ in urllib.parse.parse_qsl(
                    urllib.parse.urlsplit(old_url).query, keep_blank_values=True
                )
            )
        ):
            new_req_raw["url"] = old_url
        elif (
            protected_queries
            and isinstance(new_req_raw.get("url"), str)
            and new_req_raw.get("url") != old_url
        ):
            parsed = urllib.parse.urlsplit(new_req_raw["url"])
            pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            if any(
                name in protected_queries and value and not _REF.fullmatch(value)
                for name, value in pairs
            ):
                raise HTTPException(
                    422, detail={"code": "credential_reference_required"}
                )
            if (
                old_query
                and isinstance(old_url, str)
                and any(
                    name == old_query
                    for name, _ in urllib.parse.parse_qsl(
                        urllib.parse.urlsplit(old_url).query, keep_blank_values=True
                    )
                )
            ):
                raise HTTPException(422, detail={"code": "protected_field_replacement"})

        old_headers = (
            old_request.get("headers")
            if isinstance(old_request.get("headers"), dict)
            else {}
        )
        old_hdr_by_cf = {str(k).casefold(): (k, v) for k, v in old_headers.items()}
        if protected_headers_cf:
            if isinstance(new_req_raw.get("headers"), dict):
                new_headers = dict(new_req_raw["headers"])
                for hdr_key in list(new_headers.keys()):
                    cf = hdr_key.casefold()
                    if cf in protected_headers_cf:
                        old_match = (
                            old_headers[hdr_key]
                            if hdr_key in old_headers
                            else old_hdr_by_cf.get(cf, (None, None))[1]
                        )
                        new_headers[hdr_key] = _restore_protected(
                            old_match, new_headers[hdr_key], "api_key"
                        )
                for cf in protected_headers_cf:
                    if (
                        not any(k.casefold() == cf for k in new_headers)
                        and cf in old_hdr_by_cf
                    ):
                        orig_k, orig_v = old_hdr_by_cf[cf]
                        new_headers[orig_k] = orig_v
                new_req_raw["headers"] = new_headers
            elif "headers" in new_req_raw and new_req_raw["headers"] is None:
                if any(cf in old_hdr_by_cf for cf in protected_headers_cf):
                    raise HTTPException(422, detail={"code": "protected_field_removal"})
            elif "headers" not in new_req_raw:
                preserved_headers = {
                    orig_k: orig_v
                    for cf, (orig_k, orig_v) in old_hdr_by_cf.items()
                    if cf in protected_headers_cf
                }
                if preserved_headers:
                    new_req_raw["headers"] = preserved_headers

        old_params = (
            old_request.get("params")
            if isinstance(old_request.get("params"), dict)
            else {}
        )
        if protected_queries:
            if isinstance(new_req_raw.get("params"), dict):
                new_params = dict(new_req_raw["params"])
                for param_key in list(new_params.keys()):
                    if param_key in protected_queries:
                        new_params[param_key] = _restore_protected(
                            old_params.get(param_key), new_params[param_key], "api_key"
                        )
                for q_name in protected_queries:
                    if q_name not in new_params and q_name in old_params:
                        new_params[q_name] = old_params[q_name]
                new_req_raw["params"] = new_params
            elif "params" in new_req_raw and new_req_raw["params"] is None:
                if any(q in old_params for q in protected_queries):
                    raise HTTPException(422, detail={"code": "protected_field_removal"})
            elif "params" not in new_req_raw:
                preserved_params = {
                    q: old_params[q] for q in protected_queries if q in old_params
                }
                if preserved_params:
                    new_req_raw["params"] = preserved_params

        new["request"] = new_req_raw

    return _restore_protected(old, new)


class SuiteWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suite_path: StrictStr = Field(min_length=1, max_length=240)
    expected_suite_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    test: dict[str, Any] = Field(default_factory=dict)
    original_name: StrictStr | None = None
    original_module: StrictStr | None = None
    confirm_assertions: StrictBool = False
    operation: StrictStr = Field(default="upsert", pattern="^(upsert|remove)$")

    @field_validator("original_name", "original_module")
    @classmethod
    def nonblank_identity(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("identity cannot be blank")
        return value


class SuiteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suite_path: StrictStr = Field(min_length=1, max_length=240)
    name: StrictStr = Field(min_length=1, max_length=200)
    module: StrictStr = Field(min_length=1, max_length=200)

    @field_validator("name", "module")
    @classmethod
    def nonblank_metadata(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("metadata cannot be blank")
        return value


def _restore_protected(old: Any, new: Any, key: str = "") -> Any:
    marker = isinstance(new, dict) and new == {"protected": True, "redacted": True}
    sensitive = bool(
        _SECRET_KEY.search(key)
        or is_sensitive_header_name(key)
        or (key.casefold() == "url" and _contains_sensitive(old))
    )
    if marker:
        if not sensitive or old is None:
            raise HTTPException(422, detail={"code": "invalid_redaction_marker"})
        return old
    if key.casefold() == "url" and isinstance(new, str):
        parsed = urllib.parse.urlsplit(new)
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if parsed.username is not None or any(
            _SECRET_KEY.search(name) and value and not _REF.fullmatch(value)
            for name, value in pairs
        ):
            raise HTTPException(422, detail={"code": "credential_reference_required"})
        if (
            old is not None
            and _projection(old, key) == {"protected": True, "redacted": True}
            and new != old
        ):
            raise HTTPException(422, detail={"code": "protected_field_replacement"})
        return new
    if sensitive:
        if marker:
            return old
        if key.lower() == "auth" and isinstance(new, dict):
            auth_old = old if isinstance(old, dict) else {}
            old_type = str(auth_old.get("type") or "").casefold()
            new_type = str(new.get("type") or old_type).casefold()
            same_type = not old_type or old_type == new_type
            result = {}
            for auth_key, value in new.items():
                sensitive_auth_key = (
                    "password"
                    if auth_key == "username"
                    else "api_key"
                    if auth_key == "value" and new_type == "api_key"
                    else auth_key
                )
                result[auth_key] = _restore_protected(
                    auth_old.get(auth_key) if same_type else None,
                    value,
                    sensitive_auth_key,
                )
            return result
        if old is not None and new != old:
            raise HTTPException(422, detail={"code": "protected_field_replacement"})
        if isinstance(new, (dict, list)) and old is None:
            raise HTTPException(422, detail={"code": "credential_reference_required"})
        if isinstance(new, (dict, list)) and old is not None and new != old:
            raise HTTPException(422, detail={"code": "protected_field_replacement"})
        if isinstance(new, str) and new and not _REF.fullmatch(new):
            raise HTTPException(422, detail={"code": "credential_reference_required"})
        return new
    if isinstance(new, dict) and (isinstance(old, dict) or old is None):
        old = old if isinstance(old, dict) else {}
        result = {}
        for child_key, child_value in new.items():
            result[child_key] = _restore_protected(
                old.get(child_key), child_value, str(child_key)
            )
        for child_key, child_value in old.items():
            if child_key not in new and _contains_sensitive(child_value):
                result[child_key] = child_value
        return result
    if isinstance(old, dict) and new is None and _contains_sensitive(old):
        raise HTTPException(422, detail={"code": "protected_field_removal"})
    if isinstance(new, list) and (isinstance(old, list) or old is None):
        old = old if isinstance(old, list) else []
        result = [
            _restore_protected(old[index] if index < len(old) else None, item, key)
            for index, item in enumerate(new)
        ]
        for item in old[len(new) :]:
            if _contains_sensitive(item):
                result.append(item)
        return result
    if (
        isinstance(new, dict)
        and "protected" in new
        or isinstance(new, dict)
        and "redacted" in new
    ):
        raise HTTPException(422, detail={"code": "invalid_redaction_marker"})
    return new


def create_suite_router(
    root: Path,
    revision_secret: bytes | None = None,
    *,
    extra_forbidden_dirs: set[str] | None = None,
    extra_forbidden_files: set[str] | None = None,
) -> APIRouter:
    router = APIRouter()
    secret = revision_secret or os.urandom(32)
    f_dirs = {d.casefold() for d in (extra_forbidden_dirs or ())}
    f_files = {f.casefold() for f in (extra_forbidden_files or ())}

    def ref_path(ref: str, *, writing: bool = False) -> Path:
        return _safe_ref(
            root,
            ref,
            writing=writing,
            forbidden_dirs=f_dirs,
            forbidden_files=f_files,
        )

    def discover(directory: str, extensions: set[str]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        base = root / directory
        if not base.is_dir():
            return found
        paths, _truncated = _walk_files(base, extensions)
        for path in paths:
            if len(found) >= 200:
                break
            if not path.is_file():
                continue
            try:
                safe = validate_safe_path(root, path.relative_to(root).as_posix())
                if safe.stat().st_size > _MAX_FILE:
                    found.append(
                        {
                            "reference": safe.relative_to(root).as_posix(),
                            "available": False,
                            "state": "too_large",
                        }
                    )
                else:
                    found.append(
                        {
                            "reference": safe.relative_to(root).as_posix(),
                            "available": True,
                        }
                    )
            except Exception:
                continue
        return found

    @router.get("/api/environments")
    def environments() -> dict[str, Any]:
        return {"items": discover("environments", {".yaml", ".yml"})}

    @router.get("/api/specifications")
    def specifications() -> dict[str, Any]:
        return {"items": discover("specs", {".yaml", ".yml", ".json"})}

    @router.get("/api/workspace/readiness")
    def readiness() -> dict[str, Any]:
        return {
            "suites": sum(item.get("editable") is True for item in suites()["items"]),
            "environments": sum(
                item.get("available") is True
                for item in discover("environments", {".yaml", ".yml"})
            ),
            "specifications": sum(
                item.get("available") is True
                for item in discover("specs", {".yaml", ".yml", ".json"})
            ),
        }

    @router.get("/api/suites")
    def suites() -> dict[str, Any]:
        items = []
        paths, truncated = _walk_files(root, {".yaml", ".yml"})
        try:
            for path in paths[:200]:
                ref = path.relative_to(root).as_posix()
                parts = [p.casefold() for p in path.relative_to(root).parts]
                if f_dirs.intersection(parts) or (parts and parts[-1] in f_files):
                    continue
                try:
                    _, data, digest = _read(root, ref, secret)
                    items.append(
                        {
                            "suite_path": ref,
                            "name": str(data.get("name", path.stem)),
                            "suite_hash": digest,
                            "editable": True,
                        }
                    )
                except HTTPException as exc:
                    items.append(
                        {
                            "suite_path": ref,
                            "name": path.stem,
                            "editable": False,
                            "state": exc.detail,
                        }
                    )
        except OSError:
            pass
        return {"items": items[:200], "truncated": truncated or len(paths) > 200}

    @router.get("/api/suites/detail")
    def detail(suite_path: str) -> dict[str, Any]:
        ref_path(suite_path, writing=False)
        _, data, digest = _read(root, suite_path, secret)
        return {
            "suite_path": suite_path,
            "suite_hash": digest,
            "name": data.get("name"),
            "module": data.get("module"),
            "tests": [_project_test(x) for x in data["tests"]],
            "editable": True,
        }

    @router.post("/api/suites")
    def create(payload: SuiteCreate) -> dict[str, Any]:
        path = ref_path(payload.suite_path, writing=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        ref_path(payload.suite_path, writing=True)
        with _lock(path):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                raise HTTPException(409, detail={"code": "suite_exists"}) from None
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    yaml.safe_dump(
                        {
                            "name": payload.name.strip(),
                            "module": payload.module.strip(),
                            "tests": [],
                        },
                        stream,
                        sort_keys=False,
                    )
            except Exception:
                path.unlink(missing_ok=True)
                raise
            ref_path(payload.suite_path, writing=True)
        return {
            "suite_path": payload.suite_path,
            "suite_hash": _revision(path.read_bytes(), secret),
            "tests": [],
        }

    @router.put("/api/suites/tests")
    def edit(payload: SuiteWrite) -> dict[str, Any]:
        path = ref_path(payload.suite_path, writing=True)
        with _lock(path):
            path, data, digest = _read(root, payload.suite_path, secret)
            if digest != payload.expected_suite_hash:
                raise HTTPException(
                    409,
                    detail={
                        "code": "stale_suite_revision",
                        "current_suite_hash": digest,
                    },
                )
            tests = data["tests"]
            default_module = str(data.get("module", ""))

            def _test_identity(item: dict[str, Any]) -> tuple[str, str]:
                return (
                    str(item.get("name", "")).strip().casefold(),
                    str(item.get("module", default_module)).strip().casefold(),
                )

            if payload.operation == "remove":
                if payload.original_name is None or not payload.original_name.strip():
                    raise HTTPException(
                        422, detail={"code": "original_identity_required"}
                    )
                target_name = payload.original_name.strip().casefold()
                target_module = (
                    payload.original_module.strip().casefold()
                    if payload.original_module is not None
                    else None
                )
                matches = [
                    i
                    for i, item in enumerate(tests)
                    if _test_identity(item)[0] == target_name
                    and (
                        target_module is None
                        or _test_identity(item)[1] == target_module
                    )
                ]
                if len(matches) != 1:
                    raise HTTPException(
                        409, detail={"code": "ambiguous_or_missing_test"}
                    )
                del tests[matches[0]]
            else:
                if payload.confirm_assertions is not True:
                    raise HTTPException(
                        422, detail={"code": "assertions_confirmation_required"}
                    )
                skip_index = -1
                if payload.original_name is not None:
                    target_name = payload.original_name.strip().casefold()
                    target_module = (
                        payload.original_module.strip().casefold()
                        if payload.original_module is not None
                        else None
                    )
                    matches = [
                        i
                        for i, item in enumerate(tests)
                        if _test_identity(item)[0] == target_name
                        and (
                            target_module is None
                            or _test_identity(item)[1] == target_module
                        )
                    ]
                    if len(matches) != 1:
                        raise HTTPException(
                            409, detail={"code": "ambiguous_or_missing_test"}
                        )
                    skip_index = matches[0]
                    original = tests[skip_index]
                    if any(
                        key in payload.test
                        and payload.test[key] != original.get(key, default)
                        for key, default in (
                            ("source", "handwritten"),
                            ("status", "approved"),
                        )
                    ):
                        raise HTTPException(
                            422, detail={"code": "approval_fields_immutable"}
                        )
                    revised = _restore_test(original, payload.test)
                    revised["source"] = original.get("source", "handwritten")
                    revised["status"] = original.get("status", "approved")
                else:
                    if "source" in payload.test or "status" in payload.test:
                        raise HTTPException(
                            422, detail={"code": "approval_fields_immutable"}
                        )
                    revised = _restore_test({}, payload.test)
                    revised["source"] = "handwritten"
                    revised["status"] = "approved"
                try:
                    parsed = parse_test_definition(revised)
                    if not parsed.assertions or AssertionEngine().validate_rules(
                        parsed.assertions
                    ):
                        raise ValueError
                except Exception:
                    raise HTTPException(
                        422, detail={"code": "invalid_regression_definition"}
                    ) from None
                proposed_identity = (
                    parsed.name.strip().casefold(),
                    parsed.module.strip().casefold(),
                )
                if any(
                    idx != skip_index and _test_identity(item) == proposed_identity
                    for idx, item in enumerate(tests)
                ):
                    raise HTTPException(409, detail={"code": "duplicate_test_identity"})
                if skip_index >= 0:
                    tests[skip_index] = revised
                else:
                    tests.append(revised)
            encoded = yaml.safe_dump(data, sort_keys=False, allow_unicode=True).encode()
            if len(encoded) > _MAX_FILE or len(data["tests"]) > _MAX_TESTS:
                raise HTTPException(422, detail={"code": "suite_too_large"})
            try:
                proposed = _bounded_yaml(encoded)
                if (
                    not isinstance(proposed, dict)
                    or not isinstance(proposed.get("tests"), list)
                    or any(not isinstance(item, dict) for item in proposed["tests"])
                ):
                    raise ValueError
                parse_collection(proposed, load_tests=False)
            except Exception:
                raise HTTPException(
                    422, detail={"code": "invalid_suite_document"}
                ) from None
            temp = path.with_name(f".{path.name}.{os.urandom(8).hex()}.tmp")
            try:
                temp.write_bytes(encoded)
                ref_path(payload.suite_path, writing=True)
                if not path.is_file() or _revision(path.read_bytes(), secret) != digest:
                    raise HTTPException(409, detail={"code": "stale_suite_revision"})
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
        return {
            "suite_path": payload.suite_path,
            "suite_hash": _revision(encoded, secret),
            "tests": len(data["tests"]),
        }

    return router

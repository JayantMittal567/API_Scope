"""Bounded immutable input snapshots for mutation campaigns."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from apiscope.core.exceptions import DefinitionError, PathTraversalError
from apiscope.core.suite_loader import load_suite_from_snapshot
from apiscope.definitions.collection import TestCollection, validate_safe_path
from apiscope.definitions.data_loader import parse_data_rows_content
from apiscope.definitions.environment import Environment, parse_environment_content

MAX_INPUT_FILE_BYTES = 4 * 1024 * 1024
MAX_INPUT_TOTAL_BYTES = 16 * 1024 * 1024
MAX_INPUT_FILES = 128


@dataclass(frozen=True, repr=False)
class MutationInputs:
    collection: TestCollection = field(repr=False)
    environment: Environment | None = field(repr=False)
    data_rows: list[dict[str, Any]] | None = field(repr=False)
    manifest: dict[str, str]


def load_mutation_inputs(
    workspace: Path,
    suite_ref: str,
    env_ref: str | None,
    data_ref: str | None,
) -> MutationInputs:
    """Hash and parse the same bounded, workspace-contained file bytes."""
    root = workspace.resolve(strict=True)
    manifest: dict[str, str] = {}
    snapshots: dict[Path, bytes] = {}
    total_bytes = 0

    def read(path: Path) -> bytes:
        nonlocal total_bytes
        source = path
        resolved = source.resolve(strict=True)
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise PathTraversalError("Mutation input escapes workspace") from exc
        if not resolved.is_file():
            raise PathTraversalError("Mutation input is not a regular file")
        if resolved not in snapshots:
            if len(snapshots) >= MAX_INPUT_FILES:
                raise DefinitionError("Mutation input file count exceeds limit")
            remaining = min(MAX_INPUT_FILE_BYTES, MAX_INPUT_TOTAL_BYTES - total_bytes)
            if remaining < 0:
                raise DefinitionError("Mutation inputs exceed total-size limit")
            with resolved.open("rb") as stream:
                raw = stream.read(remaining + 1)
            if len(raw) > remaining:
                raise DefinitionError("Mutation input exceeds size limit")
            total_bytes += len(raw)
            try:
                relative = resolved.relative_to(root).as_posix()
            except ValueError as exc:
                raise PathTraversalError("Mutation input escapes workspace") from exc
            snapshots[resolved] = raw
            manifest[relative] = hashlib.sha256(raw).hexdigest()
        if source.resolve(strict=True) != resolved:
            raise PathTraversalError("Mutation input changed during snapshot")
        return snapshots[resolved]

    suite_path = validate_safe_path(root, suite_ref)
    suite_bytes = read(suite_path)

    def read_reference(path: Path) -> bytes:
        return read(path)

    collection = load_suite_from_snapshot(suite_path, root, suite_bytes, read_reference)
    loaded_environment = None
    if env_ref:
        env_path = validate_safe_path(root, env_ref)
        loaded_environment = parse_environment_content(read(env_path), env_ref)
    rows = None
    if data_ref:
        data_path = validate_safe_path(root, data_ref)
        rows = parse_data_rows_content(
            read(data_path), data_path.suffix.lower(), data_ref
        )
    return MutationInputs(collection, loaded_environment, rows, dict(manifest))

"""Safe provenance helpers for identities derived from loaded execution inputs."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from enum import Enum
from pathlib import Path
from typing import Any


def canonical_fingerprint(value: Any) -> str:
    """Return a stable digest without retaining the represented input."""

    def normalize(item: Any) -> Any:
        if dataclasses.is_dataclass(item):
            return normalize(dataclasses.asdict(item))
        if isinstance(item, Enum):
            return item.value
        if isinstance(item, Path):
            return item.as_posix()
        if isinstance(item, dict):
            return {str(key): normalize(item[key]) for key in sorted(item, key=str)}
        if isinstance(item, (list, tuple)):
            return [normalize(child) for child in item]
        if isinstance(item, (set, frozenset)):
            return sorted((normalize(child) for child in item), key=repr)
        if item is None or type(item) in (str, int, float, bool):
            return item
        return repr(item)

    encoded = json.dumps(
        normalize(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def workspace_reference(path: str | Path | None, base_dir: Path | None) -> str | None:
    """Return a path only when it resolves inside the supplied workspace."""
    if path is None or base_dir is None:
        return None
    try:
        root = Path(base_dir).resolve()
        candidate = Path(path)
        resolved = (
            candidate if candidate.is_absolute() else root / candidate
        ).resolve()
        return resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        return None

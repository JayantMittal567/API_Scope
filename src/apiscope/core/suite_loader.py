"""Safe loading of a suite definition from a trusted workspace."""

from pathlib import Path

import yaml

from apiscope.core.exceptions import DefinitionError
from apiscope.definitions.collection import (
    TestCollection,
    load_collection,
    validate_safe_path,
)
from apiscope.definitions.yaml_loader import load_test_definition


def load_suite_safely(suite_path: str, base_dir: Path) -> TestCollection:
    """Validate and load a collection or single test definition."""
    safe_path = validate_safe_path(base_dir=base_dir, ref_path=suite_path)
    if not safe_path.is_file():
        raise DefinitionError(f"Test suite file not found: '{suite_path}'")
    try:
        data = yaml.safe_load(safe_path.read_text(encoding="utf-8"))
    except Exception as err:
        raise DefinitionError(
            f"Error reading test suite '{suite_path}': {err}"
        ) from err
    if not isinstance(data, dict):
        raise DefinitionError(
            f"Test suite '{suite_path}' is not a valid dictionary mapping."
        )
    if "tests" in data:
        return load_collection(safe_path, base_dir=base_dir)
    if "request" in data:
        test_def = load_test_definition(safe_path)
        return TestCollection(
            name=test_def.name,
            module=test_def.module,
            tags=list(test_def.tags),
            tests=[test_def],
            base_dir=safe_path.parent,
            file_path=safe_path,
        )
    raise DefinitionError(
        f"Test suite '{suite_path}' must contain either 'tests' or 'request'."
    )

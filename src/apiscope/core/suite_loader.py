"""Safe loading of a suite definition from a trusted workspace."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from apiscope.core.exceptions import DefinitionError
from apiscope.definitions.collection import (
    TestCollection,
    load_collection,
    parse_collection,
    validate_safe_path,
)
from apiscope.definitions.yaml_loader import load_test_definition, parse_test_definition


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


def load_suite_from_snapshot(
    suite_path: Path,
    base_dir: Path,
    suite_bytes: bytes,
    read_referenced: Callable[[Path], bytes],
) -> TestCollection:
    """Load a suite and references from already validated immutable byte reads."""
    try:
        data: Any = yaml.safe_load(suite_bytes.decode("utf-8-sig"))
    except Exception as err:
        raise DefinitionError("Malformed YAML in test suite snapshot") from err
    if not isinstance(data, dict):
        raise DefinitionError("Test suite snapshot is not a mapping")
    if "tests" in data:
        collection = parse_collection(
            data,
            file_path=suite_path,
            base_dir=suite_path.parent,
            load_tests=False,
        )
        loaded = list(collection.tests)
        loaded_names = {test.name for test in loaded}
        for ref in collection.test_files:
            path = validate_safe_path(collection.base_dir, ref)
            try:
                test_data = yaml.safe_load(read_referenced(path).decode("utf-8-sig"))
            except Exception as err:
                raise DefinitionError("Malformed referenced test snapshot") from err
            test = parse_test_definition(test_data, file_path=path)
            if test.name not in loaded_names:
                loaded.append(test)
                loaded_names.add(test.name)
        collection.tests = loaded
        collection.test_files = []
        return collection
    if "request" in data:
        definition = parse_test_definition(data, file_path=suite_path)
        return TestCollection(
            name=definition.name,
            module=definition.module,
            tags=list(definition.tags),
            tests=[definition],
            base_dir=base_dir,
            file_path=suite_path,
        )
    raise DefinitionError("Test suite snapshot must contain tests or request")

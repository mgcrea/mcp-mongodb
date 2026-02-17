"""Query validation for read-only enforcement (MongoDB).

Provides dual-layer safety by validating filter documents and aggregation
pipelines before they reach the database. Blocks write stages ($out, $merge)
and operators that execute arbitrary JavaScript ($where, $accumulator, $function).
"""

import json
from typing import Any


class ReadOnlyViolationError(Exception):
    """Raised when a query or pipeline violates read-only constraints."""


# Aggregation pipeline stages that perform writes.
_FORBIDDEN_STAGES: set[str] = {
    "$out",
    "$merge",
}

# Query/expression operators that execute arbitrary JavaScript on the server.
_FORBIDDEN_OPERATORS: set[str] = {
    "$where",
    "$accumulator",
    "$function",
}

# Combined set for efficient lookup.
_FORBIDDEN_KEYS: set[str] = _FORBIDDEN_STAGES | _FORBIDDEN_OPERATORS


def _scan_keys(obj: Any) -> list[str]:
    """Recursively collect forbidden keys from a nested dict/list structure.

    Returns a list of forbidden keys found in the structure.
    """
    found: list[str] = []

    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in _FORBIDDEN_KEYS:
                found.append(key)
            found.extend(_scan_keys(value))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_scan_keys(item))

    return found


def validate_filter(filter_doc: dict) -> None:
    """Validate that a MongoDB filter document is safe for read-only use.

    Raises ReadOnlyViolationError if the filter contains forbidden operators.
    """
    forbidden = _scan_keys(filter_doc)
    if forbidden:
        raise ReadOnlyViolationError(
            f"Filter contains forbidden operator(s): {', '.join(sorted(set(forbidden)))}. "
            f"Only read-only queries are allowed."
        )


def validate_pipeline(pipeline: list[dict]) -> None:
    """Validate that a MongoDB aggregation pipeline is safe for read-only use.

    Checks that:
    1. Pipeline is a non-empty list of dicts
    2. No forbidden stages ($out, $merge) are present
    3. No forbidden operators ($where, $accumulator, $function) appear anywhere

    Raises ReadOnlyViolationError if the pipeline violates read-only constraints.
    """
    if not isinstance(pipeline, list):
        raise ReadOnlyViolationError("Aggregation pipeline must be a JSON array of stage objects.")

    if not pipeline:
        raise ReadOnlyViolationError("Empty aggregation pipeline is not allowed.")

    for i, stage in enumerate(pipeline):
        if not isinstance(stage, dict):
            raise ReadOnlyViolationError(f"Pipeline stage {i} must be a JSON object.")

    # Deep scan for all forbidden keys (stages + operators) anywhere in the pipeline
    forbidden = _scan_keys(pipeline)
    if forbidden:
        raise ReadOnlyViolationError(
            f"Pipeline contains forbidden operator(s): {', '.join(sorted(set(forbidden)))}. "
            f"Only read-only stages are allowed."
        )


def parse_json_filter(filter_str: str) -> dict:
    """Parse a JSON string into a filter document.

    Raises ReadOnlyViolationError if the string is not valid JSON or not a JSON object.
    """
    try:
        parsed = json.loads(filter_str)
    except json.JSONDecodeError as e:
        raise ReadOnlyViolationError(f"Invalid JSON filter: {e}") from e

    if not isinstance(parsed, dict):
        raise ReadOnlyViolationError("Filter must be a JSON object (not array or scalar).")

    return parsed


def parse_json_pipeline(pipeline_str: str) -> list[dict]:
    """Parse a JSON string into an aggregation pipeline.

    Raises ReadOnlyViolationError if the string is not valid JSON or not a JSON array.
    """
    try:
        parsed = json.loads(pipeline_str)
    except json.JSONDecodeError as e:
        raise ReadOnlyViolationError(f"Invalid JSON pipeline: {e}") from e

    if not isinstance(parsed, list):
        raise ReadOnlyViolationError("Pipeline must be a JSON array of stage objects.")

    return parsed

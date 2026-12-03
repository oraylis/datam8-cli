"""Structural quality contract. Generation targets select the execution adapter."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from datam8.errors import Datam8ValidationError

_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def _fields(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="python", exclude_unset=True)
    return value


def _is_json(value: Any) -> bool:
    if value is None or isinstance(value, (str, bool, int)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_is_json(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _is_json(item) for key, item in value.items())
    return False


def validate_quality_value(value: Any, locator: str | None = None) -> dict[str, Any]:
    """Validate raw values before model coercion, without interpreting a definition."""
    value = _fields(value)

    def reject(message: str, field: str, check_id: str | None = None) -> None:
        raise Datam8ValidationError(
            message=f"{locator or 'Quality'}: {message}",
            details={"locator": locator, "checkId": check_id, "field": field},
        )

    if not isinstance(value, Mapping) or "checks" not in value:
        reject("Quality requires a checks list", "quality")
    if set(value) - {"checks", "maxFailureRatePct"}:
        reject("Unsupported quality fields", "quality")
    if not isinstance(value["checks"], (list, tuple)):
        reject("Quality checks must be a list", "quality.checks")
    if "maxFailureRatePct" in value:
        threshold = value["maxFailureRatePct"]
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, (int, float))
            or not 0 <= threshold <= 100
        ):
            reject(
                "Failure percentage must be a finite number between 0 and 100",
                "quality.maxFailureRatePct",
            )

    seen: set[str] = set()
    allowed = {
        "id",
        "description",
        "enabled",
        "execution",
        "severity",
        "onViolation",
        "definition",
        "input",
    }
    for check in value["checks"]:
        check = _fields(check)
        if not isinstance(check, Mapping):
            reject("Each check must be an object", "quality.checks")
        check_id = check.get("id")
        if not isinstance(check_id, str) or not _IDENTIFIER.fullmatch(check_id):
            reject("Invalid check ID", "quality.checks.id")
        field = "quality.checks." + check_id

        def invalid(message: str, path: str) -> None:
            reject(message, field + "." + path if path else field, check_id)

        def nonblank(data: Mapping, key: str, path: str) -> None:
            text = data.get(key)
            if not isinstance(text, str) or not text.strip():
                invalid(f"{key} must be a nonblank string", path + "." + key)

        if check_id in seen:
            invalid(f"Duplicate quality check ID '{check_id}'", "id")
        seen.add(check_id)
        if set(check) - allowed:
            invalid("Unsupported check fields", "")
        execution = check.get("execution")
        if execution not in ("enforcement", "monitoring"):
            invalid("Execution must be enforcement or monitoring", "execution")
        if "enabled" in check and not isinstance(check["enabled"], bool):
            invalid("Enabled must be a boolean", "enabled")
        if "severity" in check and check["severity"] not in ("error", "warning", "info"):
            invalid("Severity must be error, warning or info", "severity")
        if "description" in check and not isinstance(check["description"], str):
            invalid("Description must be a string", "description")
        if "onViolation" in check and (
            execution != "enforcement"
            or check["onViolation"] not in ("quarantine", "keep", "drop", "fail")
        ):
            invalid(
                "onViolation must be quarantine, keep, drop or fail and is only allowed for enforcement",
                "onViolation",
            )

        definition = _fields(check.get("definition"))
        if not isinstance(definition, Mapping) or definition.get("type") not in ("sql", "native"):
            invalid("Definition must be a SQL or native object", "definition")
        if definition["type"] == "sql":
            if set(definition) - {"type", "expression", "dialect"}:
                invalid("Unsupported SQL definition fields", "definition")
            nonblank(definition, "expression", "definition")
            if "dialect" in definition:
                nonblank(definition, "dialect", "definition")
        else:
            if set(definition) != {"type", "format", "value"}:
                invalid("Native definitions require exactly type, format and value", "definition")
            format_ = definition["format"]
            native_value = definition["value"]
            if format_ == "json":
                if not isinstance(native_value, dict):
                    invalid("Native JSON must be an object at the root", "definition.value")
                if not _is_json(native_value):
                    invalid("Native JSON contains invalid JSON values", "definition.value")
            elif format_ in ("yaml", "text"):
                if not isinstance(native_value, str):
                    invalid("Native YAML and text must be strings", "definition.value")
            else:
                invalid("Native format must be json, yaml or text", "definition.format")

        if "input" in check:
            data = _fields(check["input"])
            if (
                execution != "monitoring"
                or not isinstance(data, Mapping)
                or data.get("type") != "sql"
            ):
                invalid("SQL input is only allowed for monitoring", "input")
            if set(data) - {"type", "query", "onEmpty"}:
                invalid("Unsupported SQL input fields", "input")
            nonblank(data, "query", "input")
            if "onEmpty" in data and data["onEmpty"] not in ("evaluate", "no_data"):
                invalid("onEmpty must be evaluate or no_data", "input.onEmpty")
    return dict(value)


def validate_quality(entity: Any, locator: str | None = None) -> None:
    quality = getattr(entity, "quality", None)
    if quality is not None:
        validate_quality_value(quality, locator or f"modelEntities/{entity.name}")


def validate_model_quality(model: Any) -> None:
    for wrapper in model.modelEntities.values():
        if not wrapper.is_deleted:
            validate_quality(wrapper.entity, str(wrapper.locator))

"""A deliberately small JSON-Schema validator with lenient coercion.

Supports the subset tools actually use: type (incl. lists), properties, required, items,
enum, additionalProperties=false, minItems/maxItems, minLength, minimum/maximum.
Coercions: numeric/bool strings, JSON strings for
objects/arrays, and a scalar where an array is expected.
"""

from __future__ import annotations

import json
import math
from itertools import chain, repeat
from typing import Any

_PY = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "object": dict,
    "array": list,
    "null": type(None),
}


def _is(value: Any, t: str) -> bool:
    if t in ("integer", "number") and isinstance(value, bool):
        return False
    if t == "integer" and isinstance(value, float):
        return value.is_integer()
    return isinstance(value, _PY.get(t, object))


def _matches(value: Any, types: str | list[str]) -> bool:
    return any(_is(value, t) for t in types) if isinstance(types, list) else _is(value, types)


def _coerce(value: Any, t: str) -> Any:
    if isinstance(value, str):
        s = value.strip()
        if t in ("integer", "number"):
            try:
                if t == "number" and any(c in s for c in ".eE"):
                    return float(s)
                return int(s)
            except ValueError:
                return value
        if t == "boolean" and s.lower() in ("true", "false"):
            return s.lower() == "true"
        if t in ("object", "array") and s[:1] in ("{", "["):
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return value
        if t == "null" and s.lower() in ("null", "none", ""):
            return None
    if t == "string" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if t == "integer" and isinstance(value, float) and value.is_integer():
        return int(value)
    if t == "array" and not isinstance(value, list) and value is not None:
        return [value]
    return value


def validate(value: Any, schema: dict, path: str = "$") -> tuple[Any, list[str]]:
    """Return (coerced_value, errors)."""
    if not schema:
        return value, []
    errors: list[str] = []
    types = schema.get("type")
    if types is not None and not _matches(value, types):
        names = types if isinstance(types, list) else [types]
        for t in names:
            coerced = _coerce(value, t)
            if _is(coerced, t):
                value = coerced
                break
        else:
            return value, [f"{path}: expected {'/'.join(names)}, got {type(value).__name__}"]

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: must be one of {schema['enum']}")

    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errors.append(f"{path}: must have at least {schema['minLength']} characters")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: must be <= {schema['maximum']}")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{path}: must have at least {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: must have at most {schema['maxItems']} items")
        if "items" in schema:
            item_schema = schema["items"]
            schemas = repeat(item_schema) if isinstance(item_schema, dict) else item_schema
            out = list(value)
            if isinstance(item_schema, (dict, list)):
                for i, (item, sub) in enumerate(zip(value, schemas, strict=False)):
                    out[i], errs = validate(item, sub, f"{path}[{i}]")
                    errors.extend(errs)
            value = out
    elif isinstance(value, dict):
        props = schema.get("properties", {})
        required = schema.get("required", [])
        out = dict(value)
        for key in required:
            if key not in out:
                errors.append(f"{path}.{key}: required")
        invalid = {}
        for key, item in value.items():
            if key not in props:
                continue
            if item is None and key not in required:
                del out[key]  # Treat explicit null for optional fields as absent.
            else:
                out[key], errs = validate(item, props[key], f"{path}.{key}")
                if errs:
                    invalid[key] = errs
        if invalid:
            # Report nested errors in schema order, even when the caller reordered the fields.
            for key in props:
                if key in invalid:
                    errors.extend(invalid[key])
        if schema.get("additionalProperties") is False:
            extra = [k for k in out if k not in props]
            if extra:
                errors.append(f"{path}: unexpected properties {extra}")
        value = out
    return value, errors


def valid_schema(schema: Any, depth: int = 0) -> bool:
    """Return True when ``schema`` is structurally valid for ``validate()``."""
    if not isinstance(schema, dict) or depth > 32:
        return False
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not names or any(not isinstance(name, str) or name not in _PY for name in names):
            return False
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        return False
    required = schema.get("required", [])
    if not isinstance(required, list) or any(not isinstance(name, str) for name in required):
        return False
    if "enum" in schema and not isinstance(schema["enum"], list):
        return False
    for key in ("minLength", "minItems", "maxItems"):
        if key in schema and (type(schema[key]) is not int or schema[key] < 0):
            return False
    for key in ("minimum", "maximum"):
        if key in schema and (type(schema[key]) not in (int, float) or not math.isfinite(schema[key])):
            return False
    items = schema.get("items", [])
    children = chain(items if isinstance(items, list) else (items,), properties.values())
    return all(valid_schema(child, depth + 1) for child in children)


INVALID_ARGUMENTS = "__invalid_json__"


def parse_tool_arguments(raw: str) -> dict:
    """Decode the JSON arguments of a tool call, which must be an object.

    Anything else (malformed JSON, ``null``, an array, a bare string) is returned under
    ``INVALID_ARGUMENTS``, so the agent loop reports it to the model instead of running the tool.
    """
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return {INVALID_ARGUMENTS: raw}
    return parsed if isinstance(parsed, dict) else {INVALID_ARGUMENTS: raw}

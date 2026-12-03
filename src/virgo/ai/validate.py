"""Validate and coerce Virgo's simple tool schemas. External tools enforce extended keywords."""

import json
import math
import operator
import re
from itertools import chain, product, repeat
from typing import Any

_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
          "object": dict, "array": list, "null": type(None)}
_BOUNDS = {"minimum": (operator.ge, ">="), "maximum": (operator.le, "<="),
           "exclusiveMinimum": (operator.gt, ">"), "exclusiveMaximum": (operator.lt, "<")}
_SIZES = {"minLength", "maxLength", "minItems", "maxItems", "minProperties"}
INVALID_ARGUMENTS = "__invalid_json__"


def parse_tool_arguments(raw: str) -> dict:
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as error:
        return {INVALID_ARGUMENTS: {"line": error.lineno, "column": error.colno}}
    except ValueError:
        return {INVALID_ARGUMENTS: None}
    return parsed if isinstance(parsed, dict) else {INVALID_ARGUMENTS: None}


def json_equal(left: Any, right: Any) -> bool:
    """JSON numbers compare by value, and booleans belong to a separate type."""
    if isinstance(left, dict):
        return (isinstance(right, dict) and left.keys() == right.keys()
                and all(json_equal(value, right[key]) for key, value in left.items()))
    if isinstance(left, list):
        return (isinstance(right, list) and len(left) == len(right)
                and all(json_equal(a, b) for a, b in zip(left, right, strict=True)))
    return isinstance(left, bool) == isinstance(right, bool) and left == right


def _matches(value, name):
    if name not in {"integer", "number"}:
        return isinstance(value, _TYPES[name])
    if isinstance(value, float):
        return value.is_integer() if name == "integer" else math.isfinite(value)
    return type(value) is int


def _coerce(value, name):
    if isinstance(value, str):
        text = value.strip()
        try:
            if name == "integer" or (name == "number" and not any(c in text for c in ".eE")):
                return int(text)
            if name == "number":
                return float(text)
            if name == "boolean" and text.lower() in {"true", "false"}:
                return text.lower() == "true"
            if name == "null" and text.lower() in {"null", "none", ""}:
                return None
            if name in {"object", "array"} and text.startswith(("{", "[")):
                return json.loads(text)
        except ValueError:
            pass
    return value


def validate(value: Any, schema: dict | bool, path: str = "$", *, _coercion: bool = True) -> tuple[Any, list[str]]:
    if isinstance(schema, bool):
        return value, [] if schema else [f"{path}: value is forbidden by the schema"]
    passes = (False, True) if _coercion else (False,)  # Prefer an exact match in any branch.
    if "anyOf" in schema:
        alternatives = []
        for coerce, branch in product(passes, schema["anyOf"]):
            candidate, errors = validate(value, branch, path, _coercion=coerce)
            if not errors:
                value = candidate
                break
            alternatives.append(errors[0])
        else:
            return value, [" or ".join(dict.fromkeys(alternatives))]

    names = schema.get("type", [])
    names = [names] if isinstance(names, str) else names
    if names:
        for coerce, name in product(passes, names):
            candidate = _coerce(value, name) if coerce else value
            if _matches(candidate, name):
                value = int(candidate) if name == "integer" else candidate
                break
        else:
            return value, [f"{path}: expected {'/'.join(names)}, got {type(value).__name__}"]

    errors = []
    if "const" in schema and not json_equal(value, schema["const"]):
        errors.append(f"{path}: must equal {schema['const']!r}")
    if "enum" in schema and not any(json_equal(value, item) for item in schema["enum"]):
        errors.append(f"{path}: must be one of {schema['enum']}")
    if isinstance(value, (str, list)):
        unit, suffix = ("characters", "Length") if isinstance(value, str) else ("items", "Items")
        for prefix, compare, label in (("min", operator.lt, "least"), ("max", operator.gt, "most")):
            limit = schema.get(prefix + suffix)
            if limit is not None and compare(len(value), limit):
                errors.append(f"{path}: must have at {label} {limit} {unit}")
    if isinstance(value, str) and "pattern" in schema and not re.compile(schema["pattern"]).search(value):
        errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
    if type(value) in (int, float):
        if isinstance(value, float) and not math.isfinite(value):
            errors.append(f"{path}: must be a finite number")
        for key, (compare, sign) in _BOUNDS.items():
            if key in schema and not compare(value, schema[key]):
                errors.append(f"{path}: must be {sign} {schema[key]}")
    if isinstance(value, list) and "items" in schema:
        items = schema["items"]
        value = value.copy()
        for i, sub in enumerate(items[:len(value)] if isinstance(items, list) else repeat(items, len(value))):
            value[i], errs = validate(value[i], sub, f"{path}[{i}]", _coercion=_coercion)
            errors.extend(errs)
    if isinstance(value, dict):
        value = value.copy()
        props, required = schema.get("properties", {}), schema.get("required", [])
        errors.extend(f"{path}.{k}: required" for k in required if k not in value)
        for key, sub in props.items():
            if key in value:
                item, errs = validate(value[key], sub, f"{path}.{key}", _coercion=_coercion)
                if errs and value[key] is None and key not in required:
                    del value[key]
                else:
                    value[key] = item
                    errors.extend(errs)
        extra = [k for k in value if k not in props]
        additional = schema.get("additionalProperties", True)
        # Only the external validator knows which patterned keys count as additional.
        if extra and not schema.get("patternProperties"):
            if additional is False:
                errors.append(f"{path}: unexpected properties {extra}; allowed properties: {list(props)}")
            elif isinstance(additional, dict):
                for k in extra:
                    value[k], errs = validate(value[k], additional, f"{path}.{k}", _coercion=_coercion)
                    errors.extend(errs)
        if len(value) < schema.get("minProperties", 0):
            errors.append(f"{path}: must contain at least {schema['minProperties']} properties")
    return value, errors


def valid_schema(schema: Any, depth: int = 0) -> bool:
    """Check the structure of the keywords used by validate()."""
    if not isinstance(schema, dict) or depth > 32:
        return isinstance(schema, bool)
    names = schema.get("type", [])
    names = names if isinstance(names, list) else [names]
    if ("type" in schema and not names) or any(not isinstance(n, str) or n not in _TYPES for n in names):
        return False
    props, required, branches = schema.get("properties", {}), schema.get("required", []), schema.get("anyOf", [])
    if not isinstance(props, dict) or not isinstance(required, list) or not all(isinstance(k, str) for k in required):
        return False
    if not isinstance(branches, list) or ("anyOf" in schema and not branches) or not isinstance(schema.get("enum", []), list):
        return False
    if any(type(schema[k]) is not int or schema[k] < 0 for k in _SIZES & schema.keys()):
        return False
    if any(not _matches(schema[k], "number") for k in _BOUNDS.keys() & schema.keys()):
        return False
    if "pattern" in schema:
        if not isinstance(schema["pattern"], str):
            return False
        try:
            re.compile(schema["pattern"])
        except (re.error, OverflowError):
            return False
    items = schema.get("items", [])
    children = chain(branches, props.values(), items if isinstance(items, list) else [items],
                     [schema.get("additionalProperties", True)])
    return all(valid_schema(child, depth + 1) for child in children)

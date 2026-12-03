"""Validate tool inputs and coerce common scalar and container placeholders.

Extended schemas also normalize declared fields before authoritative JSON Schema
2020-12 validation with a local reference registry.
"""

from __future__ import annotations

import json
import math
import re
from decimal import Decimal, InvalidOperation
from functools import lru_cache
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


@lru_cache(maxsize=256)
def _compile_pattern(pattern: str) -> re.Pattern[str]:
    # JSON Schema (ECMA-262) `$` does not match before a trailing newline.
    translated: list[str] = []
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            translated.append(pattern[i : i + 2])
            i += 2
            continue
        if ch == "[":
            in_class = True
            translated.append(ch)
        elif ch == "]" and in_class:
            in_class = False
            translated.append(ch)
        elif ch == "$" and not in_class:
            translated.append(r"\Z")
        else:
            translated.append(ch)
        i += 1
    return re.compile("".join(translated))


def _is(value: Any, t: str) -> bool:
    if t in ("integer", "number"):
        if isinstance(value, bool):
            return False
        if isinstance(value, float) and not math.isfinite(value):
            return False
        if t == "integer" and isinstance(value, float):
            return value.is_integer()
    return isinstance(value, _PY.get(t, object))


def json_equal(left: Any, right: Any) -> bool:
    """JSON numbers compare by value, and booleans belong to a separate type."""
    if isinstance(left, dict):
        return (isinstance(right, dict) and left.keys() == right.keys()
                and all(json_equal(value, right[key]) for key, value in left.items()))
    if isinstance(left, list):
        return (isinstance(right, list) and len(left) == len(right)
                and all(json_equal(a, b) for a, b in zip(left, right, strict=True)))
    return isinstance(left, bool) == isinstance(right, bool) and left == right


def _coerce(value: Any, t: str) -> Any:
    if isinstance(value, str):
        s = value.strip()
        if t in ("integer", "number"):
            try:
                if t == "number" and any(c in s for c in ".eE"):
                    parsed = float(s)
                    return parsed if math.isfinite(parsed) else value
                if t == "integer" and any(c in s for c in ".eE"):
                    parsed = Decimal(s)
                    if parsed.is_finite() and parsed.adjusted() < 4300 and parsed == parsed.to_integral_value():
                        return int(parsed)
                    return value
                return int(s)
            except (ValueError, InvalidOperation):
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
    return value


def _union_diagnostic(value, branches, path):
    """Explain a failed typed union or identify the branch selected by a required tag."""
    if not branches or not all(isinstance(branch, dict) for branch in branches):
        return None, None
    if all("type" in branch for branch in branches):
        names = dict.fromkeys(name for branch in branches for name in (
            branch["type"] if isinstance(branch["type"], list) else [branch["type"]]
        ))
        if not any(_is(value, name) for name in names):
            return f"{path}: expected {'/'.join(names)}, got {type(value).__name__}", None
    if isinstance(value, dict):
        for key in branches[0].get("required", ()):
            choices = []
            for branch in branches:
                prop = branch.get("properties", {}).get(key)
                if key not in branch.get("required", ()) or not isinstance(prop, dict):
                    break
                if "const" in prop:
                    choices.append(prop["const"])
                elif len(prop.get("enum", ())) == 1:
                    choices.append(prop["enum"][0])
                else:
                    break
            else:
                if key not in value:
                    return f"{path}.{key}: required, must be one of {choices}", None
                matches = [i for i, tag in enumerate(choices) if json_equal(value[key], tag)]
                if not matches:
                    return f"{path}.{key}: must be one of {choices}", None
                if len(matches) == 1:
                    return None, matches[0]
    return None, None


def _validate(value: Any, schema: dict, path: str, *, allow_coercion: bool) -> tuple[Any, list[str]]:
    if schema is False:
        return value, [f"{path}: value is forbidden by the schema"]
    if schema is True or not schema:
        return value, []
    errors: list[str] = []

    if "anyOf" in schema:
        branches = schema["anyOf"]
        # Exact match first, then unambiguous coercion (e.g. JSON string for an array).
        for coerce_pass in ((False, True) if allow_coercion else (False,)):
            for branch in branches:
                coerced, branch_errors = _validate(
                    value, branch, path, allow_coercion=coerce_pass
                )
                if not branch_errors:
                    value = coerced
                    break
            else:
                continue
            break
        else:
            hint, selected = _union_diagnostic(value, branches, path)
            if hint:
                return value, [hint]
            if selected is not None:
                return _validate(value, branches[selected], path, allow_coercion=allow_coercion)
            matching = [branch for branch in branches if isinstance(branch, dict)
                        and isinstance(branch.get("type"), str) and _is(value, branch["type"])]
            if matching:
                errors_by_branch = [_validate(value, branch, path, allow_coercion=allow_coercion)[1] for branch in matching]
                return value, min(errors_by_branch, key=len)
            return value, [f"{path}: value does not match any allowed schema"]

    types = schema.get("type")
    if types is not None:
        names = types if isinstance(types, list) else [types]
        match = next((name for name in names if _is(value, name)), None)
        if match is not None:
            if match == "integer" and isinstance(value, float):
                value = int(value)
        elif allow_coercion:
            for t in names:
                coerced = _coerce(value, t)
                if _is(coerced, t):
                    value = coerced
                    break
            else:
                return value, [f"{path}: expected {'/'.join(names)}, got {type(value).__name__}"]
        else:
            return value, [f"{path}: expected {'/'.join(names)}, got {type(value).__name__}"]

    if "const" in schema and not json_equal(value, schema["const"]):
        errors.append(f"{path}: must equal {schema['const']!r}")
    if "enum" in schema and not any(json_equal(value, option) for option in schema["enum"]):
        errors.append(f"{path}: must be one of {schema['enum']}")

    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errors.append(f"{path}: must have at least {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: must have at most {schema['maxLength']} characters")
        if "pattern" in schema and _compile_pattern(schema["pattern"]).search(value) is None:
            errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            errors.append(f"{path}: must be a finite number")
        else:
            if "minimum" in schema and value < schema["minimum"]:
                errors.append(f"{path}: must be >= {schema['minimum']}")
            if "maximum" in schema and value > schema["maximum"]:
                errors.append(f"{path}: must be <= {schema['maximum']}")
            if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
                errors.append(f"{path}: must be > {schema['exclusiveMinimum']}")
            if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
                errors.append(f"{path}: must be < {schema['exclusiveMaximum']}")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{path}: must have at least {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: must have at most {schema['maxItems']} items")
        if "items" in schema:
            item_schema = schema["items"]
            schemas = item_schema if isinstance(item_schema, list) else repeat(item_schema)
            out = list(value)
            for i, (item, sub) in enumerate(zip(value, schemas, strict=False)):
                out[i], errs = _validate(
                    item, sub, f"{path}[{i}]", allow_coercion=allow_coercion
                )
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
            out[key], errs = _validate(
                item, props[key], f"{path}.{key}", allow_coercion=allow_coercion
            )
            if errs:
                if item is None and key not in required:
                    del out[key]  # Tolerate a null placeholder for an optional, nonnullable field.
                else:
                    invalid[key] = errs
        if invalid:
            # Report nested errors in schema order, even when the caller reordered the fields.
            for key in props:
                if key in invalid:
                    errors.extend(invalid[key])
        if schema.get("additionalProperties") is False:
            extra = [k for k in out if k not in props]
            if extra:
                errors.append(f"{path}: unexpected properties {extra}; allowed properties: {list(props)}")
        if len(out) < schema.get("minProperties", 0):
            errors.append(f"{path}: must contain at least {schema['minProperties']} properties")
        value = out
    return value, errors


def _standard_candidate(value, validator, depth=0):
    """Normalize declared fields, then let the full validator decide the result."""
    schema = validator.schema
    if depth > 64 or not isinstance(schema, dict):
        return value

    def child(item, subschema):
        return _standard_candidate(item, validator.evolve(schema=subschema), depth + 1)

    if "$ref" in schema:
        resolved = validator._resolver.lookup(schema["$ref"])
        value = _standard_candidate(value, validator.evolve(schema=resolved.contents, _resolver=resolved.resolver),
                                    depth + 1)
    for branch in schema.get("allOf", []):
        value = child(value, branch)
    branches = schema.get("anyOf", schema.get("oneOf", []))
    # Prefer a branch which already accepts the input before trying alternative conversions.
    exact = next((b for b in branches if validator.evolve(schema=b).is_valid(value)), None)
    for branch in [exact] if exact is not None else branches:
        candidate = child(value, branch)
        if validator.evolve(schema=branch).is_valid(candidate):
            value = candidate
            break
    types = schema.get("type", [])
    types = [types] if isinstance(types, str) else types
    if "integer" in types and isinstance(value, float) and value.is_integer():
        value = int(value)
    if types and not any(_is(value, t) for t in types):
        for t in types:
            candidate = _coerce(value, t)
            if _is(candidate, t):
                value = candidate
                break
    if isinstance(value, dict):
        out = dict(value)
        for key, item in value.items():
            prop = schema.get("properties", {}).get(key)
            if prop is None:
                patterns = [sub for pattern, sub in schema.get("patternProperties", {}).items()
                            if _compile_pattern(pattern).search(key)]
                for sub in patterns or [schema.get("additionalProperties", True)]:
                    out[key] = child(out[key], sub)
                continue
            if item is None and key not in schema.get("required", ()) and not validator.evolve(schema=prop).is_valid(None):
                del out[key]
            else:
                out[key] = child(item, prop)
        return out
    if isinstance(value, list):
        prefix = schema.get("prefixItems", [])
        return [child(item, prefix[i] if i < len(prefix) else schema.get("items", True)) for i, item in enumerate(value)]
    return value


def validate(value: Any, schema: dict, path: str = "$") -> tuple[Any, list[str]]:
    """Return (coerced_value, errors)."""
    if _needs_standard_validator(schema):
        from jsonschema.exceptions import best_match
        from referencing.exceptions import Unresolvable

        try:
            validator = _standard_validator(json.dumps(schema))
            candidate = _standard_candidate(value, validator)
            errors = []
            for error in validator.iter_errors(candidate):
                if error.validator == "anyOf":
                    hint, selected = _union_diagnostic(error.instance, error.validator_value, error.json_path)
                    if hint:
                        errors.append(hint)
                        continue
                    if selected is not None:
                        error = best_match([child for child in error.context if child.schema_path[0] == selected])
                detail = best_match([error]) if error.context else error
                errors.append(f"{detail.json_path}: {detail.message}")
            if errors and validator.is_valid(value):
                return value, []
            return candidate, errors
        except (Unresolvable, RecursionError) as error:
            return value, [f"{path}: cannot resolve schema: {error}"]
    return _validate(value, schema, path, allow_coercion=True)


_SIMPLE_KEYS = frozenset(("type", "anyOf", "properties", "required", "items", "enum", "const", "additionalProperties",
                          "minItems", "maxItems", "minProperties", "minLength", "maxLength", "pattern", "minimum",
                          "maximum", "exclusiveMinimum", "exclusiveMaximum", "description", "title", "default",
                          "examples", "$comment"))


def _needs_standard_validator(schema):
    if not isinstance(schema, dict):
        return False
    if schema.keys() - _SIMPLE_KEYS or isinstance(schema.get("additionalProperties"), dict):
        return True
    items = schema.get("items", ())
    children = chain(schema.get("properties", {}).values(), schema.get("anyOf", ()),
                     items if isinstance(items, (tuple, list)) else (items,))
    return any(_needs_standard_validator(child) for child in children)


@lru_cache(maxsize=128)
def _standard_validator(encoded):
    from jsonschema import Draft202012Validator
    from referencing import Registry

    schema = json.loads(encoded)
    Draft202012Validator.check_schema(schema)
    # An empty registry supports local references and never fetches external resources.
    return Draft202012Validator(schema, registry=Registry())


def valid_schema(schema: Any, depth: int = 0) -> bool:
    """Return True when ``schema`` is structurally valid for ``validate()``."""
    if isinstance(schema, bool):
        return True
    if not isinstance(schema, dict) or depth > 32:
        return False
    if schema.keys() - _SIMPLE_KEYS or isinstance(schema.get("additionalProperties"), dict):
        from jsonschema.exceptions import SchemaError

        try:
            _standard_validator(json.dumps(schema))
        except (SchemaError, ValueError, RecursionError):
            return False
        return True
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not names or any(not isinstance(name, str) or name not in _PY for name in names):
            return False
    if "anyOf" in schema:
        branches = schema["anyOf"]
        if not isinstance(branches, list) or not branches or not all(valid_schema(b, depth + 1) for b in branches):
            return False
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        return False
    required = schema.get("required", [])
    if not isinstance(required, list) or any(not isinstance(name, str) for name in required):
        return False
    if "enum" in schema and not isinstance(schema["enum"], list):
        return False
    if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool):
        return False
    for key in ("minLength", "maxLength", "minItems", "maxItems", "minProperties"):
        if key in schema and (type(schema[key]) is not int or schema[key] < 0):
            return False
    if "pattern" in schema:
        if not isinstance(schema["pattern"], str):
            return False
        try:
            _compile_pattern(schema["pattern"])
        except re.error:
            return False
    for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        if key in schema and (type(schema[key]) not in (int, float) or not math.isfinite(schema[key])):
            return False
    items = schema.get("items", [])
    children = chain(items if isinstance(items, list) else (items,), properties.values())
    return all(valid_schema(child, depth + 1) for child in children)


INVALID_ARGUMENTS = "__invalid_json__"


def parse_tool_arguments(raw: str) -> dict:
    """Decode the JSON arguments of a tool call, which must be an object.

    Mark invalid input for preflight. Keep decoder coordinates without copying
    the model's raw arguments into the assistant message or the next request.
    """
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as error:
        return {INVALID_ARGUMENTS: {"line": error.lineno, "column": error.colno}}
    except ValueError:
        return {INVALID_ARGUMENTS: None}
    return parsed if isinstance(parsed, dict) else {INVALID_ARGUMENTS: None}

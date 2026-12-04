"""Tool argument parsing and schema coercion."""

from __future__ import annotations

import pytest

from virgo.ai.validate import (
    INVALID_ARGUMENTS,
    parse_tool_arguments,
    valid_schema,
    validate,
)


def test_validate_coercions():
    schema = {
        "type": "object",
        "properties": {
            "n": {"type": "integer"},
            "flag": {"type": "boolean"},
            "items": {"type": "array", "items": {"type": "string"}},
            "obj": {"type": "object", "properties": {"k": {"type": "string"}}, "required": ["k"]},
        },
        "required": ["n"],
    }
    v, errs = validate({"n": "4", "flag": "true", "items": '["one"]', "obj": '{"k": "v"}'}, schema)
    assert errs == [] and v == {"n": 4, "flag": True, "items": ["one"], "obj": {"k": "v"}}
    assert validate({"n": "4", "items": "one"}, schema)[1]
    _, errs = validate({"obj": {}}, schema)
    assert errs == ["$.n: required", "$.obj.k: required"]
    value, errs = validate({"obj": {}, "items": None, "n": "four"}, schema)
    assert value == {"obj": {}, "n": "four"}
    assert errs == ["$.n: expected integer, got str", "$.obj.k: required"]


def test_tool_arguments_must_be_a_json_object():
    assert parse_tool_arguments('{"path": "a"}') == {"path": "a"}
    assert parse_tool_arguments("") == parse_tool_arguments("  ") == {}
    for raw in ("null", '"src"', "[1, 2]", "3"):
        assert parse_tool_arguments(raw) == {INVALID_ARGUMENTS: None}
    assert parse_tool_arguments('{"path": ') == {INVALID_ARGUMENTS: {"line": 1, "column": 10}}


def test_valid_schema_and_tuple_items():
    tuple_schema = {
        "type": "object",
        "properties": {
            "pair": {"type": "array", "items": [{"type": "string"}, {"type": "integer"}]},
        },
        "required": ["pair"],
    }
    assert valid_schema(tuple_schema)
    val, errs = validate({"pair": ["age", "42"]}, tuple_schema)
    assert errs == [] and val == {"pair": ["age", 42]}
    assert not valid_schema({"type": "object", "properties": {"x": {"type": 42}}})
    assert not valid_schema({"type": "object", "properties": {"x": {"type": "string", "minLength": "1"}}})


def test_validate_enforces_anyof_bounds_length_pattern_and_finite_numbers():
    schema = {
        "type": "object",
        "properties": {
            "id": {
                "anyOf": [
                    {"type": "string", "minLength": 1},
                    {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1, "maxItems": 2},
                ]
            },
            "timeout": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 10},
            "line": {"type": "string", "maxLength": 4},
            "step": {"type": "string", "pattern": r"^Step[A-Z]+$"},
        },
        "additionalProperties": False,
    }
    assert valid_schema(schema)
    assert not valid_schema({"anyOf": "bad"})
    assert not valid_schema({"type": "string", "maxLength": -1})
    assert not valid_schema({"type": "number", "exclusiveMinimum": float("inf")})
    assert not valid_schema({"type": "string", "pattern": "["})

    val, errs = validate({"id": "job_1", "timeout": 1.5, "line": "abcd", "step": "StepAA"}, schema)
    assert errs == [] and val == {"id": "job_1", "timeout": 1.5, "line": "abcd", "step": "StepAA"}
    val, errs = validate({"id": ["j1", "j2"]}, schema)
    assert errs == [] and val == {"id": ["j1", "j2"]}

    for bad_id in ({"a": 1}, [], ["a", "b", "c"], [""], 123):
        _, errs = validate({"id": bad_id}, schema)
        assert errs, f"expected error for id={bad_id!r}"

    for bad_timeout in (0, -5, 10, 12, float("inf"), float("nan"), "1e999"):
        _, errs = validate({"timeout": bad_timeout}, schema)
        assert errs, f"expected error for timeout={bad_timeout!r}"

    _, errs = validate({"line": "abcde"}, schema)
    assert errs
    assert not validate({"step": "StepA\n"}, schema)[1]  # Python regex end anchor.
    for bad_step in ("Step1", "stepA"):
        _, errs = validate({"step": bad_step}, schema)
        assert errs, f"expected error for step={bad_step!r}"


def test_integer_schema_produces_python_int():
    for schema in ({"type": "integer"}, {"type": ["integer", "null"]}, {"anyOf": [{"type": "integer"}]}):
        result, errors = validate(1.0, schema)
        assert not errors and type(result) is int and result == 1
        for invalid in (True, 1.5):
            assert validate(invalid, schema)[1]
    result, errors = validate(1.5, {"type": "number"})
    assert not errors and type(result) is float and result == 1.5


def test_enum_distinguishes_json_booleans_and_numbers():
    for boolean, number in ((False, 0), (True, 1)):
        assert validate(boolean, {"enum": [number]})[1]
        assert validate(number, {"enum": [boolean]})[1]
        assert validate(boolean, {"enum": [boolean]}) == (boolean, [])
        assert validate(float(number), {"enum": [number]}) == (float(number), [])
        assert validate({"n": [boolean]}, {"enum": [{"n": [number]}]})[1]


def test_explicit_nullable_optional_property_is_retained():
    for prop in ({"type": ["string", "null"]}, {"anyOf": [{"type": "string"}, {"type": "null"}]}):
        schema = {"type": "object", "properties": {"optional": prop}}
        assert validate({"optional": None}, schema) == ({"optional": None}, [])
        assert validate({}, schema) == ({}, [])
    nonnullable = {"anyOf": [{"anyOf": [{"type": "string"}]}, {"type": "integer"}]}
    assert validate({"optional": None}, {"properties": {"optional": nonnullable}}) == ({}, [])


def test_extended_keywords_pass_through_and_boolean_items_still_apply():
    schema = {"type": "object", "$defs": {"name": {"type": "string", "minLength": 1}}, "properties": {
        "tag": {"allOf": [{"$ref": "#/$defs/name"}, {"oneOf": [{"const": "a"}, {"const": "b"}]}]},
        "empty": {"type": "array", "items": False},
    }, "minProperties": 1}
    assert valid_schema(schema)
    assert validate({"tag": "a", "empty": []}, schema)[1] == []
    assert validate({"tag": "outside"}, schema) == ({"tag": "outside"}, [])
    for invalid in ({}, {"empty": [1]}):
        assert validate(invalid, schema)[1]
    assert validate([1], {"items": True}) == ([1], [])
    assert validate([1], {"items": False})[1]
    assert validate("x", {"$ref": "https://example.invalid/unavailable"}) == ("x", [])


def test_extended_schemas_still_coerce_declared_fields():
    schema = {"type": "object", "patternProperties": {"^x": {"type": "string"}},
              "properties": {"count": {"type": "integer", "maximum": 10}, "note": {"type": "string"}},
              "required": ["count"], "additionalProperties": False}
    assert valid_schema(schema)
    assert validate({"count": "10", "x1": 2, "note": None}, schema) == ({"count": 10, "x1": 2}, [])
    assert validate({"count": "11"}, schema)[1]
    assert validate({"count": "1e1"}, schema)[1]


def test_union_errors_identify_the_wrong_field_or_size():
    schema = {"anyOf": [{"type": "string"}, {"type": "object", "required": ["name"]}]}
    assert "name" in str(validate({}, schema)[1])
    assert "at least" in str(validate([], {"anyOf": [{"type": "string"}, {"type": "array", "minItems": 1}]})[1])


def test_extended_union_preserves_the_ambiguity_rules_of_the_simple_union():
    union = {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]}
    for schema in (union, {"$schema": "https://json-schema.org/draft/2020-12/schema", **union}):
        assert validate(123, schema)[1]
        assert validate(["123"], schema) == (["123"], [])


def test_draft_object_normalizes_integer_maps_and_keeps_valid_union_values():
    schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
              "properties": {"counts": {"type": "object", "additionalProperties": {"type": "integer"}},
                             "value": {"anyOf": [{"type": "integer"}, {"type": "string"}]}},
              "required": ["counts", "value"]}
    result, errors = validate({"counts": {"a": "5", "b": 6.0}, "value": "7"}, schema)
    assert not errors and result == {"counts": {"a": 5, "b": 6}, "value": "7"}
    assert type(result["counts"]["b"]) is int


def test_extended_union_reports_the_invalid_array_item():
    schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "anyOf": [
        {"type": "string"}, {"type": "array", "items": {"type": "string", "minLength": 1}},
    ]}
    _, errors = validate([""], schema)
    assert any("$[0]" in error and "at least 1" in error for error in errors)


@pytest.mark.parametrize("draft", [{}, {"$schema": "https://json-schema.org/draft/2020-12/schema"}])
def test_union_error_lists_expected_types(draft):
    union = {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]}
    _, errors = validate({"id": 12}, {**draft, "properties": {"id": union}})
    assert len(errors) == 1 and all(term in errors[0] for term in ("$.id", "string", "array"))


@pytest.mark.parametrize("draft", [{}, {"$schema": "https://json-schema.org/draft/2020-12/schema"}])
def test_anyof_rejects_missing_required_fields(draft):
    operations = [{"type": "object", "properties": {"op": {"enum": [op]}}, "required": ["op", *required]}
                  for op, required in (("edit", []), ("create", []), ("move", ["destination"]), ("delete", []))]
    schema = {**draft, "properties": {"changes": {"type": "array", "items": {"anyOf": operations}}}}

    _, errors = validate({"changes": [{"path": "sample.txt", "destination": "new.txt"}]},
                         schema)
    assert errors and "$.changes[0].op: required" in errors[0]
    _, errors = validate({"changes": [{"op": "move", "path": "sample.txt"}]}, schema)
    assert len(errors) == 1 and "destination" in errors[0] and "required" in errors[0]

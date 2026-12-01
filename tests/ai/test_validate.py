"""Tool argument parsing and schema coercion."""

from __future__ import annotations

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
    v, errs = validate({"n": "4", "flag": "true", "items": "one", "obj": '{"k": "v"}'}, schema)
    assert errs == [] and v == {"n": 4, "flag": True, "items": ["one"], "obj": {"k": "v"}}
    _, errs = validate({"obj": {}}, schema)
    assert errs == ["$.n: required", "$.obj.k: required"]
    value, errs = validate({"obj": {}, "items": None, "n": "four"}, schema)
    assert value == {"obj": {}, "n": "four"}
    assert errs == ["$.n: expected integer, got str", "$.obj.k: required"]


def test_tool_arguments_must_be_a_json_object():
    assert parse_tool_arguments('{"path": "a"}') == {"path": "a"}
    assert parse_tool_arguments("") == parse_tool_arguments("  ") == {}
    for raw in ("null", '"src"', "[1, 2]", "3", '{"path": '):
        assert parse_tool_arguments(raw) == {INVALID_ARGUMENTS: raw}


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
    for bad_step in ("Step1", "StepA\n", "stepA"):
        _, errs = validate({"step": bad_step}, schema)
        assert errs, f"expected error for step={bad_step!r}"

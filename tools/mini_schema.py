"""Minimal Draft 2020-12 validator used when `jsonschema` is unavailable.

The receiver package must run on a clean Windows machine with only Python and
Git. It therefore ships this fallback for the two local v0 schemas. It covers
the keywords those schemas use; it is not a general-purpose validator.

`jsonschema` remains the preferred validator. This module only prevents a
missing optional package from blocking a takeover.
"""
from __future__ import annotations

import re
from datetime import datetime


class SchemaValidationError(ValueError):
    """A document does not satisfy the schema."""


_DATE_TIME = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$"
)
_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "null": type(None),
}


def _type_ok(value, expected: str) -> bool:
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    target = _TYPES.get(expected)
    return target is not None and isinstance(value, target)


def _resolve_ref(root: dict, ref: str) -> dict:
    if not ref.startswith("#/"):
        raise SchemaValidationError(f"不支持的 $ref: {ref}")
    node = root
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        node = node[part]
    return node


def _fail(path: str, message: str) -> None:
    raise SchemaValidationError(f"{path or '$'}: {message}")


def _validate(value, schema, root: dict, path: str) -> None:
    if schema is True or schema == {}:
        return
    if schema is False:
        _fail(path, "不允许任何值")

    if "$ref" in schema:
        _validate(value, _resolve_ref(root, schema["$ref"]), root, path)

    if "allOf" in schema:
        for sub in schema["allOf"]:
            _validate(value, sub, root, path)

    if "oneOf" in schema:
        matches = 0
        first_error = None
        for sub in schema["oneOf"]:
            try:
                _validate(value, sub, root, path)
                matches += 1
            except SchemaValidationError as exc:
                if first_error is None:
                    first_error = exc
        if matches != 1:
            _fail(path, f"oneOf 需要恰好 1 个分支匹配，实际 {matches}；首个错误：{first_error}")

    if "if" in schema:
        try:
            _validate(value, schema["if"], root, path)
            matched = True
        except SchemaValidationError:
            matched = False
        if matched and "then" in schema:
            _validate(value, schema["then"], root, path)
        if not matched and "else" in schema:
            _validate(value, schema["else"], root, path)

    if "const" in schema and value != schema["const"]:
        _fail(path, f"必须等于 {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        _fail(path, f"必须是 {schema['enum']!r} 之一")

    expected = schema.get("type")
    if expected is not None:
        candidates = expected if isinstance(expected, list) else [expected]
        if not any(_type_ok(value, name) for name in candidates):
            _fail(path, f"类型应为 {expected}，实际 {type(value).__name__}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            _fail(path, f"长度小于 {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            _fail(path, f"长度大于 {schema['maxLength']}")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            _fail(path, f"不匹配 {schema['pattern']!r}")
        if schema.get("format") == "date-time":
            if _DATE_TIME.match(value) is None:
                _fail(path, "不是合法的 date-time")
            else:
                try:
                    datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    _fail(path, "不是可解析的 date-time")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            _fail(path, f"小于最小值 {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            _fail(path, f"大于最大值 {schema['maximum']}")

    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                _fail(path, f"缺少必填字段 {key!r}")
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            child = f"{path}.{key}" if path else key
            if key in properties:
                _validate(item, properties[key], root, child)
            elif additional is False:
                _fail(path, f"不允许额外字段 {key!r}")
            elif isinstance(additional, dict):
                _validate(item, additional, root, child)

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            _fail(path, f"条目数小于 {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            _fail(path, f"条目数大于 {schema['maxItems']}")
        if "items" in schema:
            for index, item in enumerate(value):
                _validate(item, schema["items"], root, f"{path}[{index}]")


def validate(instance, schema: dict) -> None:
    """Raise SchemaValidationError when `instance` does not satisfy `schema`."""
    _validate(instance, schema, schema, "")

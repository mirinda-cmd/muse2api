"""Small JSON Schema check for replies that must match a schema. No dependencies.

Covers what OpenAI/Pydantic/Gemini clients send: types, enum/const, objects, arrays, string and
number limits, allOf/anyOf/oneOf/not, and local $ref/$defs. Unknown keywords are ignored.

Started from HadesDev99/muse2api's schema_validator.py (MIT); $ref, pattern and Gemini's
upper-case type names are additions.
"""
from __future__ import annotations

import re
from typing import Any

_MAX_DEPTH = 48
_TYPES = {
    "null": lambda v: v is None,
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: (isinstance(v, int) and not isinstance(v, bool))
    or (isinstance(v, float) and v.is_integer()),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "string": lambda v: isinstance(v, str),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def _same(a: Any, b: Any) -> bool:
    return a == b and isinstance(a, bool) == isinstance(b, bool)


def _resolve(ref: str, root: Any) -> Any:
    if not ref.startswith("#"):
        return None                     # remote references are never fetched
    node = root
    for part in ref[1:].strip("/").split("/") if ref != "#" else ():
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _limit(schema: dict, key: str, kind=(int, float)):
    value = schema.get(key)
    return value if isinstance(value, kind) and not isinstance(value, bool) else None


def _check(value: Any, schema: Any, path: str, errors: list[str], root: Any, depth: int) -> None:
    if schema is False:
        errors.append(f"{path}: no value is allowed here")
        return
    if not isinstance(schema, dict):
        return
    if depth > _MAX_DEPTH:
        errors.append(f"{path}: schema nesting is too deep")
        return

    def sub(val, sch, where=path) -> list[str]:
        found: list[str] = []
        _check(val, sch, where, found, root, depth + 1)
        return found

    if isinstance(schema.get("$ref"), str):
        errors += sub(value, _resolve(schema["$ref"], root))
    if value is None and schema.get("nullable") is True:
        return
    if "const" in schema and not _same(value, schema["const"]):
        errors.append(f"{path}: expected constant {schema['const']!r}")
        return
    if isinstance(schema.get("enum"), list) and not any(_same(value, x) for x in schema["enum"]):
        errors.append(f"{path}: {value!r} is not one of {schema['enum']!r}")
        return

    for part in schema.get("allOf") if isinstance(schema.get("allOf"), list) else ():
        errors += sub(value, part)
    if isinstance(schema.get("not"), dict) and not sub(value, schema["not"]):
        errors.append(f"{path}: value matches a forbidden schema")
    for key in ("anyOf", "oneOf"):
        options = schema.get(key)
        if isinstance(options, list) and options:
            results = [sub(value, option) for option in options]
            hits = sum(not r for r in results)
            if hits == 0:
                errors.append(f"{path}: matches no {key} option ({'; '.join(r[0] for r in results[:3])})")
                return
            if key == "oneOf" and hits != 1:
                errors.append(f"{path}: matches {hits} oneOf options, expected exactly 1")

    wanted = schema.get("type")
    names = [t.lower() for t in (wanted if isinstance(wanted, list) else [wanted]) if isinstance(t, str)]
    if names and not any(_TYPES.get(name, lambda _: True)(value) for name in names):
        errors.append(f"{path}: expected {' or '.join(names)}, got {type(value).__name__}")
        return

    if isinstance(value, str):
        low, high = _limit(schema, "minLength", int), _limit(schema, "maxLength", int)
        if low is not None and len(value) < low:
            errors.append(f"{path}: shorter than {low} characters")
        if high is not None and len(value) > high:
            errors.append(f"{path}: longer than {high} characters")
        if isinstance(schema.get("pattern"), str) and len(value) <= 10_000:
            try:
                if not re.search(schema["pattern"], value):
                    errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
            except re.error:
                pass                    # ECMA-only syntax
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        for key, bad in (("minimum", lambda v, n: v < n), ("maximum", lambda v, n: v > n),
                         ("exclusiveMinimum", lambda v, n: v <= n), ("exclusiveMaximum", lambda v, n: v >= n)):
            bound = _limit(schema, key)
            if bound is not None and bad(value, bound):
                errors.append(f"{path}: {value} violates {key} {bound}")
    elif isinstance(value, list):
        low, high = _limit(schema, "minItems", int), _limit(schema, "maxItems", int)
        if low is not None and len(value) < low:
            errors.append(f"{path}: has {len(value)} items, needs at least {low}")
        if high is not None and len(value) > high:
            errors.append(f"{path}: has {len(value)} items, allows at most {high}")
        if isinstance(schema.get("items"), (dict, bool)):
            for i, item in enumerate(value):
                errors += sub(item, schema["items"], f"{path}[{i}]")
    elif isinstance(value, dict):
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for key in schema.get("required") if isinstance(schema.get("required"), list) else ():
            if key not in value:
                errors.append(f"{path}: missing required property {key!r}")
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in props:
                errors += sub(item, props[key], f"{path}.{key}")
            elif extra is False:
                errors.append(f"{path}: unexpected property {key!r}")
            elif isinstance(extra, dict):
                errors += sub(item, extra, f"{path}.{key}")


def validate(value: Any, schema: Any) -> list[str]:
    """Every mismatch found, empty when the value fits."""
    errors: list[str] = []
    _check(value, schema, "$", errors, schema, 0)
    return errors

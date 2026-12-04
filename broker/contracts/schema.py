"""A strict validator for the small JSON-schema subset contracts use.

Supported keywords: ``type`` (object, array, string, boolean, integer,
number), ``properties``, ``required``, ``additionalProperties`` (only
``False``), ``items``, ``maxItems``, ``minLength``, ``maxLength`` and
``format: date-time``. Any other keyword in a schema is a programming error.
Written by hand rather than adding ``jsonschema``: the subset is tiny, and
unknown keywords failing loudly keeps the contracts honest.
"""
from datetime import datetime

KEYWORDS = frozenset({"type", "properties", "required", "additionalProperties", "items", "maxItems",
                      "minLength", "maxLength", "format"})


class SchemaError(ValueError):
    pass


def _type_ok(kind, value):
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        return isinstance(value, list)
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    raise SchemaError(f"unsupported type {kind!r}")


def _date_time(value):
    if "T" not in value:
        return False
    try:
        datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    except ValueError:
        return False
    return True


def validate(schema, value, path="$"):
    """Raise :class:`SchemaError` naming the first place ``value`` breaks ``schema``."""
    unknown = set(schema) - KEYWORDS
    if unknown:
        raise SchemaError(f"schema uses unsupported keywords {sorted(unknown)}")
    kind = schema.get("type")
    if kind and not _type_ok(kind, value):
        raise SchemaError(f"{path} must be of type {kind}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise SchemaError(f"{path} is shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise SchemaError(f"{path} is longer than {schema['maxLength']} characters")
        if schema.get("format") == "date-time" and not _date_time(value):
            raise SchemaError(f"{path} must be an ISO 8601 date-time")
    if isinstance(value, list):
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise SchemaError(f"{path} has more than {schema['maxItems']} items")
        if "items" in schema:
            for i, item in enumerate(value):
                validate(schema["items"], item, f"{path}[{i}]")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", ()):
            if key not in value:
                raise SchemaError(f"{path}.{key} is missing")
        if schema.get("additionalProperties", True) is False:
            extra = sorted(str(k) for k in value if k not in props)
            if extra:
                raise SchemaError(f"{path} has unknown field{'s' if len(extra) > 1 else ''} "
                                  f"{', '.join(extra[:5])}")
        for key, sub in props.items():
            if key in value:
                validate(sub, value[key], f"{path}.{key}")

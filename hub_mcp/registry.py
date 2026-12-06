"""The MCP tool registry: name -> Tool(scope, schema, annotations, handler)."""
from dataclasses import dataclass, field

MAX_RESULT = 64 * 1024


class ToolError(Exception):
    """A tool-level failure the model can react to (``isError: true``)."""


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    scope: str
    handler: object
    input_schema: dict = field(default_factory=lambda: {"type": "object", "properties": {},
                                                        "additionalProperties": False})
    read_only: bool = True
    destructive: bool = False
    idempotent: bool = True
    max_bytes: int = MAX_RESULT

    def describe(self):
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.read_only,
                "destructiveHint": self.destructive,
                "idempotentHint": self.idempotent,
                "openWorldHint": False,
            },
        }


_tools = {}


def register(tool):
    if tool.name in _tools:
        raise ValueError(f"duplicate MCP tool {tool.name}")
    _tools[tool.name] = tool
    return tool


def _load():
    from .toolsets import egress, occupancy, support  # noqa: F401  (registers on import)


def all():  # noqa: A001 - registry.all() reads well at call sites
    _load()
    return list(_tools.values())


def get(name):
    _load()
    return _tools.get(name)


def allowed(scopes):
    return [t for t in all() if t.scope in scopes]


# --- argument validation (the subset of JSON Schema our tools use) ---------------------

_TYPES = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


def validate(schema, args):
    """``args`` with defaults filled in; raises ToolError naming the first problem."""
    if not isinstance(args, dict):
        raise ToolError("arguments must be an object")
    props = schema.get("properties", {})
    for name in schema.get("required", ()):
        if name not in args:
            raise ToolError(f"missing required argument {name!r}")
    if schema.get("additionalProperties") is False:
        extra = sorted(set(args) - set(props))
        if extra:
            raise ToolError(f"unknown argument(s): {', '.join(extra)}")
    out = {}
    for name, spec in props.items():
        if name not in args:
            if "default" in spec:
                out[name] = spec["default"]
            continue
        value = args[name]
        kind = spec.get("type")
        if kind and (not isinstance(value, _TYPES[kind]) or (kind != "boolean" and isinstance(value, bool))):
            raise ToolError(f"{name} must be {'an' if kind[0] in 'aeiou' else 'a'} {kind}")
        if "enum" in spec and value not in spec["enum"]:
            raise ToolError(f"{name} must be one of: {', '.join(map(str, spec['enum']))}")
        if "minimum" in spec and value < spec["minimum"]:
            raise ToolError(f"{name} must be at least {spec['minimum']}")
        if "maximum" in spec and value > spec["maximum"]:
            raise ToolError(f"{name} must be at most {spec['maximum']}")
        if "maxLength" in spec and len(value) > spec["maxLength"]:
            raise ToolError(f"{name} is longer than {spec['maxLength']} characters")
        if "minLength" in spec and len(value) < spec["minLength"]:
            raise ToolError(f"{name} is shorter than {spec['minLength']} characters")
        out[name] = value
    return out

"""Agent tools: gotham's tool type and the schema providers are sent (C8e).

``Tool`` replaces LangChain's ``@tool`` / ``StructuredTool``. It keeps their
observable behaviour (D-58), recorded over every tool the test suite builds:

- **Description:** the ``description`` given, else the function's docstring
  dedented; stripped either way. No docstring and no description: error.
- **Arguments:** a pydantic model built from the signature, named after the
  tool (that name heads validation errors, which the model sees as
  ``Tool error: ...``). Extra keys are ignored; only the keys provided are
  passed on, validated and coerced; a tool without arguments is called
  without validation; a string input goes to the first argument.
- **Schema:** ``openai_schema()`` is the OpenAI-format function the
  providers receive: the model's JSON schema without titles; when the
  description is empty, the function's cleaned docstring stands in.
- **Structured arguments (HAR-15b, D-92):** ``JsonArray`` / ``JsonObject``
  annotate a list of objects / an object. The schema says so, a JSON string
  (what the models sent before) is still parsed, and anything else is a
  validation error the model sees before the tool runs.
"""

from __future__ import annotations

import inspect
import json
import textwrap
from typing import Annotated, Any, Callable, Optional, get_type_hints

from pydantic import BaseModel, BeforeValidator, ConfigDict, create_model
from pydantic.fields import FieldInfo

_SKIPPED_PARAMS = ("run_manager", "callbacks")


def loads_if_str(value: Any) -> Any:
    """Parse *value* when it is a JSON string; anything else is returned as is."""
    if isinstance(value, str):
        return json.loads(value)
    return value


def _json_value(value: Any) -> Any:
    try:
        return loads_if_str(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc


#: A list of JSON objects (HAR-15b).
JsonArray = Annotated[list[dict[str, Any]], BeforeValidator(_json_value)]
#: One JSON object (HAR-15b).
JsonObject = Annotated[dict[str, Any], BeforeValidator(_json_value)]


def _args_model(model_name: str, func: Callable[..., Any]) -> type[BaseModel]:
    hints = get_type_hints(func, include_extras=True)
    fields: dict[str, Any] = {}
    for param in inspect.signature(func).parameters.values():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        if param.name in _SKIPPED_PARAMS:
            continue
        annotation = hints.get(param.name, Any)
        if isinstance(param.default, FieldInfo):
            fields[param.name] = (annotation, param.default)
        else:
            default = ... if param.default is param.empty else param.default
            fields[param.name] = (
                annotation,
                FieldInfo(default=default, description=None),
            )
    model = create_model(  # type: ignore[call-overload]
        model_name, **fields, __config__=ConfigDict(arbitrary_types_allowed=True)
    )
    model.__doc__ = textwrap.dedent(inspect.getdoc(func) or "")
    return model


def _without_titles(schema: dict[str, Any], parent: str = "") -> dict[str, Any]:
    """Drop ``title`` keys, except a property that is itself named ``title``."""
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "title":
            if isinstance(value, dict) and parent == "properties":
                out[key] = _without_titles(value, key)
            continue
        out[key] = _without_titles(value, key) if isinstance(value, dict) else value
    return out


class Tool:
    """A function the agent can call: ``name``, ``description``, ``invoke(args)``."""

    def __init__(
        self,
        func: Callable[..., Any],
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> None:
        self.func = func
        self.name: str = name or func.__name__
        self.args_schema = _args_model(self.name, func)
        if description is None:
            doc = func.__doc__ or self.args_schema.__doc__ or None
            if doc is None:
                raise ValueError(
                    "Function must have a docstring if description not provided."
                )
            description = textwrap.dedent(doc).strip()
        self.description: Optional[str] = description.strip()
        self.metadata: Optional[dict[str, Any]] = None  # e.g. its permission

    @classmethod
    def from_function(
        cls,
        func: Callable[..., Any],
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> "Tool":
        return cls(func, name=name, description=description)

    @property
    def args(self) -> dict[str, Any]:
        return self.args_schema.model_json_schema().get("properties", {})

    def __repr__(self) -> str:
        return f"Tool(name={self.name!r})"

    def validate(self, tool_input: Any) -> Any:
        """Validate *tool_input*; return what the function is called with."""
        fields = self.args_schema.model_fields
        if isinstance(tool_input, str):
            self.args_schema.model_validate({next(iter(fields)): tool_input})
            return tool_input
        result = self.args_schema.model_validate(tool_input)
        return {
            key: getattr(result, key)
            for key in result.model_dump()
            if key in tool_input or fields[key].default_factory is not None
        }

    def invoke(self, tool_input: Any, config: Any = None) -> Any:
        """Run the tool; validation errors and the function's errors propagate."""
        if not self.args_schema.model_fields:
            return self.func()
        validated = self.validate(tool_input)
        if isinstance(validated, str):
            return self.func(validated)
        return self.func(**validated)

    def openai_schema(self) -> dict[str, Any]:
        """The tool as an OpenAI-format function (what the providers receive)."""
        schema = self.args_schema.model_json_schema()
        schema.pop("title", "")
        fallback = schema.pop("description", "")
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description or fallback,
                "parameters": _without_titles(schema),
            },
        }


def tool(func: Callable[..., Any]) -> Tool:
    """Decorator: ``@tool def search(query: str) -> str: ...``."""
    return Tool(func)


def to_openai_tools(tools: list[Any]) -> list[Any]:
    """Tools as provider schemas; anything that is not a ``Tool`` passes as is."""
    return [t.openai_schema() if isinstance(t, Tool) else t for t in tools]


__all__ = ["JsonArray", "JsonObject", "Tool", "loads_if_str", "tool", "to_openai_tools"]

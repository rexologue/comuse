"""Tool framework: one command = one file with an `@tool`-decorated async function."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import typing
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict

from common.tools.context import Credential, PermissionDenied, ToolContext, ToolError
from common.tools.definition import definition_hash
from common.tools.settings import ToolSettings, check_settings
from common.tools.fields import PATH_ARG, Expressions, ReadsText
from common.tools.guides import guide_of
from common.tools.refs import file_refs
from common.utils import strings_in


__all__ = [
    "Credential",
    "PermissionDenied",
    "ToolContext",
    "ToolError",
    "ToolInput",
    "ToolOutput",
    "ToolSettings",
    "ToolSpec",
    "discover",
    "function_name",
    "path_refs",
    "tool",
    "tool_name",
]


# Whether the chat asks the user before a call: True — yes (the user may let the chat stop
# asking for this command), "always" — every time, False — never (it only looks or
# computes; files it creates go to the run's own outputs). A command that asks must
# also handle ctx.dry_run itself: whatever is worth a question must not happen in a dry run.
Confirm = bool | Literal["always"]


class ToolInput(BaseModel):
    """Base for tool inputs; unknown arguments are an error, not silently dropped."""

    model_config = ConfigDict(extra="forbid")


class ToolOutput(BaseModel):
    pass


@dataclass(slots=True, frozen=True)
class ToolSpec:
    name: str
    title: str
    card: str
    description: str
    confirm: Confirm
    # Arguments naming a stored account: the executor loads it (config + password from
    # the keyring) and hands it over as ctx.credential(<argument>).
    secrets: tuple[str, ...]
    # Arguments typed as workspace paths: {name: "path" | "refs"} (see common/tools/fields.py).
    path_args: dict[str, str]
    timeout: int | None
    # Always offered to the chat agent, whatever the request (looking around starts there).
    core: bool
    # Only a chat calls it (it talks with the person); a task never has it as a step.
    chat_only: bool
    # What the user tunes per task for this tool (common/tools/settings.py); it reads
    # the values as ctx.tool_settings.
    settings_model: type[ToolSettings] | None
    input_model: type[ToolInput]
    output_model: type[BaseModel]
    fn: Callable[[Any, ToolContext], Awaitable[Any]]
    # What would refuse the call whatever the user answers (a recipient the mailbox may
    # not write to): raises ToolError, changes nothing. Asked before the chat's question.
    check_fn: Callable[[Any, ToolContext], None] | None = None

    def parse(self, args: dict[str, Any]) -> BaseModel:
        """The arguments as the tool takes them (pydantic raises ValidationError)."""
        return self.input_model.model_validate(args)


    async def prepare(self) -> None:
        """What a call needs before its timeout starts; nothing for a built-in tool."""


    def check(self, inp: Any, ctx: ToolContext) -> None:
        if self.check_fn is not None:
            self.check_fn(inp, ctx)


    async def call(self, inp: BaseModel, ctx: ToolContext) -> Any:
        """Run the tool; its output as JSON-ready data."""
        raw = await self.fn(inp, ctx)

        if isinstance(raw, BaseModel):
            return raw.model_dump(mode="json")

        return self.output_model.model_validate(raw).model_dump(mode="json")


    def manifest(self) -> dict[str, Any]:
        """JSON description shared with agent-loop and compiler (no code, no callables),
        with the hash of its definition (common/tools/definition.py)."""
        manifest = {
            "name": self.name,
            "function_name": function_name(self.name),
            "title": self.title,
            "card": self.card,
            "description": self.description,
            "confirm": self.confirm,
            "secrets": list(self.secrets),
            "timeout": self.timeout,
            "input_schema": self.input_model.model_json_schema(),
            # Outputs are dumped by field name (not alias), so describe them the same way.
            "output_schema": self.output_model.model_json_schema(by_alias=False),
            # The tool's own settings a task using it gets (None: it has none).
            "settings_schema": self.settings_model.model_json_schema() if self.settings_model else None,
            # How to use the tool's group, for the agent and the compiler (None: no guide).
            "guide": guide_of(self.name),
            "core": self.core,
            "chat_only": self.chat_only,
            # Arguments read as text, where a file's path is never what is meant: for the
            # compiler's checks, not part of the definition (common/tools/fields.py).
            "text_args": [name for name, field in self.input_model.model_fields.items() if any(isinstance(m, ReadsText) for m in field.metadata)],
            # Mappings of expressions, and the names an expression may use: {argument: [names]}.
            "expr_args": {
                name: list(mark.names)
                for name, field in self.input_model.model_fields.items()
                for mark in field.metadata
                if isinstance(mark, Expressions)
            },
            "source": "internal",
        }

        return {**manifest, "hash": definition_hash(manifest)}


_REGISTRY: dict[str, ToolSpec] = {}


def tool(
    *,
    name: str,
    title: str,
    card: str,
    description: str,
    confirm: Confirm = True,
    secrets: tuple[str, ...] = (),
    timeout: int | None = None,
    core: bool = False,
    chat_only: bool = False,
    settings: type[ToolSettings] | None = None,
    check: Callable[[Any, ToolContext], None] | None = None,
):
    """Register a tool. The function's first parameter annotation is its input model,
    its return annotation the output model; both become JSON schemas for the LLM."""

    def decorator(fn):
        hints = typing.get_type_hints(fn)
        params = list(inspect.signature(fn).parameters)

        if len(params) != 2:
            raise TypeError(f"tool {name}: expected signature (inp, ctx), got {params}")

        if settings is not None:
            check_settings(name, settings)

        spec = ToolSpec(
            name=name,
            title=title,
            card=card,
            description=description,
            confirm=confirm,
            secrets=tuple(secrets),
            path_args=_path_args(hints[params[0]]),
            timeout=timeout,
            core=core,
            chat_only=chat_only,
            settings_model=settings,
            input_model=hints[params[0]],
            output_model=hints["return"],
            fn=fn,
            check_fn=check,
        )

        if name in _REGISTRY and _REGISTRY[name].fn is not fn:
            raise ValueError(f"tool {name} is registered twice")

        _REGISTRY[name] = spec
        fn.tool_spec = spec

        return fn

    return decorator


def path_refs(spec: ToolSpec, inp: BaseModel | dict[str, Any]) -> list[str]:
    """Every path an input names through its path-typed arguments."""
    refs: list[str] = []

    for name, kind in spec.path_args.items():
        value = inp.get(name) if isinstance(inp, dict) else getattr(inp, name, None)
        refs += file_refs(value) if kind == "refs" else strings_in(value)

    return refs


def _path_args(model: type[BaseModel]) -> dict[str, str]:
    marks = {}

    for name, prop in model.model_json_schema().get("properties", {}).items():
        mark = _find_mark(prop)
        if mark:
            marks[name] = mark

    return marks


def _find_mark(node: Any) -> str | None:
    if isinstance(node, dict):
        if PATH_ARG in node:
            return node[PATH_ARG]

        node = list(node.values())

    if isinstance(node, list):
        return next((mark for item in node if (mark := _find_mark(item))), None)

    return None



def discover(package_name: str = "internal_tools") -> dict[str, ToolSpec]:
    """Import every module of the package so their `@tool` decorators register."""
    package = importlib.import_module(package_name)

    for module in pkgutil.walk_packages(package.__path__, prefix=f"{package_name}."):
        importlib.import_module(module.name)

    return dict(_REGISTRY)


def function_name(name: str) -> str:
    """OpenAI function names allow only [a-zA-Z0-9_-], so `mail.send` → `mail__send`."""
    return name.replace(".", "__")


def tool_name(fn_name: str) -> str:
    return fn_name.replace("__", ".")

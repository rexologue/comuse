"""Settings the user tunes in a task, for one step at a time:

- the default: the tool declares its settings (`@tool(settings=Model)`), flat plain
  values, each with a default (mail.send: drafts, not sent at once);
- a step's own value: set by the user for that step.

A step's value holds while the step is the same: its id, its command and what it does —
its arguments, the foreach and condition around it, the task's variables and the steps
it takes data from (`fingerprint`). Any change of those (another recipient, a renamed
step, a new list it goes over) and the step runs on the default again; nothing is
carried from one step to another. A task keeps

    {"steps": [{"step": "to_client", "tool": "mail.send", "fingerprint": "…", "values": {"send_directly": true}}]}

Nothing here knows what a field means: the tool that declared it reads it
(`ctx.tool_settings`)."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict


_SCALARS = {"boolean", "integer", "number", "string"}


class ToolSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")


def tool_group(tool: str) -> str:
    """`mail.send` → `mail`."""
    return tool.split(".", 1)[0]


def check_settings(tool: str, model: type[ToolSettings]) -> None:
    """Plain values, each with a default: a form shows them, and a step that nobody
    tuned runs on the defaults."""
    for name, prop in model.model_json_schema()["properties"].items():
        if prop.get("type") not in _SCALARS and "enum" not in prop:
            raise TypeError(f"{tool} settings: `{name}` must be a plain value (bool, number, string, choice)")

        if model.model_fields[name].is_required():
            raise TypeError(f"{tool} settings: `{name}` needs a default")


# `{{ find.output.emails }}`: the step takes data from step `find`.
_REFERENCE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*output\b")


def fingerprint(spec: Any, step_id: str) -> str:
    """What the step does, as far as its settings go: its id, command, arguments,
    condition and foreach; those of the foreach steps around it and of every step it (or
    they) take data from; the task's variables."""
    index: dict[str, tuple[Any, list[Any]]] = {}

    def walk(steps, parents):
        for step in steps or []:
            index[step.id] = (step, parents)
            walk(step.steps, [*parents, step])

    walk(spec.steps, [])
    parts: dict[str, Any] = {}

    def add(step_id: str) -> None:
        if step_id in parts or step_id not in index:
            return

        step, parents = index[step_id]
        own = [step.args, step.foreach, step.when]
        parts[step_id] = {"tool": step.tool, "args": step.args, "foreach": step.foreach, "as": step.as_, "when": step.when}

        for name in _REFERENCE.findall(json.dumps(own, ensure_ascii=False, default=str)):
            add(name)
        for parent in parents:
            add(parent.id)

    add(step_id)
    payload = json.dumps({"step": step_id, "steps": parts, "variables": spec.variables}, sort_keys=True, ensure_ascii=False, default=str)

    return hashlib.sha256(payload.encode()).hexdigest()[:20]


def entries(task_settings: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The steps' own values. Anything else (settings kept before values were per step
    only) is not read: such a task runs on the defaults."""
    found = (task_settings or {}).get("steps")

    return [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []


def resolve(task_settings: dict[str, Any], spec: Any, step: Any) -> dict[str, Any]:
    """The values the user set for this step, if it is still the step they set them for;
    what is not here takes the tool's default."""
    if not step.tool:
        return {}

    mark = fingerprint(spec, step.id)

    for entry in entries(task_settings):
        if entry.get("step") == step.id and entry.get("tool") == step.tool and entry.get("fingerprint") == mark:
            return dict(entry.get("values") or {})

    return {}

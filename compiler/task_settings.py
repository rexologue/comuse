"""A task's settings (common/tools/settings.py): the values the user set for its steps,
each for one step while that step stays the same (its fingerprint).

The schemas come from the tool catalog (each manifest carries its tool's
`settings_schema`), so the compiler never imports tool code. The compiler and the LLM
never choose values: every step starts at the tool's default and only the user changes
it. Nothing is carried: a step that changed — renamed, another recipient, other data it
takes — is a new step and runs on the default; the diff the user approves says so."""

from __future__ import annotations

import copy
from typing import Any

from jsonschema import Draft202012Validator

from common.errors import ApiError
from common.schemas.task import TaskSpec
from common.tools.settings import entries, fingerprint


Specs = TaskSpec | list[TaskSpec]


def apply(
    current: dict[str, Any],
    changes: list[dict[str, Any]],
    specs: list[TaskSpec],
    catalog: dict[str, dict[str, Any]],
    version_ids: list[str] | None = None,
) -> dict[str, Any]:
    """The user's changes, each `{step, field, value, version_id?, tool?}`: the value for
    that step as it is in that version (by default the first of `specs` that has the
    step); `value: null` takes it back to the default. All or nothing."""
    version_ids = version_ids or [str(i) for i in range(len(specs))]
    out = _entries_copy(current)
    errors: list[str] = []

    for change in changes:
        step_id, field, value = change.get("step"), change.get("field"), change.get("value")
        where = f"шаг {step_id}, {field}"

        if not step_id:
            errors.append(f"{field}: настройки задаются шагу — укажите step")
            continue

        spec = _spec_with(step_id, specs, version_ids, change.get("version_id"))
        if spec is None:
            known = sorted({s.id for spec in specs for s in spec.all_steps() if s.tool})
            errors.append(f"{where}: такого шага в задаче нет; есть: {known}")
            continue

        step = next(s for s in spec.all_steps() if s.id == step_id)
        properties = _properties(step.tool, catalog)
        if change.get("tool") not in (None, step.tool):
            errors.append(f"{where}: шаг вызывает {step.tool}, а не {change['tool']}")
            continue

        if field not in properties:
            errors.append(f"{where}: такой настройки у {step.tool} нет; есть: {sorted(properties) or 'никаких'}")
            continue

        if value is not None:
            problems = [e.message for e in Draft202012Validator(properties[field]).iter_errors(value)]
            if problems:
                errors.append(f"{where}: {'; '.join(problems)}")
                continue

        mark = fingerprint(spec, step_id)
        entry = next((e for e in out if e["step"] == step_id and e["tool"] == step.tool and e["fingerprint"] == mark), None)
        if entry is None:
            entry = {"step": step_id, "tool": step.tool, "fingerprint": mark, "values": {}}
            out.append(entry)

        if value is None or value == properties[field].get("default"):
            entry["values"].pop(field, None)
        else:
            entry["values"][field] = value

    if errors:
        raise ApiError(status_code=422, message="Настройки не изменены", details={"errors": errors})

    return _stored([e for e in out if e["values"]])


def keep(current: dict[str, Any], specs: list[TaskSpec]) -> dict[str, Any]:
    """The values of the steps one of `specs` still has as they were set (the active
    version, the drafts waiting): the others can never apply again."""
    marks = {(step.id, step.tool, fingerprint(spec, step.id)) for spec in specs for step in spec.all_steps() if step.tool}

    return _stored([e for e in _entries_copy(current) if (e["step"], e["tool"], e["fingerprint"]) in marks])


def notes(current: dict[str, Any], old: TaskSpec | None, new: TaskSpec, catalog: dict[str, dict[str, Any]]) -> list[str]:
    """For the diff the user approves: each step of `old` with a value of its own that the
    new version does not run as it was — changed, renamed or gone — so that value goes."""
    if old is None:
        return []

    kept = {(step.id, step.tool, fingerprint(new, step.id)) for step in new.all_steps() if step.tool}
    out = []

    for step in old.all_steps():
        values = _own(current, old, step)
        if not values or (step.id, step.tool, fingerprint(old, step.id)) in kept:
            continue

        properties = _properties(step.tool, catalog)
        gone = not any(s.id == step.id for s in new.all_steps())
        for field, value in values.items():
            prop = properties.get(field) or {}
            why = "шага в новой версии нет" if gone else "шаг или данные, которые он берёт, изменились"
            out.append(
                f"! шаг {step.id}: своя настройка «{prop.get('title') or field}» ({_words(value)}) не переходит — {why}; "
                f"в новой версии — {_words(prop.get('default'))} (по умолчанию), задать заново можно в настройках шага"
            )

    return out


def view(
    current: dict[str, Any],
    specs: Specs,
    catalog: dict[str, dict[str, Any]],
    cards: list[dict[str, Any]],
    version_ids: list[str | None] | None = None,
) -> list[dict[str, Any]]:
    """For the task's panel: each step that has settings, in each version shown, with
    every field's default, its own value and what it runs on."""
    specs = specs if isinstance(specs, list) else [specs]
    version_ids = version_ids or [None] * len(specs)
    texts = _card_texts(cards)
    out = []

    for spec, version_id in zip(specs, version_ids):
        for step in spec.all_steps():
            properties = _properties(step.tool, catalog)
            if not properties:
                continue

            own = _own(current, spec, step)
            out.append({
                "step": step.id,
                "version_id": version_id,
                "tool": step.tool,
                "tool_title": catalog[step.tool].get("title") or step.tool,
                "card": texts.get(step.id, step.id),
                "fields": [
                    {
                        "name": name,
                        "title": prop.get("title") or name,
                        "description": prop.get("description") or "",
                        "schema": prop,
                        "default": prop.get("default"),
                        "value": own.get(name),
                        "effective": own.get(name, prop.get("default")),
                    }
                    for name, prop in properties.items()
                ],
            })

    return out


def lines(settings_view: list[dict[str, Any]]) -> list[str]:
    """The values in words, for the agent to tell the user: «Шаг «Отправить письмо …»
    (send): Отправлять письма сразу — выключено (по умолчанию). …» — a bare false next to
    the title reads as the opposite to a model. A step shown in two versions alike, once."""
    out: list[str] = []

    for item in settings_view:
        for field in item["fields"]:
            origin = " (по умолчанию)" if field["value"] is None else ", своё значение шага"
            line = f"Шаг «{item['card']}» ({item['step']}): {field['title']} — {_words(field['effective'])}{origin}. {field['description']}".strip()
            if line not in out:
                out.append(line)

    return out


def _own(current: dict[str, Any], spec: TaskSpec, step) -> dict[str, Any]:
    mark = fingerprint(spec, step.id)

    for entry in entries(current):
        if entry.get("step") == step.id and entry.get("tool") == step.tool and entry.get("fingerprint") == mark:
            return dict(entry.get("values") or {})

    return {}


def _spec_with(step_id: str, specs: list[TaskSpec], version_ids: list[str], version_id: str | None) -> TaskSpec | None:
    for spec, vid in zip(specs, version_ids):
        if version_id not in (None, vid):
            continue
        if any(step.id == step_id and step.tool for step in spec.all_steps()):
            return spec

    return None


def _properties(tool: str | None, catalog: dict[str, dict[str, Any]]) -> dict[str, Any]:
    schema = (catalog.get(tool or "") or {}).get("settings_schema") or {}

    return schema.get("properties") or {}


def _entries_copy(current: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"step": e.get("step"), "tool": e.get("tool"), "fingerprint": e.get("fingerprint"), "values": dict(e.get("values") or {})}
        for e in copy.deepcopy(entries(current))
    ]


def _stored(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"steps": items} if items else {}


def _words(value: Any) -> str:
    return ("включено" if value else "выключено") if isinstance(value, bool) else str(value)


def _card_texts(cards: list[dict[str, Any]]) -> dict[str, str]:
    texts: dict[str, str] = {}

    for card in cards or []:
        texts[card["id"]] = card["text"]
        texts.update(_card_texts(card.get("children") or []))

    return texts

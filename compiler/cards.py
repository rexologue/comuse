"""Human-readable view of a task: step cards, the trigger in words, version diffs."""

from __future__ import annotations

import json
import re
import string
from typing import Any

from common import templating
from common.cron import describe_schedule
from common.schemas.task import Step, TaskSpec, Trigger


_EXPR = re.compile(r"\{\{-?\s*(.*?)\s*-?\}\}", re.S)
_STATEMENT = re.compile(r"\{%-?\s*(.*?)\s*-?%\}", re.S)

# What a step does besides its card text and arguments: a change here is a change too.
_BEHAVIOUR = {
    "tool": "команда",
    "when": "условие",
    "foreach": "перебор",
    "as_": "имя элемента",
    "on_error": "при ошибке",
    "on_empty": "если пусто",
    "retries": "повторов",
}



def build_cards(spec: TaskSpec, catalog: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [_card(step, catalog) for step in spec.steps]


def describe_trigger(trigger: Trigger) -> str:
    return describe_schedule(trigger.type, trigger.expr)


def summarize(spec: TaskSpec) -> str:
    count = len(spec.steps)
    return f"{spec.title}: {describe_trigger(spec.trigger)}, шагов: {count}"


def renames(old: TaskSpec, new: TaskSpec) -> dict[str, str]:
    """{new id: old id} of the steps that are the same step under another id: gone from
    the old version, new in the new one, in the same place (the same loop — under its
    old id if it was renamed too — or the top), running the same tool with the same
    arguments (a loop: over the same list), and the only such one. A step with other
    arguments is another step, though it stands where one was removed: a letter to a new
    address must not inherit «send directly» from the one it replaced. One it cannot tell
    stays new — the diff then shows it removed and added, and says what settings go."""
    old_ids, new_ids = {s.id for s in old.all_steps()}, {s.id for s in new.all_steps()}
    gone = _placed(old.steps, None, skip=new_ids, loops={})

    out: dict[str, str] = {}
    # A renamed loop makes its steps' place known only once it is matched itself.
    for _ in range(8):
        found: dict[str, str] = {}
        taken: set[str] = set()

        for key, steps in _placed(new.steps, None, skip=old_ids, loops=out).items():
            for step in steps:
                same = [c for c in gone.get(key) or [] if (c.args, c.foreach) == (step.args, step.foreach) and c.id not in taken]
                if len(same) == 1 and sum((s.args, s.foreach) == (step.args, step.foreach) for s in steps) == 1:
                    found[step.id] = same[0].id
                    taken.add(same[0].id)

        if found == out:
            break
        out = found

    return out


def _placed(
    steps: list[Step], parent: str | None, *, skip: set[str], loops: dict[str, str],
) -> dict[tuple[str | None, str | None], list[Step]]:
    """{(loop id, tool): [steps]}, in order, of the steps whose id is not in `skip`; a
    loop's id as `loops` maps it ({new id: old id} of the renamed ones)."""
    out: dict[tuple[str | None, str | None], list[Step]] = {}

    for step in steps:
        if step.id not in skip:
            out.setdefault((parent, step.tool), []).append(step)

        for key, inner in _placed(step.steps or [], loops.get(step.id, step.id), skip=skip, loops=loops).items():
            out.setdefault(key, []).extend(inner)

    return out


def diff_specs(
    old: TaskSpec,
    new: TaskSpec,
    catalog: dict[str, dict[str, Any]],
    tools: list[dict[str, Any]] = (),
    notes: list[str] = (),
) -> dict[str, Any]:
    """What changes for the user between two versions, as before/after lines; `tools`:
    the tools whose definition changed between them (common/tools/definition.py)."""
    old_cards = {c["id"]: c for c in _flatten(build_cards(old, catalog))}
    new_cards = {c["id"]: c for c in _flatten(build_cards(new, catalog))}
    old_steps = {step.id: step for step in old.all_steps()}
    new_steps = {step.id: step for step in new.all_steps()}
    # A renamed step is the same step: its settings go with it (task_settings.sync).
    renamed = renames(old, new)
    was = {step_id: renamed.get(step_id, step_id) for step_id in new_steps}

    changes: list[dict[str, Any]] = []

    for step_id, card in new_cards.items():
        before = old_cards.get(was[step_id])
        if before is None:
            changes.append({"kind": "added", "step": step_id, "after": card["text"]})
            continue

        if step_id in renamed:
            changes.append({"kind": "renamed", "step": step_id, "before": renamed[step_id], "after": step_id, "card": card["text"]})

        behaviour = _behaviour(old_steps[was[step_id]], new_steps[step_id])
        if before["text"] != card["text"] or before["args"] != card["args"] or behaviour:
            changes.append({
                "kind": "changed", "step": step_id, "before": before["text"], "after": card["text"],
                "args_before": before["args"], "args_after": card["args"],
                "behaviour": behaviour,
            })

    for step_id, card in old_cards.items():
        if step_id not in new_cards and step_id not in renamed.values():
            changes.append({"kind": "removed", "step": step_id, "before": card["text"]})

    kept_old = [step_id for step_id in old_steps if step_id in was.values()]
    kept_new = [was[step_id] for step_id in new_steps if was[step_id] in old_steps]
    if kept_old != kept_new:
        changes.append({"kind": "order", "before": ", ".join(kept_old), "after": ", ".join(kept_new)})

    if old.variables != new.variables:
        changes.append({"kind": "variables", "before": _pairs(old.variables), "after": _pairs(new.variables)})

    if old.description != new.description:
        changes.append({"kind": "description", "before": old.description or "—", "after": new.description or "—"})

    if old.trigger != new.trigger:
        changes.append({"kind": "trigger", "before": describe_trigger(old.trigger), "after": describe_trigger(new.trigger)})
        # The chat explains a task by its description: one that still says the old schedule misleads.
        if old.description and old.description == new.description:
            changes.append({"kind": "settings", "text": f"! описание осталось прежним — проверьте, что оно говорит о новом расписании: «{new.description}»"})

    if old.title != new.title:
        changes.append({"kind": "title", "before": old.title, "after": new.title})

    for item in tools:
        changes.append({"kind": "tool", "tool": item["tool"], "fields": item["fields"]})

    # What the new version does to the steps' settings (task_settings.notes): an own value
    # left behind, a new step that will send at once.
    for text in notes:
        changes.append({"kind": "settings", "text": text})

    return {"changes": changes, "lines": [_line(c) for c in changes]}


def _behaviour(old: Step, new: Step) -> list[dict[str, Any]]:
    return [
        {"field": label, "before": getattr(old, name), "after": getattr(new, name)}
        for name, label in _BEHAVIOUR.items()
        if getattr(old, name) != getattr(new, name)
    ]


def _pairs(values: dict[str, str]) -> str:
    return ", ".join(f"{key} = {_readable(value)}" for key, value in values.items()) or "—"


def _card(step: Step, catalog: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if step.foreach is not None:
        return {
            "id": step.id,
            "tool": None,
            "text": step.title or f"Для каждого элемента из {_readable(step.foreach)}:",
            "args": {},
            "children": [_card(child, catalog) for child in step.steps or []],
        }

    manifest = catalog.get(step.tool or "", {})
    template = manifest.get("card") or step.tool or step.id

    return {
        "id": step.id,
        "tool": step.tool,
        "confirm": manifest.get("confirm"),
        "text": step.title or _format_card(template, step.args, fallback=manifest.get("title") or step.tool or step.id, schema=manifest.get("input_schema")),
        "args": step.args,
        "children": [],
    }


def _format_card(template: str, args: dict[str, Any], *, fallback: str, schema: dict[str, Any] | None = None) -> str:
    """The card with the step's arguments; a card a person or the chat wrote may be
    broken (`{0}`, `{amount:.2f}`, a lone `{`), and then it is just the tool's title.
    An argument not given reads as its default; a part of the card all of whose
    arguments are empty is left out — «прочитано — —, важное — —» says nothing."""
    defaults = {name: prop.get("default") for name, prop in ((schema or {}).get("properties") or {}).items() if isinstance(prop, dict)}
    values = {key: _readable(value) for key, value in {**defaults, **args}.items()}

    try:
        pieces = re.split(r"(, |; |: )", template)
        kept: list[str] = []
        for i in range(0, len(pieces), 2):
            names = {name for _, name, _, _ in string.Formatter().parse(pieces[i]) if name}
            if names and all(values.get(name, "—") == "—" for name in names):
                continue
            if kept:
                kept.append(pieces[i - 1])
            kept.append(pieces[i])

        text = "".join(kept)
        fields = {name for _, name, _, _ in string.Formatter().parse(text) if name}
        return text.format(**{name: values.get(name, "—") for name in fields}) or fallback

    except (ValueError, IndexError, KeyError, AttributeError):
        return fallback


def _readable(value: Any) -> str:
    if value is None or value == "" or value == []:
        return "—"

    if isinstance(value, list):
        return ", ".join(_readable(v) for v in value)

    if isinstance(value, dict):
        # Field mappings read best as their names: «client, amount».
        return ", ".join(str(key) for key in value) if value else "—"

    if isinstance(value, bool):
        return "да" if value else "нет"

    return _template_text(str(value))


def _arg_value(value: Any) -> str:
    """An argument's value in a diff: as it is, not as a card shortens it (a mapping by its keys)."""
    if isinstance(value, dict) and value:
        text = json.dumps(value, ensure_ascii=False)
        return _template_text(text if len(text) <= 160 else text[:157] + "…")

    return _readable(value)


def _template_text(text: str) -> str:
    """A template as a card reads it: `{{ week_start }}` → ‹week_start›, `{% for f in
    files %}…{% endfor %}` → «для каждого из ‹files›: …», printing filters dropped."""

    def statement(match: re.Match) -> str:
        words = match.group(1).split()

        if words[:1] == ["for"] and "in" in words:
            return f"для каждого из ‹{_value(' '.join(words[words.index('in') + 1:]))}›: "

        if words[:1] in (["if"], ["elif"]):
            return f"если ‹{_value(' '.join(words[1:]))}›: "

        if words[:1] == ["else"]:
            return " иначе: "

        return " "

    def expression(match: re.Match) -> str:
        value = _value(match.group(1))
        return "№" if value == "loop.index" else f"‹{value}›"

    text = _EXPR.sub(expression, _STATEMENT.sub(statement, text))

    return " ".join(text.split())


def _value(expression: str) -> str:
    """The expression without its printing filters; `| length` reads as «число …»."""
    head, *filters = [part.strip() for part in expression.split("|")]
    kept = [f for f in filters if f.split("(")[0].strip() not in templating.PRINTING | {"length"}]
    text = " | ".join([head, *kept])

    return f"число {text}" if any(f.split("(")[0].strip() == "length" for f in filters) else text


def _flatten(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flat = []
    for card in cards:
        flat.append(card)
        flat += _flatten(card["children"])

    return flat


def _line(change: dict[str, Any]) -> str:
    kind = change["kind"]

    if kind == "added":
        return f"+ новый шаг: {change['after']}"

    if kind == "removed":
        return f"− убран шаг: {change['before']}"

    if kind == "changed":
        # Every argument that changed, whatever the card shows: a recipient added in bcc,
        # which no card names, is what the person approves too.
        before, after = change.get("args_before") or {}, change.get("args_after") or {}
        notes = [
            f"{key}: {_arg_value(before.get(key))} → {_arg_value(after.get(key))}"
            for key in sorted(set(before) | set(after)) if before.get(key) != after.get(key)
        ]
        notes += [
            f"{item['field']}: {_readable(item['before'])} → {_readable(item['after'])}" for item in change.get("behaviour") or []
        ]
        if change["before"] == change["after"]:
            return f"~ {change['after']}: {'; '.join(notes)}"

        line = f"~ было: {change['before']} → стало: {change['after']}"
        return f"{line} ({'; '.join(notes)})" if notes else line

    if kind == "tool":
        return f"~ изменилась команда `{change['tool']}`: {', '.join(change['fields'])}"

    if kind == "renamed":
        return f"~ шаг «{change['card']}» переименован: {change['before']} → {change['after']} (его настройки остаются)"

    if kind == "settings":
        return change["text"]

    labels = {"trigger": "расписание", "order": "порядок шагов", "variables": "переменные", "description": "описание"}

    return f"~ {labels.get(kind, 'название')}: {change['before']} → {change['after']}"

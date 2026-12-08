"""Static checks of a Task spec against the tool catalog. Every error message is
written so the LLM can fix the spec from it."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

import jsonschema
from jinja2 import nodes
from pydantic import ValidationError

from common import templating
from common.cron import cron_trigger
from common.schemas.task import Step, TaskSpec
from common.utils import strings_in


_OUTPUT_REF = re.compile(r"\b([a-z][a-z0-9_]*)\.output((?:\.[A-Za-z_][A-Za-z0-9_]*)*)")

# C:\…, ~/…, and /a/b or /a.ext: what looks like a path from the root, not «/start».
_ABSOLUTE_PATH = re.compile(r"^(?:[a-zA-Z]:[\\/]|~[\\/]|/[^/\s]+(?:/|\.\w+$))")


class SpecError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("\n".join(f"- {e}" for e in errors))

        self.errors = errors


def validate_spec(data: Any, catalog: dict[str, dict[str, Any]]) -> TaskSpec:
    """Parse and check a spec; raises SpecError listing every problem found."""
    try:
        spec = TaskSpec.model_validate(data)

    except ValidationError as e:
        raise SpecError([_pydantic_error(err) for err in e.errors()]) from e

    errors: list[str] = []

    if spec.trigger.type == "cron":
        try:
            cron_trigger(spec.trigger.expr)

        except ValueError as e:
            errors.append(f"trigger.expr {spec.trigger.expr!r} — неверный cron: {e}")

    # A variable or a step called like what a run itself puts there (today, now, range)
    # would hide it: `{{ today | start_of_week }}` then read the step's result.
    step_ids = {step.id for step in spec.all_steps()}
    for name in sorted((set(spec.variables) | step_ids) & templating.BUILTIN_NAMES):
        errors.append(f"«{name}»: это имя занято тем, что есть в каждом запуске ({', '.join(sorted(templating.BUILTIN_NAMES))}); назови иначе")
    for name in sorted(set(spec.variables) & step_ids):
        errors.append(f"«{name}»: так названы и переменная, и шаг; назови одно из них иначе")

    variable_names = set(spec.variables)
    above: set[str] = set()
    for name, expr in spec.variables.items():
        errors += [f"variables.{name}: {err}" for err in templating.check_syntax(expr)]

        if name in templating.referenced_names(expr):
            errors.append(f"variables.{name}: переменная ссылается сама на себя — её значения при этом ещё нет")

        # Variables are made top down: one below is not there yet when this one is.
        later = templating.referenced_names(expr) & (variable_names - above - {name})
        if later:
            errors.append(f"variables.{name}: {sorted(later)} — переменные ниже неё; переменная видит только те, что выше")
        above.add(name)

        # Nobody fills it in: a task asks no one anything when it runs.
        if not str(expr).strip():
            errors.append(
                f"variables.{name}: пустое значение — у задачи нет ввода при запуске; значение, которое задал "
                "пользователь, впиши в аргументы шага, а вычисляемое (дата) — выражением"
            )

        unknown = templating.referenced_names(expr) - templating.SCOPE_NAMES - variable_names
        if unknown & step_ids:
            errors.append(
                f"variables.{name}: {sorted(unknown & step_ids)} — шаги, а переменные считаются до первого шага и результатов "
                "шагов не видят: впиши это выражение прямо в аргументы шага, которому оно нужно"
            )
        if unknown - step_ids:
            errors.append(f"variables.{name}: неизвестные имена {sorted(unknown - step_ids)}")

    scope = templating.SCOPE_NAMES | variable_names
    _check_steps(spec.steps, scope, {}, catalog, errors, path="steps", known=_known_before_run(spec))

    if errors:
        raise SpecError(errors)

    return spec


def _check_steps(
    steps: list[Step],
    scope: set[str],
    outputs: dict[str, dict[str, Any] | None],
    catalog: dict[str, dict[str, Any]],
    errors: list[str],
    path: str,
    known: dict[str, Any],
) -> None:
    """Each step may reference variables and the steps before it (in its scope).
    `outputs` maps visible step ids to their tools' output schemas; `known`, the values
    there are before the run (today, now, the variables)."""
    visible = set(scope)
    outputs = dict(outputs)
    # The foreach steps above, by id: the ids of their own steps.
    foreachs: dict[str, list[str]] = {}

    for i, step in enumerate(steps):
        where = f"{path}[{i}] ({step.id})"

        if step.when:
            errors += [f"{where}.when: {err}" for err in templating.check_expression(step.when)]
            _check_names(templating.expression_names(step.when), visible, f"{where}.when", errors)
            _check_output_refs(step.when, outputs, catalog, f"{where}.when", errors)

        if step.foreach is not None:
            # The item's name hides what has it: today, a variable, a step above.
            taken = (templating.BUILTIN_NAMES | visible) & {step.as_}
            if taken:
                errors.append(f"{where}.as: «{step.as_}» уже занято (встроенное имя, переменная или шаг выше) — назови элемент иначе")
            errors += [f"{where}.foreach: {err}" for err in templating.check_expression(step.foreach)]
            _check_names(templating.expression_names(step.foreach), visible, f"{where}.foreach", errors)
            _check_output_refs(step.foreach, outputs, catalog, f"{where}.foreach", errors)
            _check_steps(step.steps or [], visible | {step.as_}, outputs, catalog, errors, f"{where}.steps", known)
            # A foreach yields a list of per-item results: what an item has (its `as`, its
            # steps, error) and the ways to get at it wrong are checked by _check_foreach_refs.
            outputs[step.id] = None
            foreachs[step.id] = [step.as_, *(child.id for child in step.steps or [])]

        else:
            _check_tool_step(step, visible, catalog, errors, where, known)
            _check_output_refs(step.args, outputs, catalog, f"{where}.args", errors)
            _check_ref_types(step, outputs, catalog, f"{where}.args", errors)
            outputs[step.id] = _output_schema(step, catalog)

        _check_step_fields(step, outputs, where, errors)
        _check_foreach_refs(step, foreachs, f"{where}", errors)
        visible.add(step.id)


def _output_schema(step: Step, catalog: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """The tool's output schema; a field shaped by an argument (llm.extract's data by its
    output_schema, marked x-from-arg) is that argument as the step gives it."""
    schema = catalog.get(step.tool or "", {}).get("output_schema")
    properties = (schema or {}).get("properties") or {}

    shaped = {}
    for name, node in properties.items():
        given = step.args.get(node.get("x-from-arg")) if isinstance(node, dict) and node.get("x-from-arg") else None
        if isinstance(given, dict) and not _contains_template(given):
            shaped[name] = given

    return {**schema, "properties": {**properties, **shaped}} if shaped else schema


def _known_before_run(spec: TaskSpec) -> dict[str, Any]:
    """today, now and the variables, as a run would have them today."""
    known: dict[str, Any] = {"today": date.today(), "now": datetime.now()}

    for name, expr in spec.variables.items():
        try:
            known[name] = templating.render_str(expr, known)
        except Exception:
            pass  # reported by the variable checks

    return known


def _check_tool_step(
    step: Step,
    visible: set[str],
    catalog: dict[str, dict[str, Any]],
    errors: list[str],
    where: str,
    known: dict[str, Any],
) -> None:
    manifest = catalog.get(step.tool)
    if manifest is None:
        errors.append(f"{where}: инструмента `{step.tool}` нет; доступны: {sorted(catalog)}")
        return

    errors += [f"{where}.args: {err}" for err in templating.check_syntax(step.args)]
    _check_names(templating.referenced_names(step.args), visible, f"{where}.args", errors)

    schema = manifest["input_schema"]
    properties = schema.get("properties", {})

    unknown = set(step.args) - set(properties)
    if unknown:
        errors.append(f"{where}: у `{step.tool}` нет аргументов {sorted(unknown)}; есть {sorted(properties)}")

    missing = set(schema.get("required", [])) - set(step.args)
    if missing:
        errors.append(f"{where}: для `{step.tool}` обязательны аргументы {sorted(missing)}")

    for key, value in step.args.items():
        if key not in properties:
            continue

        # Anywhere in the value: an attachment in a list, a path in a mapping.
        for text in strings_in(value):
            if not templating.has_template(text) and _ABSOLUTE_PATH.match(text):
                errors.append(f"{where}.args.{key}: абсолютный путь {text!r}; используй путь относительно рабочей папки")

        if _contains_template(value):
            # Made of what there is before the run (a variable): checked as it will be.
            if not templating.referenced_names(value) <= known.keys():
                continue
            try:
                value = templating.jsonable(templating.render(value, known))
            except Exception:
                continue

        if not isinstance(properties[key], dict):
            if properties[key] is False:
                errors.append(f"{where}.args.{key}: аргумент не принимает никаких значений")
            continue

        try:
            jsonschema.validate(value, {**properties[key], "$defs": schema.get("$defs", {})})

        except jsonschema.ValidationError as e:
            errors.append(f"{where}.args.{key}: {e.message}")


def _check_output_refs(
    value: Any,
    outputs: dict[str, dict[str, Any] | None],
    catalog: dict[str, dict[str, Any]],
    where: str,
    errors: list[str],
) -> None:
    """`files.output.files` must exist in fs.list's output schema, and so on down."""
    for text in _strings(value):
        for step_id, tail in _OUTPUT_REF.findall(text):
            schema = outputs.get(step_id)
            if schema is None:
                continue

            node, defs = schema, schema.get("$defs", {})
            for field in [f for f in tail.split(".") if f]:
                node = _resolve(node, defs)
                properties = node.get("properties")

                # Free-form results (dicts with no schema) cannot be checked further.
                if not properties:
                    node = {}
                    break

                if field not in properties:
                    errors.append(
                        f"{where}: ссылка `{step_id}.output{tail}` — в результате нет поля `{field}`; "
                        f"есть: {sorted(properties)}"
                    )
                    node = {}
                    break

                node = properties[field]

            # A sum described as a string comes back «$40000»: no number to print or add.
            if _resolve(node, defs).get("type") == "string" and re.search(rf"{step_id}\.output{re.escape(tail)}\s*\|\s*format_number", text):
                errors.append(
                    f"{where}: `{step_id}.output{tail}` выводится как число (format_number), а в схеме это string: "
                    "сделай поле number"
                )


def _check_step_fields(step: Step, outputs: dict[str, dict[str, Any] | None], where: str, errors: list[str]) -> None:
    """A step above is `{output: …}` and nothing else: `totals.rows` among a dozen right
    `totals.output.…` passes every other check and fails at the run («'dict object' has
    no attribute 'rows'»). A foreach's own ways to get it wrong are _check_foreach_refs'."""
    texts = [(f"{where}.{name}", templating.single_expression(text) or text) for name, text in (("when", step.when), ("foreach", step.foreach)) if text]
    texts = [(place, "{{ " + text + " }}") for place, text in texts]
    texts += [(f"{where}.args", text) for text in strings_in(step.args) if templating.has_template(text)]

    for place, text in texts:
        try:
            tree = templating.make_env().parse(text)

        except Exception:
            continue  # check_syntax reports it

        # A loop's or a {% set %}'s own name may be a step's: then it is not the step.
        own = {node.name for node in tree.find_all(nodes.Name) if node.ctx != "load"}

        for node in tree.find_all((nodes.Getattr, nodes.Getitem)):
            field = node.attr if isinstance(node, nodes.Getattr) else node.arg.value if isinstance(node.arg, nodes.Const) else None
            name = node.node.name if isinstance(node.node, nodes.Name) else None

            if name in own or outputs.get(name) is None or not isinstance(field, str) or field == "output":
                continue

            error = f"{place}: `{name}.{field}` — результат шага лежит под `.output`: `{name}.output.{field}`"
            if error not in errors:
                errors.append(error)


_TYPE_WORDS = {"string": "строка", "array": "список", "object": "объект", "number": "число", "integer": "число", "boolean": "да/нет"}


def _check_ref_types(
    step: Step,
    outputs: dict[str, dict[str, Any] | None],
    catalog: dict[str, dict[str, Any]],
    where: str,
    errors: list[str],
) -> None:
    """An argument that is one `{{ … }}` gets the value as it is, a list as a list: the
    whole `files.output.files` where one path is expected passes every other check and
    fails at the run («path: Input should be a valid string»). So does a file's path, or
    a listing, where a tool reads text (the manifest's `text_args`)."""
    manifest = catalog.get(step.tool or "") or {}
    schema = manifest.get("input_schema") or {}
    properties, defs = schema.get("properties", {}), schema.get("$defs", {})

    for key, names in (manifest.get("expr_args") or {}).items():
        _check_expressions(step.args.get(key), set(names), f"{where}.{key}", errors)

    for key, value in step.args.items():
        if key in (manifest.get("text_args") or []):
            # As the tool looks at it: the value itself, or the lists a mapping holds.
            for inner in [value, *(value.values() if isinstance(value, dict) else [])]:
                found = _referenced(inner, outputs)
                if found is not None and _names_files(*found):
                    errors.append(_not_text(f"{where}.{key}", step.tool, *found))
            continue

        found = _referenced(value, outputs)
        if found is None or not isinstance(properties.get(key), dict):
            continue

        ref, node, out_defs = found
        got, wanted = _types(node, out_defs) - {"null"}, _types(properties[key], defs)
        if not got or not wanted or got & wanted:
            continue

        errors.append(
            f"{where}.{key}: `{ref}` — {_words(got)}, а аргументу нужно: {_words(wanted - {'null'})}"
            f"{_type_hint(ref, got, wanted, _resolve(node, out_defs), out_defs)}"
        )


def _check_expressions(value: Any, names: set[str], where: str, errors: list[str]) -> None:
    """Each value of the mapping compiles and uses only what it will have: «row.№» and a
    step's result inside it passed every other check and failed at the run."""
    if not isinstance(value, dict):
        return

    for field, expr in value.items():
        # Braces here are the task's own template: the runner fills it in before the tool.
        if not isinstance(expr, str) or templating.has_template(expr):
            continue

        broken = templating.check_expression(expr)
        if broken:
            errors.append(
                f"{where}.{field}: {broken[0]}. Поле с именем не из букв, цифр и «_» берётся в скобках: "
                f"{sorted(names)[0]}['№'], {sorted(names)[0]}['Сумма, руб.']"
            )
            continue

        # The tool evaluates it with its own names only: no today, no steps, no variables.
        unknown = templating.expression_names(expr) - names - (templating.SCOPE_NAMES - {"today", "now"})
        if unknown:
            errors.append(f"{where}.{field}: {expr!r} — здесь есть только {sorted(names)}, а {sorted(unknown)} нет")


def _not_text(where: str, tool: str | None, ref: str, node: dict[str, Any], defs: dict[str, Any]) -> str:
    """What to do instead, by what was meant: the files' text, their names, or one file of several."""
    said = f"{where}: `{ref}` — файлы (пути), а не то, что в них: `{tool}` читает текст и имя файла принял бы за сам текст. "
    node = _resolve(node, defs)

    if node.get("type") == "string":
        return said + "Нужен текст файла — перед этим шагом поставь шаг, который файл читает, и передай сюда его результат"

    # The listing itself, or the step's whole result that holds it.
    if node.get("type") != "array":
        name, node = next((n, _resolve(f, defs)) for n, f in node["properties"].items() if _resolve(f, defs).get("type") == "array")
        ref = f"{ref}.{name}"
    fields = _resolve(node.get("items") or {}, defs).get("properties") or {}

    ways = ["Нужен текст файлов — поставь перед этим шаг, который их читает, и передай сюда его результат"]
    if "name" in fields:
        ways.append(f"Нужны только имена — `{ref} | map(attribute='name') | list`")
    newest = f", последний изменённый — `({ref} | sort(attribute='modified') | last).path`" if "modified" in fields else ""
    ways.append(f"Выбрать из списка один файл — не этим шагом, а выражением: первый — `{ref}.0.path`{newest}")

    return said + ". ".join(ways)


# Filters that give the list they got (in another order, or less of it), and one item of it.
_SAME_LIST = {"sort", "reverse", "unique", "list"}
_ONE_ITEM = {"first", "last"}


def _referenced(value: Any, outputs: dict[str, dict[str, Any] | None]) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
    """`files.output.files.0.path` as the whole value: the reference, the schema of what
    it points at, the schema's $defs. `(files.output.files | sort(attribute='modified') |
    last).path` too. None when it is anything else (text around it, another filter, a
    variable) or what it points at has no schema."""
    expr = templating.single_expression(value)
    if expr is None:
        return None

    try:
        node = templating.make_env().parse("{{ " + expr + " }}").body[0].nodes[0]

    except Exception:
        return None  # check_syntax reports it

    found = _schema_at(node, outputs)

    return (expr, *found) if found else None


def _schema_at(node: nodes.Node, outputs: dict[str, dict[str, Any] | None]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The schema of what an expression gives, and its $defs; None where it cannot be told."""
    if isinstance(node, nodes.Filter):
        inner = _schema_at(node.node, outputs) if node.node is not None and node.name in _SAME_LIST | _ONE_ITEM else None
        if inner is None or _resolve(*inner).get("type") != "array":
            return None

        items = _resolve(*inner).get("items")
        if node.name in _SAME_LIST:
            return inner

        return (items, inner[1]) if isinstance(items, dict) else None

    if isinstance(node, nodes.Getattr):
        field: Any = node.attr
    elif isinstance(node, nodes.Getitem) and isinstance(node.arg, nodes.Const) and isinstance(node.arg.value, (str, int)):
        field = node.arg.value
    else:
        return None

    # `<step>.output`: where every reference starts.
    if isinstance(node.node, nodes.Name):
        schema = outputs.get(node.node.name) if field == "output" else None
        return (schema, schema.get("$defs", {})) if schema is not None else None

    inner = _schema_at(node.node, outputs)
    if inner is None:
        return None

    at, defs = _resolve(*inner), inner[1]
    if isinstance(field, int):
        at = at.get("items") if at.get("type") == "array" else None
    elif at.get("properties"):
        at = at["properties"].get(field)
    else:
        at = at.get("additionalProperties")

    # Free-form, or a field that is not there (_check_output_refs says so).
    return (at, defs) if isinstance(at, dict) else None


def _names_files(ref: str, node: dict[str, Any], defs: dict[str, Any]) -> bool:
    """What a text tool refuses at the run (llm.*, internal_tools/llm/inputs.py), told
    from the schema: a `path`, or a listing — items with a path and no text of their own."""
    node = _resolve(node, defs)

    def is_listing(items: Any) -> bool:
        fields = _resolve(items, defs).get("properties") or {} if isinstance(items, dict) else {}
        return "path" in fields and "text" not in fields

    if node.get("type") == "string":
        return re.split(r"[.\[]", ref)[-1].strip("'\"] ") == "path"

    if node.get("type") == "array":
        return is_listing(node.get("items"))

    # A step's whole result: its text is text (a read document), a list of files is not.
    fields = node.get("properties") or {}
    return "text" not in fields and any(_resolve(f, defs).get("type") == "array" and is_listing(_resolve(f, defs).get("items")) for f in fields.values())


def _types(node: dict[str, Any], defs: dict[str, Any]) -> set[str]:
    """JSON types a schema allows; empty — any (nothing said, or too loose to tell)."""
    ref = node.get("$ref", "")
    if ref.startswith("#/$defs/"):
        node = defs.get(ref.split("/")[-1], {})

    options = node.get("anyOf") or node.get("oneOf")
    if options:
        each = [_types(option, defs) if isinstance(option, dict) else set() for option in options]
        return set().union(*each) if all(each) else set()

    kind = node.get("type")
    kinds = set(kind) if isinstance(kind, list) else {kind} if isinstance(kind, str) else set()
    if not kinds and node.get("properties"):
        kinds = {"object"}

    # A whole number is a number, and where a number is asked a whole one will do.
    return kinds | {"integer", "number"} if kinds & {"integer", "number"} else kinds


def _words(kinds: set[str]) -> str:
    return " или ".join(dict.fromkeys(_TYPE_WORDS.get(kind, kind) for kind in sorted(kinds)))


def _type_hint(ref: str, got: set[str], wanted: set[str], node: dict[str, Any], defs: dict[str, Any]) -> str:
    """What to write instead, for the mix-ups that happen."""
    if "array" in got and "string" in wanted:
        fields = sorted(_resolve(node.get("items") or {}, defs).get("properties") or {})
        one = f"`{ref}.0.<поле>` (поля элемента: {fields})" if fields else f"`{ref}.0`"
        return f". Один элемент — {one}; каждый по очереди — шагом foreach по этому списку"

    if "object" in got and "string" in wanted and node.get("properties"):
        return f". Возьми его поле: есть {sorted(node['properties'])}"

    if got & {"number", "integer"} and "string" in wanted:
        return f". Как текст — `{{{{ {ref} | string }}}}`"

    if "array" in wanted and "array" not in got:
        return f'. Список из одного значения — ["{{{{ {ref} }}}}"]'

    return ""


_TEMPLATE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.S)


def _check_foreach_refs(step: Step, foreachs: dict[str, list[str]], where: str, errors: list[str]) -> None:
    """A foreach's result is `<id>.output`, a list of {<as>: item, <step id>: its result}:
    `{% for r in sort %}` (no .output) and `r.move.output.path` (a step's result there is
    under its id, not under .output) pass every other check and fail at the run."""
    texts = [step.when or "", step.foreach or "", *_strings(step.args)]

    for text in texts:
        for template in _TEMPLATE.findall(text):
            # A filter called as the step is (`| sort(attribute=…)` beside a foreach `sort`) is not the step.
            names_only = re.sub(r"\|\s*[A-Za-z_]\w*", "|", template)

            for foreach_id, children in foreachs.items():
                if re.search(rf"(?<![\w.]){foreach_id}\b(?!\.output)", names_only):
                    errors.append(
                        f"{where}: `{foreach_id}` — шаг foreach, его результат — `{foreach_id}.output` (список); "
                        f"например {{% for r in {foreach_id}.output %}}"
                    )

                for child in children[1:]:
                    if re.search(rf"[.'\"]{child}\.output\b", template):
                        errors.append(
                            f"{where}: в результате foreach `{foreach_id}` результат шага `{child}` лежит прямо под его id: "
                            f"`r.{child}.<поле>`, без `.output`"
                        )

        for foreach_id, field in _item_fields(text, foreachs):
            known = [*foreachs[foreach_id], "error"]
            if field not in known:
                errors.append(f"{where}: у элемента результата foreach `{foreach_id}` нет поля `{field}`: есть {known}")


def _item_fields(text: str, foreachs: dict[str, list[str]]) -> list[tuple[str, str]]:
    """`r.move` in `{% for r in sort.output %}`: which foreach, which field of its item."""
    if not templating.has_template(text):
        return []

    try:
        tree = templating.make_env().parse(text)

    except Exception:
        return []  # check_syntax reports it

    found = []
    for loop in tree.find_all(nodes.For):
        source = loop.iter
        if not (isinstance(source, nodes.Getattr) and source.attr == "output" and isinstance(source.node, nodes.Name) and source.node.name in foreachs):
            continue
        if not isinstance(loop.target, nodes.Name):
            continue

        for node in loop.find_all(nodes.Getattr):
            if isinstance(node.node, nodes.Name) and node.node.name == loop.target.name:
                found.append((source.node.name, node.attr))

    return found


def _strings(value: Any) -> list[str]:
    """The strings that may refer to other steps."""
    return [s for s in strings_in(value) if templating.has_template(s) or ".output" in s]


def _resolve(node: dict[str, Any] | bool, defs: dict[str, Any]) -> dict[str, Any]:
    # `true` (anything) in a schema a person or the chat wrote: nothing more to check.
    if not isinstance(node, dict):
        return {}

    ref = node.get("$ref", "")
    if ref.startswith("#/$defs/"):
        return defs.get(ref.split("/")[-1], {})

    if "anyOf" in node:
        for option in node["anyOf"]:
            resolved = _resolve(option, defs)
            if resolved.get("properties"):
                return resolved

    return node


def _check_names(names: set[str], visible: set[str], where: str, errors: list[str]) -> None:
    unknown = names - visible
    if unknown:
        errors.append(
            f"{where}: ссылки на {sorted(unknown)} недоступны здесь; можно ссылаться на переменные "
            f"и на шаги выше: {sorted(visible - templating.SCOPE_NAMES)}"
        )


def _contains_template(value: Any) -> bool:
    if isinstance(value, str):
        return templating.has_template(value)

    if isinstance(value, list):
        return any(_contains_template(v) for v in value)

    if isinstance(value, dict):
        return any(_contains_template(v) for v in value.values())

    return False


def _pydantic_error(err: dict[str, Any]) -> str:
    loc = ".".join(str(p) for p in err.get("loc", ()))
    return f"{loc or 'spec'}: {err.get('msg')}"

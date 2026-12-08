"""Templates inside Task specs: `{{ week_start }}`, `{{ files.output.files }}`,
`{{ today | start_of_prev_week }}`. Shared by the compiler (validation) and the
runner (execution) so both read the language the same way.

A string that is exactly one `{{ expr }}` evaluates to the native value (a list
stays a list); anything else renders to a string."""

from __future__ import annotations

import inspect
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from types import GeneratorType
from typing import Any

from jinja2 import StrictUndefined, TemplateError, TemplateRuntimeError, Undefined, meta
from jinja2.sandbox import SandboxedEnvironment

from common.utils import parse_number


_SINGLE_EXPR = re.compile(r"^\s*\{\{(?P<expr>.*?)\}\}\s*$", re.DOTALL)

# Names a template may use besides variables and steps: what the runner puts into every
# run (today, now) and Jinja's own globals. Nothing else exists at run time.
BUILTIN_NAMES = {"today", "now", "loop", "range", "dict", "lipsum", "cycler", "joiner", "namespace"}
# What an expression may use anywhere: not `loop`, which is there only inside a
# `{% for %}` of the same template (a `when: loop.index > 1` failed at the run).
SCOPE_NAMES = BUILTIN_NAMES - {"loop"}


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    # As commands give dates (2026-10-25), and as people and documents write them
    # (25.10.2026).
    text = str(value).strip()
    for parse in (lambda t: date.fromisoformat(t[:10]), lambda t: datetime.strptime(t[:10], "%d.%m.%Y").date()):
        try:
            return parse(text)
        except ValueError:
            pass

    raise ValueError(f"«{shorten(text)}» — не дата: нужна дата вида 2026-10-25 или 25.10.2026")


def start_of_week(value: Any) -> date:
    d = _as_date(value)
    return d - timedelta(days=d.weekday())


def end_of_week(value: Any) -> date:
    return start_of_week(value) + timedelta(days=6)


def start_of_prev_week(value: Any) -> date:
    return start_of_week(value) - timedelta(days=7)


def end_of_prev_week(value: Any) -> date:
    return start_of_week(value) - timedelta(days=1)


def start_of_month(value: Any) -> date:
    return _as_date(value).replace(day=1)


def end_of_month(value: Any) -> date:
    first_next = (start_of_month(value) + timedelta(days=32)).replace(day=1)
    return first_next - timedelta(days=1)


def start_of_prev_month(value: Any) -> date:
    return start_of_month(start_of_month(value) - timedelta(days=1))


def end_of_prev_month(value: Any) -> date:
    return start_of_month(value) - timedelta(days=1)


def add_days(value: Any, days: int) -> date:
    return _as_date(value) + timedelta(days=int(days))


def format_date(value: Any, fmt: str = "%d.%m.%Y") -> str:
    """A date, or a moment with its time (`now`): `%H:%M` stays meaningful for those."""
    if isinstance(value, datetime):
        return value.strftime(fmt)

    return _as_date(value).strftime(fmt)


def format_number(value: Any, decimals: int = 0) -> str:
    """1435500.0 → «1 435 500» (Russian grouping with a non-breaking space)."""
    # As a table writes it: «1 234,50», «−200», «12,5%» (common/utils.parse_number).
    try:
        number = parse_number(value)

    except ValueError:
        raise ValueError(f"«{shorten(str(value))}» — не число") from None

    if number is None:
        raise ValueError(f"«{shorten(str(value))}» — не число")

    # Money rounds half up, from the number as written: 2.675 is 2,68 (a float holds
    # 2.67499…, and Python rounds halves to even).
    from decimal import ROUND_HALF_UP, Decimal

    exact = Decimal(repr(number)).quantize(Decimal(1).scaleb(-int(decimals)), rounding=ROUND_HALF_UP)
    text = f"{exact:,.{int(decimals)}f}".replace(",", "\u00a0")

    return text.replace(".", ",") if decimals else text


FILTERS = {
    "start_of_week": start_of_week,
    "end_of_week": end_of_week,
    "start_of_prev_week": start_of_prev_week,
    "end_of_prev_week": end_of_prev_week,
    "start_of_month": start_of_month,
    "end_of_month": end_of_month,
    "start_of_prev_month": start_of_prev_month,
    "end_of_prev_month": end_of_prev_month,
    "add_days": add_days,
    "format_date": format_date,
    "format_number": format_number,
}

# Filters that only change how a value is printed (ours and Jinja's own): a card names
# the value without them.
PRINTING = {"format_date", "format_number", "round", "trim", "string", "int", "float", "upper", "lower", "title", "default", "join"}


def describe_filters() -> str:
    """The filters as a model reads them: `add_days(days)`, `format_date(fmt='%d.%m.%Y')`."""
    def one(name: str, fn) -> str:
        params = list(inspect.signature(fn).parameters.values())[1:]
        args = ", ".join(p.name if p.default is p.empty else f"{p.name}={p.default!r}" for p in params)
        return f"{name}({args})" if params else name

    return ", ".join(one(name, fn) for name, fn in FILTERS.items())


class _Env(SandboxedEnvironment):
    """`x.items` is the field of a result named so, not the dict's method: commands and
    extracted data have fields called items, keys, values."""

    def getattr(self, obj: Any, attribute: str) -> Any:
        if isinstance(obj, dict) and attribute in obj:
            return obj[attribute]

        return super().getattr(obj, attribute)


def make_env() -> SandboxedEnvironment:
    env = _Env(undefined=StrictUndefined, autoescape=False)
    env.filters.update(FILTERS)

    return env


_ENV = make_env()


def has_template(value: Any) -> bool:
    return isinstance(value, str) and ("{{" in value or "{%" in value)


def single_expression(text: Any) -> str | None:
    """The expression of a string that is one `{{ … }}` and nothing else: such a string is
    given as the expression's value (a list stays a list), not as text."""
    match = _SINGLE_EXPR.match(text) if has_template(text) else None

    return match.group("expr").strip() if match and "{{" not in match.group("expr") else None


def render(value: Any, ctx: dict[str, Any]) -> Any:
    """Render templates anywhere inside a JSON-like value."""
    if isinstance(value, str):
        return render_str(value, ctx)

    if isinstance(value, list):
        return [render(item, ctx) for item in value]

    if isinstance(value, dict):
        return {key: render(item, ctx) for key, item in value.items()}

    return value


def render_str(text: str, ctx: dict[str, Any]) -> Any:
    if not has_template(text):
        return text

    match = _SINGLE_EXPR.match(text)
    if match and "{{" not in match.group("expr"):
        # `| map('format_date')` is lazy: its filter runs only as the list is made.
        with _as_template_error():
            return jsonable_lazy(evaluate(match.group("expr"), ctx))

    with _as_template_error():
        return _ENV.from_string(text).render(ctx)


def evaluate(expr: str, ctx: dict[str, Any]) -> Any:
    """Evaluate a bare expression; `{{ … }}` around it is tolerated. A name or field
    that is not there is an error, as it is in a rendered string. A lazy result (`| map`,
    `| select`, `range`) is a list: a foreach goes over it, a `when` of nothing selected
    is false — a generator is neither a list nor ever false."""
    match = _SINGLE_EXPR.match(expr)
    if match:
        expr = match.group("expr")

    with _as_template_error():
        value = _ENV.compile_expression(expr.strip(), undefined_to_none=False)(**ctx)
        if isinstance(value, Undefined):
            value._fail_with_undefined_error()

        return jsonable_lazy(value)


@contextmanager
def _as_template_error():
    """A filter that fails on its value (format_date on «abc», int on a list) fails the
    template, as a missing name does: whoever renders it catches TemplateError only, and
    anything else would take down the whole run instead of the step."""
    try:
        yield

    except TemplateError:
        raise

    except Exception as e:
        raise TemplateRuntimeError(str(e) or type(e).__name__) from e


def shorten(text: str, limit: int = 60) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def referenced_names(value: Any) -> set[str]:
    """Top-level names a template reads (`files` in `{{ files.output }}`); templates
    that do not compile contribute nothing (check_syntax reports them)."""
    names: set[str] = set()

    if isinstance(value, str) and has_template(value):
        try:
            names |= meta.find_undeclared_variables(_ENV.parse(value))

        except TemplateError:
            pass

    elif isinstance(value, list):
        for item in value:
            names |= referenced_names(item)

    elif isinstance(value, dict):
        for item in value.values():
            names |= referenced_names(item)

    return names


def expression_names(expr: str) -> set[str]:
    return referenced_names(_as_template(expr))


def check_syntax(value: Any) -> list[str]:
    """Compile every template: parsing alone misses unknown filters and tests."""
    errors: list[str] = []

    if isinstance(value, str) and has_template(value):
        try:
            _ENV.from_string(value)

        except TemplateError as e:
            hint = f". Доступные фильтры дат: {', '.join(FILTERS)}" if "filter" in str(e).lower() else ""
            errors.append(f"{value!r}: {e}{hint}")

    elif isinstance(value, list):
        for item in value:
            errors += check_syntax(item)

    elif isinstance(value, dict):
        for item in value.values():
            errors += check_syntax(item)

    return errors


def check_expression(expr: str) -> list[str]:
    template = _as_template(expr)

    # «{{ {{ totals.output.rows }} > 0 }}»: the parser's own words for it name no cause.
    inner = template[2:-2]
    if "{{" in inner or "}}" in inner:
        plain = " ".join(inner.replace("{{", " ").replace("}}", " ").split())
        return [f"{expr!r}: это одно выражение — имена в нём пишутся без своих {{{{ }}}}: {plain!r}"]

    return check_syntax(template)


def _as_template(expr: str) -> str:
    match = _SINGLE_EXPR.match(expr)
    body = match.group("expr") if match else expr

    return "{{ " + body.strip() + " }}"


def jsonable_lazy(value: Any) -> Any:
    """Materialize a lazy Jinja result so it can be reused and serialized."""
    if isinstance(value, (GeneratorType, map, filter, range)):
        return list(value)

    return value


def jsonable(value: Any) -> Any:
    """Dates become ISO strings and lazy sequences (`map`, `select` results are
    generators in Jinja) become lists before a value leaves the runner."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()

    # A field not there, inside a list or dict the expression made.
    if isinstance(value, Undefined):
        with _as_template_error():
            value._fail_with_undefined_error()

    if isinstance(value, (GeneratorType, map, filter, tuple)):
        with _as_template_error():
            return [jsonable(item) for item in value]

    if isinstance(value, list):
        return [jsonable(item) for item in value]

    if isinstance(value, dict):
        return {key: jsonable(item) for key, item in value.items()}

    return value


__all__ = [
    "BUILTIN_NAMES",
    "SCOPE_NAMES",
    "check_expression",
    "check_syntax",
    "evaluate",
    "expression_names",
    "has_template",
    "jsonable",
    "referenced_names",
    "render",
    "render_str",
]

"""Deterministic totals over spreadsheet rows: the LLM never adds numbers up."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from pydantic import BaseModel, Field, model_validator

from common.tools import ToolContext, ToolError, ToolInput, ToolOutput, tool
from common.tools.refs import FileRefs, file_refs
from common.utils import parse_number
from internal_tools.xlsx.sheets import read_sheet

# A row of totals the table already has («Итого», «Всего»): summed again it would count
# everything twice. The word alone («Итого», «ИТОГО:») is one for sure; with more after it
# («Итого по месяцу», «Всего: 3 позиции», «Total for Q3») it may be a client too («Всего
# за 99») — such a row is a total if its numbers are the sum of the rows above it. Not
# «Total Logistics LLC», «Итого-Сервис», «Итог.Ру»: names.
_WORD = r"^\s*(?:итого|всего|итог|total|grand total)"
# The word, with what totals carry after it: a unit («ИТОГО (руб.)», «Итого, руб.»), what
# is to pay («Итого к оплате», «Итого с НДС», «без НДС»); and «в т.ч. НДС 20%» — a part of
# the total, not a row of data either.
_TOTAL_SURE = re.compile(
    _WORD + r"(?:\s*[:.]?\s*(?:\([^)]*\))?\s*[:.]?|\s*,\s*(?:руб\.?|р\.|₽|rub|usd|eur|\$|€)\s*\.?|"
    r"\s+(?:к\s+оплате|с\s+ндс|без\s+ндс|с\s+учетом|с\s+учётом|включая|due|incl\.?|excl\.?)\b.*)\s*$"
    r"|^\s*(?:в\s+т\.?\s*ч\.?|в\s+том\s+числе|including)\b",
    re.IGNORECASE,
)
# How many of the left-out total rows are named in the output.
_SKIPPED_SHOWN = 20
_TOTAL_MAYBE = re.compile(_WORD + r"(?:\s*:\s*\S|\s+(?:по|за|for|of)\b)", re.IGNORECASE)


class Where(BaseModel):
    """One condition on a row; text is compared without regard to case and extra spaces."""
    column: str = Field(description="Колонка")
    equals: str | None = Field(default=None, description="Значение равно этому")
    not_equals: str | None = Field(default=None, description="Значение не равно этому")
    contains: str | None = Field(default=None, description="Значение содержит этот текст")

    @model_validator(mode="after")
    def _one(self):
        given = [name for name in ("equals", "not_equals", "contains") if getattr(self, name) is not None]
        if len(given) != 1:
            raise ValueError(f"в условии по «{self.column}» нужно ровно одно из equals, not_equals, contains")
        return self


    def holds(self, row: dict[str, Any]) -> bool:
        value = _key(row.get(self.column)).casefold() if row.get(self.column) not in (None, "") else ""
        if self.equals is not None:
            return value == _key(self.equals).casefold()
        if self.not_equals is not None:
            return value != _key(self.not_equals).casefold()
        return _key(self.contains).casefold() in value


class Input(ToolInput):
    inputs: FileRefs
    where: list[Where] = Field(
        default_factory=list,
        description="Считать только строки, где выполнены все условия, например [{\"column\": \"Статус\", \"equals\": \"не оплачен\"}]",
    )
    sum_columns: list[str] = Field(default_factory=list, description="Колонки, которые нужно просуммировать")
    group_by: str | None = Field(default=None, description="Колонка для группировки (например, Клиент)")
    top_n: int | None = Field(default=None, ge=1, description="Оставить N групп с наибольшей суммой первой из sum_columns")
    sheet: str | None = Field(default=None, description="Лист; по умолчанию первый")
    header_row: int = Field(default=1, ge=1, description="Номер строки с заголовками (если над таблицей есть название)")
    delimiter: str | None = Field(default=None, description="Разделитель CSV: «;», «,», «tab» или «|»; по умолчанию угадывается")
    skip_totals: bool = Field(default=True, description="Не считать строки итогов самой таблицы («Итого», «Всего»); какие исключены — в skipped_rows")


class Group(BaseModel):
    key: str
    count: int
    sums: dict[str, float]


class Output(ToolOutput):
    files: int
    rows: int
    totals: dict[str, float]
    groups: list[Group]
    # Rows of totals the tables had («Итого»): left out of the sums, and which they were.
    total_rows_skipped: int = 0
    skipped_rows: list[str] = Field(default_factory=list)
    # Rows the `where` conditions left out.
    rows_filtered_out: int = 0


@tool(
    name="xlsx.aggregate",
    title="Посчитать итоги по таблицам",
    card="Посчитать итоги: суммы {sum_columns}, группировка «{group_by}», топ {top_n}",
    description=(
        "Compute exact totals over the rows of one or more spreadsheets: row count, sums of columns, "
        "optional group-by with per-group counts and sums, optional top-N groups. Rows of totals the table has "
        "(«Итого», «Всего») are left out and listed in skipped_rows (skip_totals=false counts them). `where` keeps only "
        "the rows that match (e.g. status «не оплачен»). Use this for any numbers in a report instead of asking the LLM to add them up."
    ),
    confirm=False,
)
async def aggregate(inp: Input, ctx: ToolContext) -> Output:
    paths = [ctx.read_path(ref) for ref in file_refs(inp.inputs)]
    if not paths:
        raise ToolError("Нет файлов для подсчёта: в inputs нужен путь таблицы или список файлов, а не её строки (rows)")

    wanted = [*inp.sum_columns, *([inp.group_by] if inp.group_by else []), *(w.column for w in inp.where)]
    rows: list[dict[str, Any]] = []
    skipped: list[str] = []
    filtered = 0
    sources: list[tuple[str, list[dict[str, Any]]]] = []

    for path in paths:
        if not path.is_file():
            raise ToolError(f"Файл `{ctx.to_ref(path)}` не найден")

        header, file_rows = await asyncio.to_thread(_read_rows, path, inp.sheet, inp.header_row, inp.delimiter)

        # Every file: a column named a little differently in one of them would count as 0.
        missing = [c for c in wanted if c not in header]
        if file_rows and missing:
            raise ToolError(f"В `{ctx.to_ref(path)}` нет колонок {missing}; есть: {header}")

        # A file's totals add up its own rows, before any filter: «Итого» has no status.
        kept = _without_totals(file_rows, inp.group_by, inp.sum_columns) if inp.skip_totals else file_rows
        skipped += [_label(row) for row in file_rows if not any(row is k for k in kept)]
        matching = [row for row in kept if all(w.holds(row) for w in inp.where)]
        filtered += len(kept) - len(matching)
        kept = matching
        rows += kept
        sources.append((ctx.to_ref(path), kept))

    # The first row all text where numbers are summed: the header is likely lower down.
    if rows and inp.sum_columns and all(_is_text(rows[0].get(c)) for c in inp.sum_columns):
        raise ToolError(
            f"В первой строке под заголовками в {inp.sum_columns} не числа: {[rows[0].get(c) for c in inp.sum_columns]}. "
            "Если над таблицей есть название, укажи header_row — номер строки с заголовками"
        )

    # A cell that is not a number, named where it is: with several files «'Q3' не число»
    # does not say which.
    for ref, file_rows in sources:
        for row in file_rows:
            for column in inp.sum_columns:
                try:
                    _number(row.get(column), column)

                except ToolError as e:
                    raise ToolError(f"{e}: файл `{ref}`, строка {_label(row)}") from e

    totals = {column: sum(_number(row.get(column), column) for row in rows) for column in inp.sum_columns}

    groups: list[Group] = []
    if inp.group_by:
        # «ООО Ромашка» and «ООО  Ромашка » are one client: spaces and case are not a name.
        buckets: dict[str, tuple[str, list[dict[str, Any]]]] = {}
        for row in rows:
            key = _key(row.get(inp.group_by))
            buckets.setdefault(key.casefold(), (key, []))[1].append(row)

        groups = [
            Group(key=key, count=len(items), sums={c: sum(_number(r.get(c), c) for r in items) for c in inp.sum_columns})
            for key, items in buckets.values()
        ]

        if inp.sum_columns:
            groups.sort(key=lambda g: g.sums[inp.sum_columns[0]], reverse=True)

        if inp.top_n:
            groups = groups[: inp.top_n]

    return Output(
        files=len(paths),
        rows=len(rows),
        totals=totals,
        groups=groups,
        total_rows_skipped=len(skipped),
        skipped_rows=skipped[:_SKIPPED_SHOWN],
        rows_filtered_out=filtered,
    )


def _read_rows(path, sheet: str | None, header_row: int, delimiter: str | None = None) -> tuple[list[str], list[dict[str, Any]]]:
    """The file's header and its rows."""
    header, values = read_sheet(path, sheet, header_row, delimiter)

    return header, [dict(zip(header, row)) for row in values]


def _without_totals(rows: list[dict[str, Any]], group_by: str | None, columns: list[str]) -> list[dict[str, Any]]:
    """The rows but the table's own totals: a sure one by its word, a maybe one when its
    numbers are the sum of the rows since the last total, or of all the rows above."""
    kept: list[dict[str, Any]] = []
    since: list[dict[str, Any]] = []

    for row in rows:
        kind = _total_kind(row, group_by)
        if kind == "sure" or (kind == "maybe" and (_adds_up(row, since, columns) or _adds_up(row, kept, columns))):
            since = []
            continue

        kept.append(row)
        since.append(row)

    return kept


def _total_kind(row: dict[str, Any], group_by: str | None) -> str | None:
    """By the row's label only: its group, else (the group empty, «Итого» in the date
    column) its first text cell. A label that is just a total («Итого», «ИТОГО (руб.)»,
    «Итого к оплате», «в т.ч. НДС») — sure; with more after it («Итого по месяцу», «Всего:
    3») — maybe. A comment further on («в т.ч. НДС 200», «Всего: 2 поставки» beside the
    client) says nothing about the row: taken for a total, it dropped a real one."""
    texts = [v for v in row.values() if isinstance(v, str) and v.strip()]
    group = row.get(group_by) if group_by else None
    label = group if isinstance(group, str) and group.strip() else next(iter(texts), None)
    if not isinstance(label, str):
        return None

    if _TOTAL_SURE.match(label):
        return "sure"

    return "maybe" if _TOTAL_MAYBE.match(label) else None


def _is_total(row: dict[str, Any], group_by: str | None) -> bool:
    """A row whose label reads as a total (whether its numbers agree aside)."""
    return _total_kind(row, group_by) is not None


def _adds_up(row: dict[str, Any], above: list[dict[str, Any]], columns: list[str]) -> bool:
    """Its numbers are the sums of `above` in every summed column it has a number in; with
    none to compare (no summed columns, all empty) the word decides."""
    compared = False

    for column in columns:
        value = row.get(column)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue

        try:
            mine, theirs = _number(value, column), sum(_number(r.get(column), column) for r in above)

        except ToolError:
            return False

        if abs(mine - theirs) > 0.005 * max(1.0, abs(theirs)):
            return False
        compared = True

    return compared or not columns


def _key(value: Any) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return "—"

    return " ".join(str(value).split())


def _number(value: Any, column: str = "") -> float:
    """An empty cell adds nothing; text that is not a number is an error, not a 0."""
    try:
        return parse_number(value) or 0.0

    except ValueError as e:
        raise ToolError(f"Значение {value!r} в колонке «{column}» не число") from e


def _label(row: dict[str, Any]) -> str:
    """A row as a person finds it in the file: by its first text, else its first value."""
    values = [v for v in row.values() if v not in (None, "")]
    label = next((v for v in values if isinstance(v, str)), values[0] if values else "—")

    return f"«{' '.join(str(label).split())[:60]}»"


def _is_text(value: Any) -> bool:
    """Something written there, and not a number."""
    try:
        parse_number(value)
        return False

    except ValueError:
        return True

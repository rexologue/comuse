from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any

from pydantic import Field

from common.tools import ToolContext, ToolError, ToolInput, ToolOutput, tool
from common.tools.fields import WorkspacePath
from internal_tools.xlsx.sheets import csv_delimiter, read_sheet


class ReadInput(ToolInput):
    path: WorkspacePath = Field(description="Файл .xlsx или .csv")
    sheet: str | None = Field(default=None, description="Лист; по умолчанию первый")
    header_row: int = Field(default=1, ge=1, description="Номер строки с заголовками")
    max_rows: int = Field(default=1000, ge=1, le=50000, description="Сколько строк данных вернуть")
    offset: int = Field(default=0, ge=0, description="Сколько строк данных пропустить: следующая часть — с next_offset прошлого вызова")
    delimiter: str | None = Field(default=None, description="Разделитель CSV: «;», «,», «tab» или «|»; по умолчанию — тот, при котором у строк одинаковое число колонок")


class ReadOutput(ToolOutput):
    columns: list[str]
    rows: list[dict[str, Any]]
    total_rows: int
    # Where the next part starts; null — this part reaches the end.
    next_offset: int | None = None
    # The separator a CSV was read with (null — not a CSV): if the columns look wrong, name another.
    delimiter: str | None = None


@tool(
    name="xlsx.read_table",
    title="Прочитать таблицу Excel",
    card="Прочитать таблицу из «{path}»",
    description=(
        "Read an Excel sheet (or a CSV) as a list of row objects keyed by the header row; merged cells hold "
        "their value in every row they cover, columns with the same header get «(2)». A long table is read in "
        "parts: offset, max_rows; next_offset — where the next part starts (null: no more). A CSV's separator is "
        "guessed (said in `delimiter`); name it if the columns come out wrong."
    ),
    confirm=False,
)
async def read_table(inp: ReadInput, ctx: ToolContext) -> ReadOutput:
    path = ctx.read_path(inp.path)
    if not path.is_file():
        raise ToolError(f"Файл `{inp.path}` не найден")

    return await asyncio.to_thread(_read, path, inp)


def _read(path, inp: ReadInput) -> ReadOutput:
    columns, values = read_sheet(path, inp.sheet, inp.header_row, inp.delimiter)
    end = inp.offset + inp.max_rows
    rows = [{columns[i]: _jsonable(v) for i, v in enumerate(row) if i < len(columns)} for row in values[inp.offset : end]]
    separator = csv_delimiter(path, inp.delimiter) if path.suffix.lower() in (".csv", ".tsv", ".txt") else None

    return ReadOutput(
        columns=columns, rows=rows, total_rows=len(values), next_offset=end if end < len(values) else None,
        delimiter="tab" if separator == "\t" else separator,
    )


def _jsonable(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()

    return value

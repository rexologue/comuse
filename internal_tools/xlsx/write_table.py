from __future__ import annotations

import asyncio
import re
from typing import Any

from pydantic import Field

from common.tools import ToolContext, ToolError, ToolInput, ToolOutput, tool


class WriteInput(ToolInput):
    rows: list[dict[str, Any]] = Field(description="Строки таблицы")
    columns: list[str] | None = Field(default=None, description="Порядок колонок; по умолчанию из первой строки")
    output_name: str = Field(default="table.xlsx")
    sheet: str = Field(default="Лист1")


class WriteOutput(ToolOutput):
    path: str
    rows: int


@tool(
    name="xlsx.write_table",
    title="Сохранить таблицу Excel",
    card="Сохранить таблицу в «{output_name}»",
    description="Write rows into a new .xlsx file under data:outputs; returns its path.",
    confirm=False,
)
async def write_table(inp: WriteInput, ctx: ToolContext) -> WriteOutput:
    path = ctx.output_path(inp.output_name, suffix=".xlsx")

    await asyncio.to_thread(_write, path, inp)

    return WriteOutput(path=ctx.to_ref(path), rows=len(inp.rows))


def _write(path, inp: WriteInput) -> None:
    from openpyxl import Workbook

    # Every row's keys, in the order they first come: a field only some rows have is a column too.
    columns = inp.columns or list(dict.fromkeys(key for row in inp.rows for key in row))

    workbook = Workbook()
    sheet = workbook.active
    # Excel refuses []:*?/\ in a sheet's name and more than 31 characters.
    sheet.title = re.sub(r"[\[\]:*?/\\]", "_", inp.sheet)[:31] or "Лист1"
    sheet.append([_cell(c, "заголовок") for c in columns])
    _as_text(sheet)

    for i, row in enumerate(inp.rows, start=1):
        sheet.append([_cell(row.get(c), f"строка {i}, колонка «{c}»") for c in columns])
        _as_text(sheet)

    workbook.save(str(path))


def _cell(value, where: str):
    """A value as a cell holds it: text without the characters Excel refuses (a vertical
    tab from Word), never a list or a set of fields."""
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    if isinstance(value, (list, dict)):
        raise ToolError(f"{where}: {'список' if isinstance(value, list) else 'набор полей'}, а ячейка держит одно значение — дай строку или число")

    return ILLEGAL_CHARACTERS_RE.sub(" ", value) if isinstance(value, str) else value


def _as_text(sheet) -> None:
    """Text that starts with «=» stays text: a subject «=HYPERLINK("https://…")» from a
    letter, written as a formula, would be a live link in the file the user opens."""
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str) and cell.value.startswith("="):
            cell.data_type = "s"

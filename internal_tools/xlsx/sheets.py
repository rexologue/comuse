"""A sheet as people make them, read into a header and rows: shared by xlsx.read_table
and xlsx.aggregate so that both see the same table.

- A merged cell holds its value in every cell it covers (a region over three rows
  is the region of each of them), not in the first one only — but a number merged over
  several rows only in its first row: one amount of 1000 over three rows is 1000, not
  3000, in the totals.
- Columns with the same header are «Сумма», «Сумма (2)»: a later one does not hide an
  earlier one.
- The header is the row the caller names (a title above the table is common).
- CSV: the separator the caller names, else the one (`;` `,` tab `|`) that gives most of
  the first lines the same number of columns — not csv.Sniffer, which took «Сумма, руб.»
  in a `;` file for a comma one; the encoding as common.utils.decode_text finds it.
- A row longer than the header keeps its cells, under col_N: nothing is dropped unseen.
- A file that is not a table says so, not as a ZipFile error."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path
from typing import Any

from common.tools import ToolError
from common.utils import decode_text


# A workbook bigger than this is read without its merged cells: openpyxl keeps a whole
# workbook in memory to know them.
_FULL_READ_BYTES = 20 * 2**20


# What a caller may name as the separator, and what it is.
DELIMITERS = {";": ";", ",": ",", "\t": "\t", "tab": "\t", "|": "|"}


def read_sheet(
    path: Path, sheet: str | None = None, header_row: int = 1, delimiter: str | None = None,
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """The header (unique names) and the rows below it, empty rows left out."""
    suffix = path.suffix.lower()

    if suffix == ".xls":
        raise ToolError(f"«{path.name}» — старый формат Excel (.xls): сохраните его как .xlsx")

    if suffix in (".csv", ".tsv", ".txt"):
        values = _csv_rows(path, delimiter)
    else:
        values = _xlsx_rows(path, sheet)

    values = values[header_row - 1 :]
    if not values:
        raise ToolError(f"В «{path.name}» нет строки {header_row}: лист пустой или короче")

    rows = [row for row in values[1:] if any(v not in (None, "") for v in row)]
    width = max([len(values[0]), *(len(row) for row in rows)])

    return unique_columns(tuple(values[0]) + (None,) * (width - len(values[0]))), rows


def unique_columns(header: tuple[Any, ...] | list[Any]) -> list[str]:
    seen: dict[str, int] = {}
    columns = []

    for i, cell in enumerate(header):
        name = " ".join(str(cell).split()) if cell not in (None, "") else f"col_{i + 1}"
        seen[name] = seen.get(name, 0) + 1
        columns.append(name if seen[name] == 1 else f"{name} ({seen[name]})")

    return columns


def _xlsx_rows(path: Path, sheet: str | None) -> list[tuple[Any, ...]]:
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    full = path.stat().st_size <= _FULL_READ_BYTES

    try:
        workbook = load_workbook(str(path), read_only=not full, data_only=True)

    except (zipfile.BadZipFile, InvalidFileException, KeyError, OSError) as e:
        raise ToolError(f"«{path.name}» — не таблица Excel (.xlsx), прочитать её нельзя") from e

    # read_only keeps the file open until close(): on a Windows share an open file is locked.
    try:
        try:
            worksheet = workbook[sheet] if sheet else workbook.worksheets[0]

        except KeyError as e:
            raise ToolError(f"В «{path.name}» нет листа «{sheet}»; есть: {workbook.sheetnames}") from e

        rows = [list(row) for row in worksheet.iter_rows(values_only=True)]

        if full:
            for merged in worksheet.merged_cells.ranges:
                value = worksheet.cell(merged.min_row, merged.min_col).value
                # A number over several rows is one number: in its first row only.
                last_row = merged.min_row if _is_number(value) else merged.max_row
                for r in range(merged.min_row, last_row + 1):
                    for c in range(merged.min_col, merged.max_col + 1):
                        if r - 1 < len(rows) and c - 1 < len(rows[r - 1]):
                            rows[r - 1][c - 1] = value

        _check_formulas(path, worksheet.title, rows)

        return [tuple(row) for row in rows]

    finally:
        workbook.close()


def _check_formulas(path: Path, sheet: str, rows: list[list[Any]]) -> None:
    """A formula with no value saved beside it (a file written by a program that does not
    calculate) reads as empty: summed as 0 in silence. Said instead."""
    from openpyxl import load_workbook

    workbook = load_workbook(str(path), read_only=True, data_only=False)
    try:
        for r, row in enumerate(workbook[sheet].iter_rows(values_only=True)):
            for c, formula in enumerate(row):
                if isinstance(formula, str) and formula.startswith("=") and r < len(rows) and c < len(rows[r]) and rows[r][c] is None:
                    from openpyxl.utils import get_column_letter

                    raise ToolError(
                        f"В «{path.name}» формулы без вычисленных значений (например, {get_column_letter(c + 1)}{r + 1}: {formula}): "
                        "файл сохранила программа, которая не считает формулы. Откройте и сохраните его в Excel или LibreOffice"
                    )
    finally:
        workbook.close()


def csv_delimiter(path: Path, delimiter: str | None = None) -> str:
    """The separator a CSV is read with: the one named, else the one most of its first
    lines agree on."""
    return _separator(decode_text(path.read_bytes()), delimiter)


def _separator(text: str, delimiter: str | None) -> str:
    if delimiter is None:
        return _guess_delimiter(text)

    if delimiter not in DELIMITERS:
        raise ToolError(f"Разделитель {delimiter!r} не подходит: можно {', '.join(repr(d) for d in DELIMITERS)}")

    return DELIMITERS[delimiter]


def _csv_rows(path: Path, delimiter: str | None = None) -> list[tuple[Any, ...]]:
    text = decode_text(path.read_bytes())

    return [tuple(row) for row in csv.reader(io.StringIO(text), delimiter=_separator(text, delimiter))]


# The order a tie is settled in: `;` is what Russian Excel saves.
_GUESS_ORDER = (";", "\t", ",", "|")
_GUESS_LINES = 50


def _guess_delimiter(text: str) -> str:
    """For each separator, the number of columns most of the first lines have and how many
    lines have it: the separator with the most such lines of two columns or more wins (a
    header «Сумма, руб.» in a `;` file is one comma in one line; an extra field in one row
    is one line of fifty). None splits anything: a one-column file, `,`."""
    lines = [line for line in text.splitlines()[:_GUESS_LINES] if line.strip()]
    best, best_score = ",", 0

    for separator in _GUESS_ORDER:
        widths: dict[int, int] = {}
        for row in csv.reader(io.StringIO("\n".join(lines)), delimiter=separator):
            widths[len(row)] = widths.get(len(row), 0) + 1

        width, count = max(widths.items(), key=lambda item: (item[1], item[0]), default=(1, 0))
        if width >= 2 and count > best_score:
            best, best_score = separator, count

    return best


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)

"""A table inside a table's cell: a data row with one is not made into a row loop (the
filled document lost its rows and all below), and docs.read does not show its rows a
second time as rows of the outer table."""

from __future__ import annotations

import pytest

from common.tools import ToolError


def _nested(path):
    from docx import Document

    document = Document()
    document.add_paragraph("Документ с вложенной таблицей")
    outer = document.add_table(rows=3, cols=2)
    for row, values in zip(outer.rows, [("Раздел", "Детали"), ("Первый", ""), ("Второй", "")]):
        for cell, value in zip(row.cells, values):
            cell.text = value

    inner = outer.rows[1].cells[1].add_table(rows=2, cols=2)
    for row, values in zip(inner.rows, [("вн_А", "вн_Б"), ("вн_1", "вн_2")]):
        for cell, value in zip(row.cells, values):
            cell.text = value

    document.add_paragraph("После таблицы")
    document.save(str(path))

    return path


def test_a_data_row_with_a_table_inside_is_not_made_a_loop(tmp_path):
    from internal_tools.docs.make_template import TemplateTable, _make

    target = tmp_path / "t.docx"

    with pytest.raises(ToolError, match="T1: в строках данных 2 вложенная таблица"):
        _make(_nested(tmp_path / "nested.docx"), target, [], [TemplateTable(name="sections", table=1, header_rows=1, columns=["name", "details"])])

    assert not target.exists()


def test_a_table_inside_a_cell_is_not_read_as_rows_of_the_outer_one(tmp_path):
    from internal_tools.docs.reader import read_document

    text = read_document(_nested(tmp_path / "nested.docx"))

    table = text.split("Таблица T1:", 1)[1].split("После таблицы", 1)[0]
    rows = [line for line in table.splitlines() if line.startswith("|") and not set(line) <= set("|- ")]

    # The header and two sections; the inner table is the text of its cell.
    assert len(rows) == 3, table
    assert "вн_А" in rows[1] and not any(row.startswith("| вн_") for row in rows)

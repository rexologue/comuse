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


def _everywhere(path):
    """A date in the header, a form's fields inline and as a block, words split by a tab."""
    from docx import Document
    from docx.oxml import parse_xml

    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    document = Document()
    document.sections[0].header.paragraphs[0].text = "ООО Ромашка, 05.11.2026"

    line = document.add_paragraph("Заказчик: ")
    line._p.append(parse_xml(f'<w:sdt {w}><w:sdtContent><w:r><w:t>ПОЛЕ_ФОРМЫ_ИНЛАЙН</w:t></w:r></w:sdtContent></w:sdt>'))
    document.element.body.insert(
        len(document.element.body) - 1,
        parse_xml(f'<w:sdt {w}><w:sdtContent><w:p><w:r><w:t>ПОЛЕ_ФОРМЫ_БЛОК</w:t></w:r></w:p></w:sdtContent></w:sdt>'),
    )
    tabbed = document.add_paragraph("Слово1")
    tabbed.add_run().add_tab()
    tabbed.add_run("Слово2")
    document.save(str(path))

    return path


def test_what_docs_read_shows_can_be_made_a_field(tmp_path):
    """The header's date, a form's fields and «Слово1 Слово2» across a tab: docs.read
    showed them, make_template said they were not in the text."""
    from docx import Document

    from internal_tools.docs.fill_template import _render
    from internal_tools.docs.make_template import TemplateField, _make
    from internal_tools.docs.reader import read_document

    example = _everywhere(tmp_path / "example.docx")
    shown = read_document(example)
    fields = {"day": "05.11.2026", "client": "ПОЛЕ_ФОРМЫ_ИНЛАЙН", "block": "ПОЛЕ_ФОРМЫ_БЛОК", "words": "Слово1 Слово2"}
    assert all(text in shown for text in fields.values())

    template = tmp_path / "t.docx"
    _make(example, template, [TemplateField(name=name, description=name, example=text) for name, text in fields.items()], [])

    out = tmp_path / "out.docx"
    _render(template, {"day": "06.11.2026", "client": "Вектор", "block": "Блок", "words": "Одно"}, {}, out)

    filled = read_document(out)
    assert "ООО Ромашка, 06.11.2026" in filled and "Заказчик: Вектор" in filled and "Блок" in filled and "Одно" in filled
    assert not any(text in filled for text in fields.values())
    assert Document(str(out)).sections[0].header.paragraphs[0].text == "ООО Ромашка, 06.11.2026"


def test_a_pattern_row_with_merged_cells_is_not_made_a_loop(tmp_path):
    """Сумма+НДС merged: the template came out with the amount column gone, no error."""
    from docx import Document

    from internal_tools.docs.make_template import TemplateTable, _make

    document = Document()
    table = document.add_table(rows=2, cols=3)
    for cell, text in zip(table.rows[0].cells, ("Клиент", "Сумма", "НДС")):
        cell.text = text
    table.rows[1].cells[0].text = "Гамма"
    table.rows[1].cells[1].merge(table.rows[1].cells[2]).text = "100 / 22"
    document.save(str(tmp_path / "merged.docx"))

    with pytest.raises(ToolError, match="объединённые ячейки"):
        _make(tmp_path / "merged.docx", tmp_path / "t.docx", [], [TemplateTable(name="rows", table=1, header_rows=1, columns=["client", "amount", "vat"])])


def test_text_in_a_nested_table_or_a_tracked_insertion_can_be_a_field(tmp_path):
    """docs.read showed «вн_1» and an inserted «Сидорова»; make_template said they were
    not in the text — and its own refusal for nested tables advised making them fields."""
    from docx.oxml import parse_xml

    from internal_tools.docs.make_template import TemplateField, _make

    path = _nested(tmp_path / "nested.docx")
    from docx import Document

    document = Document(str(path))
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    line = document.add_paragraph("Ответственный: ")
    line._p.append(parse_xml(f'<w:ins {w} w:id="1" w:author="x"><w:r><w:t>Сидорова</w:t></w:r></w:ins>'))
    document.save(str(path))

    result = _make(path, tmp_path / "t.docx", [TemplateField(name="code", description="", example="вн_1"), TemplateField(name="who", description="", example="Сидорова")], [])

    assert result["example_context"] == {"code": "вн_1", "who": "Сидорова"}


def test_a_merged_cell_keeps_the_row_under_its_header_and_tsv_is_read(tmp_path):
    from docx import Document

    from internal_tools.docs.reader import read_document

    document = Document()
    table = document.add_table(rows=2, cols=3)
    for cell, text in zip(table.rows[0].cells, ("Клиент", "Сумма", "НДС")):
        cell.text = text
    table.rows[1].cells[0].text = "Альфа"
    table.rows[1].cells[1].merge(table.rows[1].cells[2]).text = "100"
    document.save(str(tmp_path / "m.docx"))

    rows = [line for line in read_document(tmp_path / "m.docx").splitlines() if line.startswith("| Альфа")]
    assert rows == ["| Альфа | 100 |  |"]

    (tmp_path / "t.tsv").write_text("a\tb\n1\t2\n", encoding="utf-8")
    assert "1\t2" in read_document(tmp_path / "t.tsv")


def test_template_syntax_in_the_example_stays_text(tmp_path):
    """«Подставьте {{ A1 }}» in the example: the template could not be filled."""
    from docx import Document

    from internal_tools.docs.fill_template import _render
    from internal_tools.docs.make_template import TemplateField, _make
    from internal_tools.docs.reader import read_document

    document = Document()
    document.add_paragraph("Клиент: Альфа")
    document.add_paragraph("Подставьте {{ A1 }} и {% if x %} как есть")
    document.save(str(tmp_path / "ex.docx"))

    _make(tmp_path / "ex.docx", tmp_path / "t.docx", [TemplateField(name="client", description="", example="Альфа")], [])
    _render(tmp_path / "t.docx", {"client": "Бета"}, {}, tmp_path / "out.docx")

    filled = read_document(tmp_path / "out.docx")
    assert "Клиент: Бета" in filled and "Подставьте {{ A1 }} и {% if x %} как есть" in filled


@pytest.mark.parametrize("name, fields, says", [("отчёт", [{"name": "a", "description": "", "example": "Альфа"}], "латиница"), ("report", [], "Разметка пуста"), ("report", [{"name": "a", "description": "", "example": "нет такого"}], "не подходит")])
def test_make_template_says_what_it_would_refuse_before_asking(settings, env, name, fields, says):
    from docx import Document

    from common.tools import ToolContext
    from executor.paths import WorkspacePaths
    from internal_tools.docs.make_template import Input, _before

    document = Document()
    document.add_paragraph("Клиент: Альфа")
    document.save(str(env / "workspace" / "ex.docx"))
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    with pytest.raises(ToolError, match=says):
        _before(Input(example="ex.docx", name=name, fields=fields), ctx)

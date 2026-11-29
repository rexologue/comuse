"""Deterministic tools that frozen tasks rely on instead of the LLM."""

from __future__ import annotations

import pytest

from common.tools import ToolError, discover
from internal_tools.data.map_rows import Input as MapInput, map_rows
from tests.conftest import symlink


GROUPS = [
    {"key": "АО Техноресурс", "count": 5, "sums": {"Сумма": 334500.0}},
    {"key": "ООО Ромашка", "count": 4, "sums": {"Сумма": 289000.0}},
    {"key": "ИП Смирнов", "count": 4, "sums": {"Сумма": 229000.0}},
]


async def test_map_rows_renames_formats_and_limits():
    out = await map_rows(
        MapInput(rows=GROUPS, fields={"client": "row.key", "amount": "row.sums['Сумма'] | format_number"}, limit=2),
        ctx=None,
    )

    assert out.rows == [
        {"client": "АО Техноресурс", "amount": "334 500"},
        {"client": "ООО Ромашка", "amount": "289 000"},
    ]


async def test_map_rows_reports_bad_expression():
    with pytest.raises(ToolError):
        await map_rows(MapInput(rows=GROUPS, fields={"x": "row.nope.deeper"}), ctx=None)


def test_catalog_has_the_deterministic_tools():
    names = set(discover())

    assert {"xlsx.aggregate", "data.map_rows", "docs.fill_template"} <= names


def _template(path):
    from docx import Document

    document = Document()
    document.add_paragraph("Итого: {{ total }}")
    table = document.add_table(rows=4, cols=1)
    table.rows[0].cells[0].text = "{%tr for row in items %}"
    table.rows[1].cells[0].text = "{{ row.name }}"
    table.rows[2].cells[0].text = "{%tr endfor %}"
    table.rows[3].cells[0].text = "конец"
    document.save(str(path))

    return path


def test_fill_template_checks_fields_and_row_keys(tmp_path):
    from docx import Document

    from internal_tools.docs.fill_template import _render

    template = _template(tmp_path / "t.docx")
    out = tmp_path / "out.docx"

    with pytest.raises(ToolError, match="total"):
        _render(template, {"items": []}, {}, out)

    with pytest.raises(ToolError, match="переложит их в эти поля"):
        _render(template, {"total": 1, "items": [{"key": "a"}]}, {}, out)

    with pytest.raises(ToolError, match="строка 1: поле `name` — список"):
        _render(template, {"total": 1, "items": [{"name": ["a", "b"]}]}, {}, out)

    _render(template, {"total": "1", "items": [{"name": None}]}, {}, out)
    assert "None" not in [c.text for t in Document(str(out)).tables for r in t.rows for c in r.cells]

    _render(template, {"total": "3", "items": [{"name": "Ромашка"}]}, {}, out)
    text = [p.text for p in Document(str(out)).paragraphs] + [c.text for t in Document(str(out)).tables for r in t.rows for c in r.cells]

    assert "Итого: 3" in text and "Ромашка" in text


def _example(path):
    """A filled-in report: a date in the text, a sales table with one header row."""
    from docx import Document

    document = Document()
    document.add_paragraph("Отчёт за 7 декабря 2026 г.")
    table = document.add_table(rows=3, cols=2)
    for row, values in zip(table.rows, [("Клиент", "Сумма"), ("Ромашка", "100"), ("Вектор", "250")]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    document.save(str(path))

    return path


def test_make_template_applies_the_markup_and_fills_back(tmp_path):
    from docx import Document

    from internal_tools.docs.fill_template import _render
    from internal_tools.docs.make_template import TemplateField, TemplateTable, _make

    template = tmp_path / "t.docx"
    result = _make(
        _example(tmp_path / "example.docx"),
        template,
        [TemplateField(name="report_date", description="Дата отчёта", example="7 декабря 2026 г.")],
        [TemplateTable(table=1, name="sales", header_rows=1, columns=["client", "amount"])],
    )

    assert result["example_context"] == {
        "report_date": "7 декабря 2026 г.",
        "sales": [{"client": "Ромашка", "amount": "100"}, {"client": "Вектор", "amount": "250"}],
    }

    out = tmp_path / "out.docx"
    _render(template, {"report_date": "8 декабря 2026 г.", "sales": [{"client": "Альфа", "amount": "5"}]}, {}, out)
    document = Document(str(out))
    cells = [[c.text for c in r.cells] for r in document.tables[0].rows]

    assert document.paragraphs[0].text == "Отчёт за 8 декабря 2026 г."
    assert cells == [["Клиент", "Сумма"], ["Альфа", "5"]]


def test_make_template_keeps_dates_totals_and_formatting(tmp_path):
    """«12» is the quantity, not the day of «12.10.2026»; the «Итого» row stays, with its
    value a field; the pattern row keeps its bold."""
    from docx import Document

    from internal_tools.docs.fill_template import _render
    from internal_tools.docs.make_template import TemplateField, TemplateTable, _make

    document = Document()
    document.add_paragraph("Акт от 12.10.2026: поставлено 12 шт.")
    table = document.add_table(rows=4, cols=2)
    for row, values in zip(table.rows, [("Товар", "Сумма"), ("Бумага", "100"), ("Скрепки", "50"), ("Итого", "150")]):
        for cell, value in zip(row.cells, values):
            cell.paragraphs[0].add_run(value).bold = values[0] == "Бумага"
    document.save(str(tmp_path / "example.docx"))

    template = tmp_path / "t.docx"
    result = _make(
        tmp_path / "example.docx",
        template,
        [TemplateField(name="qty", description="Количество", example="12"), TemplateField(name="total", description="Итого", example="150")],
        [TemplateTable(table=1, name="items", header_rows=1, footer_rows=1, columns=["name", "amount"])],
    )
    assert result["example_context"]["items"] == [{"name": "Бумага", "amount": "100"}, {"name": "Скрепки", "amount": "50"}]

    out = tmp_path / "out.docx"
    _render(template, {"qty": "7", "total": "30", "items": [{"name": "Ручки", "amount": "30"}]}, {}, out)
    filled = Document(str(out))
    rows = [[c.text for c in r.cells] for r in filled.tables[0].rows]

    assert filled.paragraphs[0].text == "Акт от 12.10.2026: поставлено 7 шт."
    assert rows == [["Товар", "Сумма"], ["Ручки", "30"], ["Итого", "30"]]
    assert filled.tables[0].rows[1].cells[0].paragraphs[0].runs[0].bold is True


def test_make_template_names_every_problem_of_the_markup(tmp_path):
    from internal_tools.docs.make_template import TemplateField, TemplateTable, _make

    target = tmp_path / "t.docx"

    with pytest.raises(ToolError) as e:
        _make(
            _example(tmp_path / "example.docx"),
            target,
            [TemplateField(name="Date", description="", example="9 мая")],
            [
                TemplateTable(table=1, name="sales", header_rows=1, columns=["client", "amount", "vat"]),
                TemplateTable(table=3, name="other", header_rows=0, columns=["x"]),
            ],
        )

    message = str(e.value)
    assert "«Date»" in message and "«9 мая»" in message
    assert "колонок 2, а ключей 3" in message and "T3 нет" in message
    assert not target.exists()


def test_docx_tables_are_numbered_as_make_template_counts_them(tmp_path):
    from internal_tools.docs.reader import read_document

    text = read_document(_example(tmp_path / "example.docx"))

    assert "Таблица T1:\n| Клиент | Сумма |" in text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("a/b.xlsx", ["a/b.xlsx"]),
        ('["a/b.xlsx", "c/d.xlsx"]', ["a/b.xlsx", "c/d.xlsx"]),
        ("a/b.xlsx, c/d.xlsx", ["a/b.xlsx", "c/d.xlsx"]),
        ({"files": [{"path": "a.xlsx", "name": "a.xlsx"}]}, ["a.xlsx"]),
        # Whichever tool made the listing and whatever it calls it.
        ({"found": [{"path": "a.xlsx"}], "count": 1, "status": "ok"}, ["a.xlsx"]),
        (["a.xlsx", {"path": "b.xlsx"}], ["a.xlsx", "b.xlsx"]),
        ("Отчёты/Иванов, Петров.docx", ["Отчёты/Иванов, Петров.docx"]),
    ],
)
def test_file_refs_accepts_every_shape(value, expected):
    from common.tools.refs import file_refs

    assert file_refs(value) == expected


def test_aggregate_inputs_have_a_schema():
    schema = discover()["xlsx.aggregate"].manifest()["input_schema"]["properties"]["inputs"]

    assert "anyOf" in schema


async def test_move_in_a_dry_run_only_says_what_it_would_do(settings):
    from common import tunables
    from common.tools import ToolContext
    from executor.paths import WorkspacePaths
    from internal_tools.fs.transfer import Input, move_file

    workspace = tunables.get("workspace_dir")
    (workspace / "Входящие").mkdir()
    (workspace / "Входящие" / "a.pdf").write_bytes(b"%PDF")

    ctx = ToolContext(
        mode="run", settings=settings, paths=WorkspacePaths(workspace, settings.storage.data_dir), dry_run=True,
    )
    out = await move_file(Input(src="Входящие/a.pdf", dst="Счета/"), ctx)

    assert out.path == "Счета/a.pdf"
    assert (workspace / "Входящие" / "a.pdf").exists() and not (workspace / "Счета").exists()
    assert ctx.logs == ["Пробный запуск: переложил бы «Входящие/a.pdf» в «Счета/a.pdf»"]


async def test_a_name_with_no_extension_is_a_folder_to_move_into(settings):
    """«Переложи в Архив»: not a file called «Архив» with the PDF's bytes."""
    from common import tunables
    from common.tools import ToolContext
    from executor.paths import WorkspacePaths
    from internal_tools.fs.transfer import Input, move_file

    workspace = tunables.get("workspace_dir")
    (workspace / "Входящие").mkdir()
    (workspace / "Входящие" / "a.pdf").write_bytes(b"%PDF")
    (workspace / "Входящие" / "b.pdf").write_bytes(b"%PDF")
    ctx = ToolContext(mode="run", settings=settings, paths=WorkspacePaths(workspace, settings.storage.data_dir))

    assert (await move_file(Input(src="Входящие/a.pdf", dst="Архив"), ctx)).path == "Архив/a.pdf"
    # A new name with an extension is still a new name.
    assert (await move_file(Input(src="Входящие/b.pdf", dst="Архив/счёт.pdf"), ctx)).path == "Архив/счёт.pdf"
    assert sorted(p.name for p in (workspace / "Архив").iterdir()) == ["a.pdf", "счёт.pdf"]

    # A date in a folder's name is not a file type: «Сверка 29.10» is a folder too.
    (workspace / "Входящие" / "c.pdf").write_bytes(b"%PDF")
    assert (await move_file(Input(src="Входящие/c.pdf", dst="Сверка 29.10"), ctx)).path == "Сверка 29.10/c.pdf"

    # Nor is «.Q3» or «.final»: a folder, not the PDF renamed without its type.
    for name, folder in (("d.pdf", "Счета 2026.Q3"), ("e.pdf", "Акты v1.final")):
        (workspace / "Входящие" / name).write_bytes(b"%PDF")
        assert (await move_file(Input(src=f"Входящие/{name}", dst=folder), ctx)).path == f"{folder}/{name}"


async def test_fs_list_stays_in_its_folder(settings, tmp_path):
    from common import tunables
    from common.tools import ToolContext
    from executor.paths import WorkspacePaths
    from internal_tools.fs.list import Input, list_files

    workspace = tunables.get("workspace_dir")
    (workspace / "a.txt").write_text("a")
    (tmp_path / "outside.txt").write_text("secret")
    symlink(workspace / "link.txt", tmp_path / "outside.txt")
    (settings.storage.data_dir / "outputs").mkdir(parents=True, exist_ok=True)

    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(workspace, settings.storage.data_dir))

    for pattern in ("../*", "/etc/*", "x/../../*"):
        with pytest.raises(ToolError, match="без `..`"):
            await list_files(Input(folder="data:outputs", pattern=pattern), ctx)

    # A link out of the workspace is left out, the rest is listed.
    listed = await list_files(Input(), ctx)
    assert [f.path for f in listed.files] == ["a.txt"]


async def test_a_mask_is_read_as_people_mean_it(settings):
    """«*.pdf» missed SCAN01.PDF and «Отчёт [final]*» found nothing: a task with on_empty:
    skip would quietly do nothing."""
    from common import tunables
    from common.tools import ToolContext
    from executor.paths import WorkspacePaths
    from internal_tools.fs.list import Input, list_files

    workspace = tunables.get("workspace_dir")
    for name in ("SCAN01.PDF", "scan02.pdf", "Отчёт [final] #1.txt", "Отчёт f.txt"):
        (workspace / name).write_text("x")
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(workspace, settings.storage.data_dir))

    assert [f.path for f in (await list_files(Input(pattern="*.pdf"), ctx)).files] == ["SCAN01.PDF", "scan02.pdf"]
    assert [f.path for f in (await list_files(Input(pattern="Отчёт [final]*"), ctx)).files] == ["Отчёт [final] #1.txt"]


def test_a_template_with_two_tables_fills(tmp_path):
    """Both loops say `row`: each table's columns are its own."""
    from docx import Document

    from internal_tools.docs.fill_template import _render
    from internal_tools.docs.make_template import TemplateTable, _make

    example = _example(tmp_path / "example.docx")
    document = Document(str(example))
    second = document.add_table(rows=2, cols=2)
    for row, values in zip(second.rows, [("Месяц", "Итого"), ("Май", "9")]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    document.save(str(example))

    template = tmp_path / "t.docx"
    _make(example, template, [], [
        TemplateTable(table=1, name="sales", header_rows=1, columns=["client", "amount"]),
        TemplateTable(table=2, name="months", header_rows=1, columns=["month", "total"]),
    ])

    out = tmp_path / "out.docx"
    _render(template, {"sales": [{"client": "Альфа", "amount": "5"}], "months": [{"month": "Июнь", "total": "7"}]}, {}, out)

    assert [[c.text for c in r.cells] for r in Document(str(out)).tables[1].rows] == [["Месяц", "Итого"], ["Июнь", "7"]]


def test_fields_inside_fields_and_formatting(tmp_path):
    from docx import Document

    from internal_tools.docs.make_template import TemplateField, _make

    example = tmp_path / "example.docx"
    document = Document()
    paragraph = document.add_paragraph("Дата: 01.01.2025, год 2025 — ")
    paragraph.add_run("важно").bold = True
    document.save(str(example))

    template = tmp_path / "t.docx"
    year = TemplateField(name="year", description="", example="2025")
    day = TemplateField(name="day", description="", example="01.01.2025")
    _make(example, template, [year, day], [])

    paragraph = Document(str(template)).paragraphs[0]
    assert paragraph.text == "Дата: {{ day }}, год {{ year }} — важно"
    assert paragraph.runs[-1].bold and paragraph.runs[-1].text == "важно"

    # «1» stands only inside the date: said so, not dropped in silence.
    with pytest.raises(ToolError, match="«one».*нет в тексте документа отдельно"):
        _make(example, tmp_path / "t2.docx", [year, day, TemplateField(name="one", description="", example="1")], [])


async def test_aggregate_checks_the_columns_of_every_file(settings):
    from openpyxl import Workbook

    from common import tunables
    from common.tools import ToolContext
    from executor.paths import WorkspacePaths
    from internal_tools.xlsx.aggregate import Input, aggregate

    workspace = tunables.get("workspace_dir")
    for name, header in (("q1.xlsx", "Сумма"), ("q2.xlsx", "Сумма, руб")):
        book = Workbook()
        book.active.append([header])
        book.active.append([100])
        book.save(workspace / name)

    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(workspace, settings.storage.data_dir))

    with pytest.raises(ToolError, match="q2.xlsx.*Сумма"):
        await aggregate(Input(inputs=["q1.xlsx", "q2.xlsx"], sum_columns=["Сумма"]), ctx)

    with pytest.raises(ToolError, match="нет листа «Май»"):
        await aggregate(Input(inputs=["q1.xlsx"], sheet="Май", sum_columns=["Сумма"]), ctx)

    assert (await aggregate(Input(inputs=["q1.xlsx"], sum_columns=["Сумма"]), ctx)).totals == {"Сумма": 100.0}


def _workspace_ctx(settings):
    from common import tunables
    from common.tools import ToolContext
    from executor.paths import WorkspacePaths

    workspace = tunables.get("workspace_dir")
    return workspace, ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(workspace, settings.storage.data_dir))


async def test_docs_read_reads_one_document_or_several(settings):
    from internal_tools.docs.read import Input, read

    workspace, ctx = _workspace_ctx(settings)
    (workspace / "a.txt").write_text("первый")
    (workspace / "b.txt").write_text("второй")

    one = await read(Input(path="a.txt"), ctx)
    assert (one.path, one.text) == ("a.txt", "первый")

    both = await read(Input(path={"files": [{"path": "a.txt"}, {"path": "b.txt"}]}), ctx)
    assert [d.path for d in both.documents] == ["a.txt", "b.txt"]
    assert both.text == "### Файл a.txt\n\nпервый\n\n### Файл b.txt\n\nвторой"


def test_a_model_step_gets_text_not_file_names(settings):
    """llm.* does not read files: a path would reach the model as a name."""
    from internal_tools.llm.inputs import gather_text

    workspace, ctx = _workspace_ctx(settings)
    (workspace / "a.txt").write_text("текст")

    for value in ("a.txt", ["a.txt"], {"files": [{"path": "a.txt", "name": "a.txt"}]}):
        with pytest.raises(ToolError, match="нужен его текст"):
            gather_text(value, ctx)

    assert gather_text("Счёт № 5 от ООО «Ромашка»", ctx) == "Счёт № 5 от ООО «Ромашка»"
    assert gather_text({"documents": [{"path": "a.txt", "text": "текст"}]}, ctx).startswith('{"documents"')

    # A text too long for the step is cut, and the run says so.
    assert len(gather_text("т" * 500, ctx, limit=100)) < 200
    assert ctx.logs == ["Текст длиннее 100 символов (500): модель получила только начало — читай его частями или сократи"]


def test_an_output_name_from_a_model_becomes_a_file_name(settings):
    _, ctx = _workspace_ctx(settings)
    settings.storage.outputs_dir.mkdir(parents=True, exist_ok=True)
    ctx.session_id = "ses_names"

    assert ctx.output_path("Отчёт: май/июнь", suffix=".docx").name == "Отчёт_ май_июнь.docx"
    assert ctx.output_path("итог.DOCX", suffix=".docx").name == "итог.DOCX"
    assert ctx.output_path("..", suffix=".png").name == "output.png"


def test_numbers_as_tables_hold_them():
    from common.utils import parse_number

    assert parse_number("1 234,5") == 1234.5 and parse_number("") is None and parse_number(3) == 3.0
    with pytest.raises(ValueError):
        parse_number("много")

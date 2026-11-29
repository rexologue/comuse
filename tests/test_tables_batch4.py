"""Tables and data as people make them, as the stress test found them mishandled: merged
cells, a header twice, a title above the table, a totals row, a client written two ways,
a CSV of `;` in cp1251, numbers with thin spaces; a file that is not a table; outputs of
the same name; a model echoing a schema's field names; a template given null or a string
for its rows; a template replaced by accident; a notice in a dry run."""

from __future__ import annotations

import pytest

from common.tools import ToolContext, ToolError
from common.utils import parse_number
from executor.paths import WorkspacePaths
from internal_tools.xlsx.sheets import read_sheet
from tests.test_tools import _example, _template


def _workbook(path, rows, merge=None, sheet="Лист1"):
    from openpyxl import Workbook

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = sheet
    for row in rows:
        worksheet.append(row)
    for cells in merge or []:
        worksheet.merge_cells(cells)
    workbook.save(str(path))

    return path


def test_a_merged_cell_is_the_value_of_every_row_it_covers(tmp_path):
    path = _workbook(tmp_path / "m.xlsx", [["Регион", "Сумма"], ["Север", 10], [None, 20], [None, 30], ["Юг", 5]], merge=["A2:A4"])

    columns, rows = read_sheet(path)

    assert columns == ["Регион", "Сумма"] and [row[0] for row in rows] == ["Север", "Север", "Север", "Юг"]


def test_a_number_merged_over_rows_counts_once(tmp_path):
    """One amount of 1000 merged over three rows summed as 2800 with the others."""
    path = _workbook(tmp_path / "v.xlsx", [["Договор", "Этап", "Сумма"], ["Д-1", "аванс", 1000], ["Д-1", "поставка", None], ["Д-1", "акт", None], ["Д-2", "всё", 400]], merge=["C2:C4"])

    columns, rows = read_sheet(path)

    assert [row[2] for row in rows] == [1000, None, None, 400]


def test_a_header_twice_keeps_both_columns_and_a_title_above_is_skipped(tmp_path):
    path = _workbook(tmp_path / "d.xlsx", [["Продажи за март"], [], ["Клиент", "Сумма", "Сумма"], ["Альфа", 100, 1]])

    columns, rows = read_sheet(path, header_row=3)

    assert columns == ["Клиент", "Сумма", "Сумма (2)"] and rows == [("Альфа", 100, 1)]


@pytest.mark.parametrize(("text", "encoding"), [("Клиент;Сумма\nАльфа;1 200,50\nБета;300\n", "cp1251"), ("Клиент,Сумма\nАльфа,1200.5\n", "utf-8")])
def test_a_csv_is_read_with_its_own_separator_and_encoding(tmp_path, text, encoding):
    path = tmp_path / "t.csv"
    path.write_bytes(text.encode(encoding))

    columns, rows = read_sheet(path)

    assert columns == ["Клиент", "Сумма"] and rows[0][0] == "Альфа" and parse_number(rows[0][1]) == 1200.5


@pytest.mark.parametrize(("name", "content", "says"), [("fake.xlsx", b"just text", "не таблица Excel"), ("old.xls", b"\xd0\xcf", "старый формат")])
def test_a_file_that_is_not_a_table_says_so(tmp_path, name, content, says):
    path = tmp_path / name
    path.write_bytes(content)

    with pytest.raises(ToolError, match=says):
        read_sheet(path)


@pytest.mark.parametrize(
    ("value", "number"),
    [("1 000", 1000), ("1 000,50", 1000.5), ("1 234", 1234), ("1'234.5", 1234.5), ("1.234,56", 1234.56), ("1,234.56", 1234.56), ("12,5", 12.5)],
)
def test_numbers_as_tables_write_them(value, number):
    assert parse_number(value) == number


async def test_totals_leave_out_the_tables_own_total_row_and_join_one_client(settings, env):
    from internal_tools.xlsx.aggregate import Input, aggregate

    _workbook(env / "workspace" / "s.xlsx", [
        ["Клиент", "Сумма"], ["ООО Ромашка", 100], ["ООО  Ромашка ", 50], ["ооо ромашка", 1], [0, 7], ["Итого", 158],
    ])
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    out = await aggregate(Input(inputs="s.xlsx", sum_columns=["Сумма"], group_by="Клиент"), ctx)

    assert out.totals == {"Сумма": 158} and out.total_rows_skipped == 1
    assert [(g.key, g.sums["Сумма"]) for g in out.groups] == [("ООО Ромашка", 151), ("0", 7)]


async def test_outputs_of_the_same_name_are_two_files_and_a_reserved_name_is_not_used(settings, env):
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir), session_id="ses_o")

    first = ctx.output_path("chart.png")
    first.write_bytes(b"1")
    second = ctx.output_path("chart.png")

    assert first.name == "chart.png" and second.name == "chart (2).png"
    assert ctx.output_path("CON", suffix=".xlsx").name == "_CON.xlsx"


async def test_a_sheet_name_excel_refuses_is_made_one_it_takes(settings, env):
    from openpyxl import load_workbook

    from internal_tools.xlsx.write_table import WriteInput, write_table

    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir), session_id="ses_w")

    out = await write_table(WriteInput(rows=[{"a": 1}], sheet="Итоги 10/2026"), ctx)

    assert load_workbook(str(ctx.read_path(out.path))).sheetnames == ["Итоги 10_2026"]

    # A field only a later row has is a column all the same.
    out = await write_table(WriteInput(rows=[{"a": 1}, {"a": 2, "b": 3}]), ctx)
    assert list(load_workbook(str(ctx.read_path(out.path))).active.values) == [("a", "b"), (1, None), (2, 3)]


async def test_a_model_echoing_the_schemas_field_names_is_not_an_answer(monkeypatch, settings, env):
    from internal_tools.llm import extract as extract_tool

    seen = []

    class Model:
        async def structured(self, messages, *, schema, name, validate):
            for answer in ({"services": [{"qty": "price", "amount": "name"}], "total": "name"}, {"services": [{"qty": "1", "amount": "40000"}], "total": "47500"}):
                try:
                    seen.append(validate(answer))
                    return answer
                except ValueError as e:
                    seen.append(str(e))

    monkeypatch.setattr(extract_tool, "instruct", lambda ctx: Model())
    schema = {"type": "object", "properties": {
        "services": {"type": "array", "items": {"type": "object", "properties": {"name": {"type": "string"}, "qty": {"type": "string"}, "price": {"type": "string"}, "amount": {"type": "string"}}}},
        "total": {"type": "string"},
    }}

    out = await extract_tool.extract(extract_tool.ExtractInput(inputs="Аудит сети, 1 шт, 40 000; итого 47 500", instruction="услуги", output_schema=schema),
        ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir)),
    )

    assert "имена полей схемы" in seen[0] and out.data["total"] == "47500"


async def test_extract_refuses_a_null_string_and_lets_an_enum_name_a_field(monkeypatch, settings, env):
    from internal_tools.llm import extract as extract_tool

    schema = {"type": "object", "properties": {
        "kind": {"type": "string", "enum": ["total", "partial"]},
        "total": {"type": ["number", "null"]},
        "client": {"type": "string"},
    }}
    answers = iter([{"kind": "total", "total": 5, "client": "null"}, {"kind": "total", "total": 5, "client": "Ромашка"}])
    seen = []

    class Model:
        async def structured(self, messages, *, schema, name, validate):
            for answer in answers:
                try:
                    return validate(answer)
                except ValueError as e:
                    seen.append(str(e))

    monkeypatch.setattr(extract_tool, "instruct", lambda ctx: Model())
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    out = await extract_tool.extract(extract_tool.ExtractInput(inputs="Итоговый счёт: 5", instruction="вид и сумма", output_schema=schema), ctx)

    # «total» is an allowed value of kind, not an echo of the field total; «null» is no client.
    assert len(seen) == 1 and "«null» строкой" in seen[0] and out.data["client"] == "Ромашка"


async def test_classify_has_nothing_to_say_about_no_text(settings, env):
    from internal_tools.llm.classify import ClassifyInput, classify

    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    with pytest.raises(ToolError, match="Нет текста"):
        await classify(ClassifyInput(input="  ", labels=["счёт", "акт"]), ctx)

    # «-» is no text either: «Документ пуст, поэтому… счёт» was a sure label made up.
    with pytest.raises(ToolError, match="ни одного слова"):
        await classify(ClassifyInput(input="-", labels=["счёт", "акт"]), ctx)


async def test_extract_that_gets_no_answer_says_the_last_reason(monkeypatch, settings, env):
    """«Сбой `llm.extract`: ApiError('LLM did not return valid structured output')» said nothing."""
    from common.errors import ApiError
    from internal_tools.llm import extract as extract_tool

    class Model:
        async def structured(self, messages, *, schema, name, validate):
            raise ApiError(status_code=502, message="LLM did not return valid structured output",
                           details={"last_error": "значение «null» строкой: …", "attempts": 3})

    monkeypatch.setattr(extract_tool, "instruct", lambda ctx: Model())
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))
    schema = {"type": "object", "properties": {"client": {"type": "string"}}, "required": ["client"]}

    with pytest.raises(ToolError, match=r"попыток: 3\); последний не принят: значение «null» строкой"):
        await extract_tool.extract(extract_tool.ExtractInput(inputs="Счёт без клиента", instruction="клиент", output_schema=schema), ctx)


@pytest.mark.parametrize(
    ("values", "says"),
    [
        ({"total": None, "items": []}, "пустое \\(null\\)"),
        ({"total": ["a", "b"], "items": []}, "список"),
        ({"total": 1, "items": "name"}, "нужен список"),
    ],
)
def test_a_template_given_null_a_list_or_a_string_for_rows_fails(tmp_path, values, says):
    from internal_tools.docs.fill_template import _render

    with pytest.raises(ToolError, match=says):
        _render(_template(tmp_path / "t.docx"), values, {}, tmp_path / "out.docx")


async def test_a_template_is_replaced_only_when_asked(settings, env):
    from internal_tools.docs.make_template import Input, TemplateField, make_template

    _example(env / "workspace" / "example.docx")
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir), session_id="ses_t")
    markup = {"example": "example.docx", "name": "weekly", "fields": [TemplateField(name="report_date", description="Дата", example="7 декабря 2026 г.")]}

    await make_template(Input(**markup), ctx)
    with pytest.raises(ToolError, match="уже есть"):
        await make_template(Input(**markup), ctx)

    assert (await make_template(Input(**markup, overwrite=True), ctx)).template == "data:templates/weekly.docx"


async def test_a_notice_in_a_dry_run_is_not_sent():
    from internal_tools.user.notify import NotifyInput, notify

    ctx = ToolContext(mode="run", settings=None, paths=None, dry_run=True)
    out = await notify(NotifyInput(message="Готово"), ctx)

    assert out.sent is False and ctx.notifications == ["Готово"] and "не отправлено" in ctx.logs[0]


@pytest.mark.parametrize(
    ("cell", "total"),
    [("Итого", True), ("ИТОГО:", True), ("Итого по месяцу", True), ("Total for Q3", True),
     ("Total Logistics LLC", False), ("Всего понемногу", False), ("Итоговый отчёт", False)],
)
def test_a_client_named_like_a_total_is_a_client(cell, total):
    from internal_tools.xlsx.aggregate import _is_total

    assert _is_total({"Клиент": cell, "Сумма": 10}, "Клиент") is total


def test_a_formula_with_no_saved_value_is_said_not_read_as_empty(tmp_path):
    from openpyxl import Workbook

    book = Workbook()
    book.active.append(["Клиент", "Сумма"])
    book.active.append(["Ромашка", "=1+2"])
    book.save(tmp_path / "f.xlsx")

    with pytest.raises(ToolError, match="B2: =1\\+2"):
        read_sheet(tmp_path / "f.xlsx")


@pytest.mark.parametrize(
    ("value", "number"),
    [("−200", -200), ("(50)", -50), ("-", None), ("—", None), ("н/д", None), ("12,5%", 12.5),
     ("1 234,56 ₽", 1234.56), ("500 руб.", 500), ("$1,234.50", 1234.5), ("1.234,56", 1234.56)],
)
def test_numbers_as_russian_tables_write_them(value, number):
    assert parse_number(value) == number


@pytest.mark.parametrize("value", ["Q3", "abc", "2026-10-12"])
def test_text_is_still_not_a_number(value):
    with pytest.raises(ValueError):
        parse_number(value)


async def test_a_client_that_reads_like_a_total_and_a_comment_stay_rows(settings, env):
    """«Итого-Сервис», «Всего за 99», «Итог.Ру» and a comment «Всего: 2 поставки» beside
    Ромашка came out as 1 row of 50; a «Всего за …» that is the sum above is a total."""
    from internal_tools.xlsx.aggregate import Input, aggregate

    _workbook(env / "workspace" / "edge.xlsx", [
        ["Клиент", "Комментарий", "Сумма"],
        ["Итого-Сервис", "", 100], ["Всего за 99", "", 200], ["Итог.Ру", "", 300], ["Ромашка", "Всего: 2 поставки", 400], ["Вектор", "", 50],
        ["Итого за октябрь", "", 1050], ["Всего:", "", 1050],
    ])
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    out = await aggregate(Input(inputs="edge.xlsx", sum_columns=["Сумма"]), ctx)

    assert (out.rows, out.totals, out.total_rows_skipped) == (5, {"Сумма": 1050}, 2)


@pytest.mark.parametrize(("value", "number"), [("NaN", None), (float("nan"), None), ("(−50)", -50), ("(50)", -50)])
def test_nan_is_an_empty_cell_and_a_negative_twice_is_negative(value, number):
    assert parse_number(value) == number


@pytest.mark.parametrize("value", ["inf", "-Infinity", "1e999", float("inf")])
def test_infinity_is_not_a_number_to_sum(value):
    with pytest.raises(ValueError):
        parse_number(value)


async def test_a_long_table_is_read_in_parts(settings, env):
    """Rows 101–150 of 6000: the chat repeated one call 16 times, read_table had no offset."""
    from internal_tools.xlsx.read_table import ReadInput, read_table

    _workbook(env / "workspace" / "big.xlsx", [["N"], *[[i] for i in range(1, 201)]])
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    part = await read_table(ReadInput(path="big.xlsx", offset=100, max_rows=50), ctx)
    last = await read_table(ReadInput(path="big.xlsx", offset=150, max_rows=100), ctx)

    assert [r["N"] for r in part.rows] == list(range(101, 151)) and part.next_offset == 150 and part.total_rows == 200
    assert last.rows[-1]["N"] == 200 and last.next_offset is None


async def test_a_cell_that_is_not_a_number_is_named_with_its_file_and_row(settings, env):
    from internal_tools.xlsx.aggregate import Input, aggregate

    _workbook(env / "workspace" / "a.xlsx", [["Клиент", "Сумма"], ["Вектор", 10]])
    _workbook(env / "workspace" / "b.xlsx", [["Клиент", "Сумма"], ["Ромашка", 5], ["Лилия", "Q3"]])
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    with pytest.raises(ToolError, match="«Сумма» не число: файл `b.xlsx`, строка «Лилия»"):
        await aggregate(Input(inputs=["a.xlsx", "b.xlsx"], sum_columns=["Сумма"]), ctx)


async def test_text_that_starts_with_equals_is_written_as_text(settings, env, tmp_path):
    """A subject «=HYPERLINK("https://…","Открыть счёт")» became a live link in the file."""
    import zipfile

    from internal_tools.xlsx.write_table import WriteInput, write_table

    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir), session_id="ses_w")
    rows = [{"Тема": '=HYPERLINK("https://example.com/x","Открыть счёт")', "Сумма": "=1+1", "Текст": "строка\x0bдругая"}]

    out = await write_table(WriteInput(rows=rows, output_name="formulas.xlsx"), ctx)
    path = ctx.read_path(out.path)

    xml = zipfile.ZipFile(path).read("xl/worksheets/sheet1.xml").decode()
    assert "<f>" not in xml
    assert read_sheet(path)[1][0][:2] == ('=HYPERLINK("https://example.com/x","Открыть счёт")', "=1+1")

    with pytest.raises(ToolError, match="набор полей"):
        await write_table(WriteInput(rows=[{"x": {"a": 1}}], output_name="dict.xlsx"), ctx)


async def test_totals_with_units_or_what_to_pay_are_totals_wherever_they_stand(settings, env):
    """«Итого к оплате», «Итого с НДС», «в т.ч. НДС», «ИТОГО (руб.)», «Итого, руб.»: 1620
    instead of 300, and the chat said «Всего к оплате: 1620»; «Итого» in the date column
    with the client empty made a group «—»."""
    from internal_tools.xlsx.aggregate import Input, aggregate

    _workbook(env / "workspace" / "pay.xlsx", [
        ["Клиент", "Сумма"], ["Альфа", 100], ["Бета", 200], ["Итого к оплате", 300], ["Итого с НДС", 360],
        ["в т.ч. НДС 20%", 60], ["ИТОГО (руб.)", 300], ["Итого, руб.", 300],
    ])
    _workbook(env / "workspace" / "dates.xlsx", [["Дата", "Клиент", "Сумма"], ["01.10", "Альфа", 100], ["02.10", "Бета", 200], ["Итого", None, 300]])
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    paid = await aggregate(Input(inputs="pay.xlsx", sum_columns=["Сумма"]), ctx)
    grouped = await aggregate(Input(inputs="dates.xlsx", sum_columns=["Сумма"], group_by="Клиент"), ctx)

    assert (paid.rows, paid.totals) == (2, {"Сумма": 300})
    assert grouped.totals == {"Сумма": 300} and [g.key for g in grouped.groups] == ["Бета", "Альфа"]


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-8", "cp1251"])
def test_a_csv_in_any_office_encoding_is_read(tmp_path, encoding):
    """Excel's «Unicode text» (UTF-16) failed with a raw csv error, and docs.read gave
    text full of zero characters."""
    from internal_tools.docs.reader import read_document

    path = tmp_path / "export.csv"
    path.write_bytes("Клиент\tСумма\r\nРомашка\t100\r\n".encode(encoding))

    assert read_sheet(path)[1][0][0] == "Ромашка"
    assert "Ромашка" in read_document(path) and "\x00" not in read_document(path)


async def test_a_comment_that_reads_like_a_total_leaves_its_row_alone(settings, env):
    """«в т.ч. НДС 200», «В том числе доставка», «Итого», «Including VAT» in the comment
    column: 1 row of 50 instead of 5 of 2250 — silently, in a sum of money."""
    from internal_tools.xlsx.aggregate import Input, aggregate

    _workbook(env / "workspace" / "comment.xlsx", [
        ["Клиент", "Комментарий", "Сумма"], ["Альфа", "в т.ч. НДС 200", 1000], ["Бета", "В том числе доставка", 500],
        ["Гамма", "Итого", 400], ["Дельта", "Including VAT", 300], ["Вектор", "", 50],
    ])
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    out = await aggregate(Input(inputs="comment.xlsx", sum_columns=["Сумма"]), ctx)

    assert (out.rows, out.totals, out.total_rows_skipped) == (5, {"Сумма": 2250}, 0)

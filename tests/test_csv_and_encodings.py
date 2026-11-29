"""CSV separators and text encodings, as office files come: «Сумма, руб.» in a `;` file
was split by commas, one extra field made the whole file one column, a cp1251 byte in
UTF-8 text made all of it gibberish, UTF-16 of odd length raised."""

from __future__ import annotations

import pytest

from common.tools import ToolError
from common.utils import decode_text
from internal_tools.xlsx.sheets import csv_delimiter, read_sheet

TEXT = "ФИО;Отдел;Оклад\nИванов Иван;Продажи;85000\nПетрова Анна;Бухгалтерия;92000\n"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1251", "koi8_r", "cp866", "utf-16"])
def test_the_encodings_office_files_come_in(encoding):
    assert decode_text(TEXT.encode(encoding)) == TEXT


def test_a_stray_byte_in_utf8_shows_as_itself_not_the_whole_file_as_cp1251():
    raw = TEXT.encode("utf-8") + b"\xc8" + "тог".encode("utf-8")

    text = decode_text(raw)

    assert text.startswith(TEXT) and "�" in text


def test_utf16_of_odd_length_does_not_raise():
    assert decode_text(b"\xff\xfe" + "Привет".encode("utf-16-le") + b"\x00").startswith("Привет")


def test_a_comma_in_the_header_of_a_semicolon_file(tmp_path):
    path = tmp_path / "s.csv"
    path.write_text("Клиент;Сумма, руб.;Дата\nАльфа;1500;01.11\nБета;200;02.11\n", encoding="cp1251")

    columns, rows = read_sheet(path)

    assert columns == ["Клиент", "Сумма, руб.", "Дата"] and rows[0] == ("Альфа", "1500", "01.11")
    assert csv_delimiter(path) == ";"


def test_an_extra_field_in_one_row_keeps_the_separator_and_the_cell(tmp_path):
    path = tmp_path / "s.csv"
    path.write_text("a,b,c\n1,2,3\n4,5,6,лишнее\n7,8,9\n", encoding="utf-8")

    columns, rows = read_sheet(path)

    assert columns == ["a", "b", "c", "col_4"] and rows[1][3] == "лишнее"


def test_the_separator_can_be_named(tmp_path):
    path = tmp_path / "s.csv"
    path.write_text("a;b|c\n1;2|3\n", encoding="utf-8")

    assert read_sheet(path, delimiter="|")[0] == ["a;b", "c"]
    assert read_sheet(path, delimiter=";")[0] == ["a", "b|c"]
    with pytest.raises(ToolError, match="не подходит"):
        read_sheet(path, delimiter=":")


async def test_docs_read_finds_lines_in_a_long_document(settings, env):
    """33 calls of docs.read, window by window, to find five marks in a long file."""
    from common.tools import ToolContext
    from executor.paths import WorkspacePaths
    from internal_tools.docs.read import Input, read

    lines = [f"Строка {i}: обычный текст" for i in range(3000)]
    lines[1200] = "Строка 1200: МЕТКА-А здесь"
    lines[2900] = "Строка 2900: метка-а снова"
    (env / "workspace" / "long.txt").write_text("\n".join(lines), encoding="utf-8")
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    out = await read(Input(path="long.txt", find="метка-а"), ctx)

    assert out.documents[0].matches == 2
    assert "МЕТКА-А здесь" in out.text and "метка-а снова" in out.text and "Строка 1199" in out.text
    offset = int(out.text.split("[offset ", 1)[1].split("]", 1)[0])
    assert (await read(Input(path="long.txt", offset=offset, max_chars=100), ctx)).text.startswith("Строка 1199")

    missing = await read(Input(path="long.txt", find="нет такого"), ctx)
    assert missing.documents[0].matches == 0 and "не найдено" in missing.text


async def test_lock_and_hidden_files_are_not_listed_and_a_broken_one_does_not_stop_the_rest(settings, env):
    from common.tools import ToolContext
    from executor.paths import WorkspacePaths
    from internal_tools.docs.read import Input as ReadIn, read
    from internal_tools.fs.list import Input as ListIn, list_files

    folder = env / "workspace" / "Отчёты"
    folder.mkdir()
    (folder / "a.txt").write_text("первый", encoding="utf-8")
    (folder / "~$a.docx").write_bytes(b"lock")
    (folder / ".hidden.txt").write_text("x", encoding="utf-8")
    (folder / "broken.docx").write_bytes(b"not a zip")
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    listed = [f.name for f in (await list_files(ListIn(folder="Отчёты"), ctx)).files]
    assert listed == ["a.txt", "broken.docx"]
    assert len((await list_files(ListIn(folder="Отчёты", hidden=True), ctx)).files) == 4

    out = await read(ReadIn(path=["Отчёты/a.txt", "Отчёты/broken.docx"]), ctx)
    assert "первый" in out.text and "broken.docx» не открывается как .docx" in out.documents[1].error
    assert str(env) not in out.text

    with pytest.raises(ToolError, match="не открывается"):
        await read(ReadIn(path="Отчёты/broken.docx"), ctx)


@pytest.mark.parametrize("target, says", [("Отчёт.docx", "не текстовый"), ("data.xlsx", "не текстовый"), ("data:templates/t.txt", "шаблоны")])
def test_fs_write_does_not_put_text_where_text_breaks_a_file(settings, env, target, says):
    from common.tools import ToolContext
    from executor.paths import WorkspacePaths
    from internal_tools.fs.write import Input, _check

    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    with pytest.raises(ToolError, match=says):
        _check(Input(path=target, content="текст"), ctx)

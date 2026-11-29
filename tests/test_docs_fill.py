"""docs.fill_template in the tasks' own template language: `order.items` is the field
named so, not «<built-in method items of dict>», and a set of fields printed as one value
is refused, not printed as «{'d': 1}»."""

from __future__ import annotations

import pytest

from common.tools import ToolError


def _template(path, text: str):
    from docx import Document

    document = Document()
    document.add_paragraph(text)
    document.save(str(path))

    return path


def _text(path) -> str:
    from docx import Document

    return "\n".join(p.text for p in Document(str(path)).paragraphs)


def test_fields_named_like_dict_methods_are_the_fields(tmp_path):
    from internal_tools.docs.fill_template import _render

    template = _template(tmp_path / "t.docx", "Заказ: позиций {{ order.items }}, значения {{ order.values }}, ключ {{ order.keys }}")
    out = tmp_path / "out.docx"

    _render(template, {"order": {"items": 3, "values": 10, "keys": "K-1"}}, {}, out)

    assert _text(out) == "Заказ: позиций 3, значения 10, ключ K-1"


def test_the_task_filters_work_in_a_template(tmp_path):
    from internal_tools.docs.fill_template import _render

    template = _template(tmp_path / "t.docx", "Итого {{ total | format_number }} на {{ day | format_date }}")
    out = tmp_path / "out.docx"

    _render(template, {"total": 1435500, "day": "2026-10-25"}, {}, out)

    assert _text(out) == "Итого 1 435 500 на 25.10.2026"


def test_a_set_of_fields_printed_as_one_value_is_refused(tmp_path):
    from internal_tools.docs.fill_template import _render

    template = _template(tmp_path / "t.docx", "Отчёт о продажах за {{ period }}")

    with pytest.raises(ToolError, match="`period` — набор полей"):
        _render(template, {"period": {"d": 1}}, {}, tmp_path / "out.docx")


def test_what_a_template_prints_however_deep_the_value_sits(tmp_path):
    """«Итог: None руб.», «True», «{'a': 1, 'b': 2}» through `| string`; and a list the
    template joins was refused as «список»."""
    from internal_tools.docs.fill_template import _render

    template = _template(
        tmp_path / "t.docx",
        "Итог: {{ order.total }} руб.; срочно: {{ order.urgent }}; кто: {{ names | join(', ') }}; сумма {{ amount | format_number(2) }}",
    )
    out = tmp_path / "out.docx"

    _render(template, {"order": {"total": None, "urgent": True}, "names": ["Иванов", "Петров"], "amount": "1 234,50"}, {}, out)

    assert _text(out) == "Итог:  руб.; срочно: да; кто: Иванов, Петров; сумма 1 234,50"

    with pytest.raises(ToolError, match="набор полей"):
        _render(_template(tmp_path / "s.docx", "Объект: {{ obj | string }}"), {"obj": {"a": 1, "b": 2}}, {}, tmp_path / "s_out.docx")


async def test_classify_has_no_words_in_a_result_of_none(settings, env):
    from common.tools import ToolContext
    from executor.paths import WorkspacePaths
    from internal_tools.llm.classify import ClassifyInput, classify

    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))

    with pytest.raises(ToolError, match="ни одного слова"):
        await classify(ClassifyInput(input={"text": "—"}, labels=["счёт", "акт"]), ctx)


def test_extract_takes_no_empty_value_for_a_required_field():
    """{"inn": ""} for a required ИНН the text did not have went on as «ok»."""
    from internal_tools.llm.extract import _empty_required

    schema = {"type": "object", "required": ["inn", "client"], "properties": {
        "inn": {"type": "string"}, "client": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}},
    }}

    assert _empty_required({"inn": "", "client": {"name": " "}}, schema) == ["inn", "client.name"]
    assert _empty_required({"inn": "7701", "client": {"name": "Ромашка"}}, schema) == []


async def test_a_whole_docs_read_result_is_text_to_a_model_step(settings, env):
    """`{{ doc.output }}` was refused as «путь к файлу» for the paths in its `documents`."""
    from common.tools import ToolContext
    from executor.paths import WorkspacePaths
    from internal_tools.llm.inputs import gather_text

    (env / "workspace" / "a.txt").write_text("Счёт № 5")
    ctx = ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))
    read = {"text": "Счёт № 5", "documents": [{"path": "a.txt", "truncated": False, "text_length": 8}]}

    assert "Счёт № 5" in gather_text(read, ctx)

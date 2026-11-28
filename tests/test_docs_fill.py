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

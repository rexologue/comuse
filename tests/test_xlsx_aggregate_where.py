"""Only the rows asked for (both models tried to filter by status and could not), and the
totals rows left out are named, not silently dropped."""

from __future__ import annotations

import pytest
from openpyxl import Workbook
from pydantic import ValidationError

from common.tools import ToolContext
from executor.paths import WorkspacePaths
from internal_tools.xlsx.aggregate import Input, aggregate


@pytest.fixture
def ctx(settings, env):
    _invoices(env / "workspace" / "s.xlsx")
    return ToolContext(mode="chat", settings=settings, paths=WorkspacePaths(env / "workspace", settings.storage.data_dir))


def _invoices(path):
    wb = Workbook()
    ws = wb.active
    ws.append(["Контрагент", "Сумма", "Статус"])
    for row in [("Альфа", 100, "оплачен"), ("Бета", 40, "Не оплачен "), ("Альфа", 60, "не оплачен"), (None, 200, None)]:
        ws.append(row)
    ws.cell(row=5, column=1, value="Итого")
    wb.save(path)


async def test_where_keeps_only_matching_rows_and_totals_are_named(ctx):
    out = await aggregate(Input(inputs="s.xlsx", sum_columns=["Сумма"], group_by="Контрагент", where=[{"column": "Статус", "equals": "не оплачен"}]), ctx)

    assert out.totals == {"Сумма": 100.0} and {g.key: g.sums["Сумма"] for g in out.groups} == {"Альфа": 60.0, "Бета": 40.0}
    assert out.rows_filtered_out == 1
    assert out.skipped_rows == ["«Итого»"]


async def test_totals_can_be_counted_when_asked(ctx):
    out = await aggregate(Input(inputs="s.xlsx", sum_columns=["Сумма"], skip_totals=False), ctx)

    assert out.totals == {"Сумма": 400.0} and out.skipped_rows == []


def test_a_condition_has_exactly_one_comparison():
    with pytest.raises(ValidationError, match="ровно одно"):
        Input(inputs="s.xlsx", where=[{"column": "Статус"}])

"""foreach over `| map(...)`, `| selectattr(...)` or `range(2)` always failed («foreach
ожидает список, получено generator»), and a `when` over `| select…` was always true."""

from __future__ import annotations

import pytest

from common import templating

CTX = {"found": {"output": {"messages": [{"uid": 1, "seen": True}, {"uid": 2, "seen": False}]}}}


@pytest.mark.parametrize("expr, value", [
    ("found.output.messages | map(attribute='uid')", [1, 2]),
    ("found.output.messages | selectattr('seen') | list", [{"uid": 1, "seen": True}]),
    ("found.output.messages | rejectattr('uid', 'eq', 1)", [{"uid": 2, "seen": False}]),
    ("range(2)", [0, 1]),
])
def test_a_lazy_result_is_a_list(expr, value):
    assert templating.evaluate(expr, CTX) == value


def test_a_condition_that_selects_nothing_is_false():
    assert not templating.evaluate("found.output.messages | selectattr('uid', 'eq', 9)", CTX)
    assert templating.evaluate("found.output.messages | selectattr('uid', 'eq', 2)", CTX)


@pytest.mark.parametrize("spec, says", [
    ({"variables": {"day": "{{ day | default(today) }}"}}, "сама на себя"),
    ({"steps": [{"id": "s", "tool": "fs.list", "args": {}, "when": "loop.index > 1"}]}, "loop"),
    ({"variables": {"x": "1"}, "steps": [{"id": "each", "foreach": "{{ [1, 2] }}", "as": "x", "steps": [{"id": "s", "tool": "fs.list", "args": {}}]}]}, "уже занято"),
    ({"steps": [{"id": "each", "foreach": "{{ [1, 2] }}", "as": "today", "steps": [{"id": "s", "tool": "fs.list", "args": {}}]}]}, "уже занято"),
])
def test_names_a_run_would_not_have_are_refused(spec, says):
    from common.tools import discover
    from compiler.validate import SpecError, validate_spec

    catalog = {name: tool.manifest() for name, tool in discover().items()}
    data = {"title": "t", "steps": [{"id": "files", "tool": "fs.list", "args": {}}], **spec}

    with pytest.raises(SpecError, match=says):
        validate_spec(data, catalog)


def test_last_with_a_weekday_is_the_last_such_weekday_of_the_month():
    """«последняя пятница» became 22-28 FRI (the fourth), «0 9 last * MON» ran only when a
    month ended on a Monday."""
    from datetime import datetime, timezone

    from common.cron import cron_trigger, describe_schedule

    trigger = cron_trigger("0 9 last * FRI")
    fires, after = [], datetime(2026, 11, 1, tzinfo=timezone.utc)
    for _ in range(3):
        after = trigger.get_next_fire_time(None, after)
        fires.append(after.date().isoformat())
        after = after.replace(hour=23)

    assert fires == ["2026-11-27", "2026-12-25", "2027-01-29"]
    assert describe_schedule("cron", "0 9 last * FRI") == "в последнюю пятницу месяца в 09:00"
    with pytest.raises(ValueError, match="только с одним днём"):
        cron_trigger("0 9 last * MON-FRI")

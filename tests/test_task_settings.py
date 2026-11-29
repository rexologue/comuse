"""Task settings: a tool declares them with defaults (mail.send: drafts); the user sets a
value for one step, and it holds while that step is the same — its command, arguments,
the data it takes. Nothing is carried: a changed step runs on the default again."""

from __future__ import annotations

import pytest

from common.errors import ApiError
from common.schemas.task import TaskSpec
from common.tools import discover
from common.tools.settings import fingerprint, resolve
from compiler import task_settings


CATALOG = {name: spec.manifest() for name, spec in discover().items()}


def _task(to_client: str = "client@x.test", variables: dict | None = None, find_folder: str = "Входящие") -> TaskSpec:
    return TaskSpec.model_validate({
        "title": "t",
        "variables": variables or {},
        "steps": [
            {"id": "files", "tool": "fs.list", "args": {"folder": find_folder}},
            {"id": "to_boss", "tool": "mail.send", "args": {"account": "w", "to": ["{{ files.output.files[0].name }}"], "subject": "s", "body": "b"}},
            {"id": "to_client", "tool": "mail.send", "args": {"account": "w", "to": [to_client], "subject": "s", "body": "b"}},
        ],
    })


TASK = _task()
SEND = {"field": "send_directly"}


def _step(spec, step_id):
    return next(s for s in spec.all_steps() if s.id == step_id)


def test_nothing_set_is_nothing_stored_and_every_step_sends_to_drafts():
    assert resolve({}, TASK, _step(TASK, "to_boss")) == {}

    view = task_settings.view({}, TASK, CATALOG, [])
    assert [(item["step"], item["fields"][0]["value"], item["fields"][0]["effective"]) for item in view] == [
        ("to_boss", None, False), ("to_client", None, False),
    ]


def test_a_value_is_for_one_step_only():
    settings = task_settings.apply({}, [{**SEND, "step": "to_client", "value": True}], [TASK], CATALOG)

    assert resolve(settings, TASK, _step(TASK, "to_client")) == {"send_directly": True}
    assert resolve(settings, TASK, _step(TASK, "to_boss")) == {}


def test_null_or_the_default_takes_it_back():
    settings = task_settings.apply({}, [{**SEND, "step": "to_client", "value": True}], [TASK], CATALOG)

    assert task_settings.apply(settings, [{**SEND, "step": "to_client", "value": None}], [TASK], CATALOG) == {}
    assert task_settings.apply(settings, [{**SEND, "step": "to_client", "value": False}], [TASK], CATALOG) == {}


@pytest.mark.parametrize("changed", [
    _task(to_client="other@x.test"),               # another recipient
    _task(variables={"day": "{{ today }}"}),       # the task's variables
    _task(find_folder="Архив"),                    # to_boss takes its address from `files`
])
def test_a_step_that_changed_runs_on_the_default_again(changed):
    """A step's value is for what it did when it was set: «send at once» to the client does
    not pass to a letter to someone else."""
    settings = task_settings.apply({}, [{**SEND, "step": "to_client", "value": True}, {**SEND, "step": "to_boss", "value": True}], [TASK], CATALOG)

    after = {step: resolve(settings, changed, _step(changed, step)) for step in ("to_boss", "to_client")}
    before = {step: resolve(settings, TASK, _step(TASK, step)) for step in ("to_boss", "to_client")}

    assert before == {"to_boss": {"send_directly": True}, "to_client": {"send_directly": True}}
    assert {} in after.values()
    assert task_settings.notes(settings, TASK, changed, CATALOG)


def test_a_renamed_step_is_a_new_step():
    renamed = TaskSpec.model_validate({**TASK.dump(), "steps": [*TASK.dump()["steps"][:2], {**TASK.dump()["steps"][2], "id": "client_letter"}]})
    settings = task_settings.apply({}, [{**SEND, "step": "to_client", "value": True}], [TASK], CATALOG)

    assert resolve(settings, renamed, _step(renamed, "client_letter")) == {}
    [note] = task_settings.notes(settings, TASK, renamed, CATALOG)
    assert "to_client" in note and "шага в новой версии нет" in note


def test_an_unchanged_step_keeps_its_value_across_versions():
    other = TaskSpec.model_validate({**TASK.dump(), "title": "Другое название"})
    settings = task_settings.apply({}, [{**SEND, "step": "to_client", "value": True}], [TASK], CATALOG)

    assert resolve(settings, other, _step(other, "to_client")) == {"send_directly": True}
    assert task_settings.notes(settings, TASK, other, CATALOG) == []
    assert task_settings.keep(settings, [other]) == settings
    assert task_settings.keep(settings, [_task(to_client="other@x.test")]) == {}


def test_the_fingerprint_follows_the_data_a_step_takes():
    assert fingerprint(TASK, "to_boss") != fingerprint(_task(find_folder="Архив"), "to_boss")
    # to_client takes nothing from `files`.
    assert fingerprint(TASK, "to_client") == fingerprint(_task(find_folder="Архив"), "to_client")


def test_a_value_is_set_on_the_version_asked_for():
    draft = _task(to_client="other@x.test")
    settings = task_settings.apply({}, [{**SEND, "step": "to_client", "value": True, "version_id": "ver_d"}], [TASK, draft], CATALOG, ["ver_a", "ver_d"])

    assert resolve(settings, draft, _step(draft, "to_client")) == {"send_directly": True}
    assert resolve(settings, TASK, _step(TASK, "to_client")) == {}


@pytest.mark.parametrize("change", [
    {"field": "send_directly", "value": True},                            # no step
    {"field": "send_directly", "step": "ghost", "value": True},           # no such step
    {"field": "send_directly", "step": "files", "value": True},           # fs.list has no settings
    {"field": "send_directly", "step": "to_boss", "value": "yes"},        # not a bool
])
def test_changes_are_checked_all_or_nothing(change):
    with pytest.raises(ApiError) as e:
        task_settings.apply({}, [{**SEND, "step": "to_client", "value": True}, change], [TASK], CATALOG)

    assert e.value.status_code == 422


def test_the_agent_tells_the_values_in_words():
    settings = task_settings.apply({}, [{**SEND, "step": "to_client", "value": True}], [TASK], CATALOG)

    text = task_settings.lines(task_settings.view(settings, TASK, CATALOG, [{"id": "to_client", "text": "Письмо клиенту"}]))

    assert any("Шаг «Письмо клиенту» (to_client): Отправлять письма сразу — включено, своё значение шага" in line for line in text)
    assert any("(to_boss): Отправлять письма сразу — выключено (по умолчанию)" in line for line in text)


def test_settings_kept_the_old_way_are_not_read():
    """Values for the whole task (the old format) could send a new letter at once: such a
    task runs on the defaults until its steps are set again."""
    old = {"mail": {"mail.send": {"send_directly": {"all": True}}}}

    assert resolve(old, TASK, _step(TASK, "to_client")) == {}

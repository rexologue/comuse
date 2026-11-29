"""Editing a task without the LLM: a whole spec or a JSON Patch becomes a draft version."""

from __future__ import annotations

import pytest

from common.errors import ApiError
from common.schemas.task import TaskSpec
from common.tools import discover
from common.tools.definition import snapshot
from common.storage.db import session
from common.storage.models import TaskVersion
from compiler import store
from compiler.compile import Compiler


CATALOG = {name: spec.manifest() for name, spec in discover().items()}

SPEC = {
    "title": "Сводка",
    "trigger": {"type": "cron", "expr": "0 9 * * MON"},
    "steps": [{"id": "files", "tool": "fs.list", "args": {"folder": "Отчёты", "pattern": "*.xlsx"}}],
}


class _Main:
    async def tools(self):
        return CATALOG


def _compiler(settings) -> Compiler:
    return Compiler(settings, llm=None, main=_Main())


def _task() -> str:
    spec = TaskSpec.model_validate(SPEC)
    version = store.create_task(spec, session_id="ses_1", cards=[], summary="", settings={}, tools=snapshot(spec.tools(), CATALOG))
    return version.task_id


async def test_json_patch_edit_makes_a_draft_with_a_diff(settings):
    task_id = _task()

    result = await _compiler(settings).edit(
        task_id, spec=None, ops=[{"op": "replace", "path": "/trigger/expr", "value": "0 9 * * FRI"}], summary=None
    )

    version = store.get_version(task_id, result["version_id"])
    assert version.status == "draft" and version.created_by == "manual" and version.session_id is None
    assert any("пятницам" in line for line in result["diff"])


async def test_whole_spec_edit(settings):
    task_id = _task()
    changed = {**SPEC, "steps": [{"id": "files", "tool": "fs.list", "args": {"folder": "Архив"}}]}

    result = await _compiler(settings).edit(task_id, spec=changed, ops=None, summary="Другая папка")

    assert result["summary"] == "Другая папка"
    assert store.get_version(task_id, result["version_id"]).spec["steps"][0]["args"]["folder"] == "Архив"


@pytest.mark.parametrize(
    ("spec", "ops"),
    [
        (None, None),                                                         # nothing to apply
        (SPEC, [{"op": "remove", "path": "/title"}]),                         # both at once
        (None, [{"op": "replace", "path": "/steps/0/tool", "value": "fs.nope"}]),  # fails the checks
        (None, [{"op": "remove", "path": "/nowhere"}]),                       # patch does not apply
        (None, [{"op": "replace", "path": "/title", "value": "Сводка"}]),     # changes nothing
    ],
)
async def test_bad_edits_are_refused(settings, spec, ops):
    task_id = _task()

    with pytest.raises(ApiError):
        await _compiler(settings).edit(task_id, spec=spec, ops=ops, summary=None)


async def test_agent_dry_run_reports_the_run_as_is():
    from agent_loop import meta_tools

    class Main:
        async def post(self, path, json=None):
            assert path == "/runs" and json == {"task_version_id": "ver_1", "dry_run": True, "wait": True}
            return {"id": "run_1", "status": "failed", "error": "Шаг `files`: нет папки",
                    "steps": [{"step_key": "files", "status": "error", "error": "нет папки"},
                              {"step_key": "write", "status": "ok", "logs": ["Пробный запуск: записал бы в «a.txt»"], "output": {"path": "a.txt"}}]}

    result = await meta_tools.call(Main(), "ses_1", "task_dry_run", {"task_id": "task_1", "version_id": "ver_1"})

    assert result["output"]["status"] == "failed" and result["output"]["dry_run"] is True
    assert result["output"]["steps"][0] == {"step": "files", "status": "error", "error": "нет папки", "logs": [], "output": None}
    # What a step would have done reaches the model: it says «записал бы», not «записал».
    assert result["output"]["steps"][1]["logs"] == ["Пробный запуск: записал бы в «a.txt»"]
    assert "сделал бы" in result["output"]["next"]


async def test_a_second_change_keeps_the_first_one(settings):
    """After approval, changes asked one after another build on each other, not each on
    the approved version: approving the last draft must not lose the earlier change."""
    task_id = _task()
    first = store.base_version(task_id)
    store.approve(task_id, first.id, CATALOG)
    compiler = _compiler(settings)

    cc = await compiler.edit(task_id, spec=None, ops=[{"op": "replace", "path": "/steps/0/args/folder", "value": "Архив"}], summary=None)
    day = await compiler.edit(task_id, spec=None, ops=[{"op": "replace", "path": "/trigger/expr", "value": "0 9 * * FRI"}], summary=None)

    latest = store.get_version(task_id, day["version_id"])
    assert latest.spec["steps"][0]["args"]["folder"] == "Архив"
    assert latest.spec["trigger"]["expr"] == "0 9 * * FRI"
    assert latest.parent_version_id == cc["version_id"]
    assert store.get_version(task_id, cc["version_id"]).status == "superseded"


async def test_what_waits_for_the_user_is_the_draft_itself(settings):
    """No approval records of their own: the draft version is the approval, so a newer
    draft or archiving the task leaves nothing stale behind."""
    from main import views

    task_id = _task()
    compiler = _compiler(settings)

    first = await compiler.edit(task_id, spec=None, summary=None, ops=[{"op": "replace", "path": "/title", "value": "Первая"}])
    second = await compiler.edit(task_id, spec=None, summary=None, ops=[{"op": "replace", "path": "/title", "value": "Вторая"}])

    assert [(d["version_id"], d["title"]) for d in views.pending_drafts()] == [(second["version_id"], "Вторая")]
    assert store.get_version(task_id, first["version_id"]).status == "superseded"

    store.set_status(task_id, "archive")
    assert views.pending_drafts() == []


async def test_a_new_draft_is_announced_to_the_chat_it_came_from(settings):
    from main.events import EventBus
    from main.orchestrator import Orchestrator

    class Compiler:
        async def post(self, path, json=None, **_):
            return {"task_id": "task_1", "version_id": "ver_1", "title": "Сводка"}

    class Registry:
        def client(self, name):
            return Compiler()

    bus = EventBus()
    seen = []
    bus.publish = lambda type_, payload: seen.append((type_, payload))

    await Orchestrator(Registry(), bus).patch({"task_id": "task_1", "instruction": "x", "session_id": "ses_1"})

    assert seen == [("task.draft", {"task_id": "task_1", "version_id": "ver_1", "session_id": "ses_1", "title": "Сводка"})]


async def test_every_change_of_a_step_shows_in_the_diff(settings):
    task_id = _task()
    compiler = _compiler(settings)

    result = await compiler.edit(
        task_id, spec=None, summary=None,
        ops=[{"op": "add", "path": "/steps/0/on_error", "value": "retry"}, {"op": "add", "path": "/steps/0/retries", "value": 2}],
    )
    assert any("при ошибке: fail → retry" in line and "повторов: 0 → 2" in line for line in result["diff"])

    result = await compiler.edit(task_id, spec=None, summary=None, ops=[{"op": "add", "path": "/variables/boss", "value": "a@company.local"}])
    assert any("переменные" in line and "boss" in line for line in result["diff"])


async def test_an_edit_made_meanwhile_is_not_superseded(settings):
    task_id = _task()
    base = store.base_version(task_id)

    # Someone saved an edit while this one was being prepared on `base`.
    await _compiler(settings).edit(task_id, spec=None, summary=None, ops=[{"op": "replace", "path": "/title", "value": "Другая"}])

    with pytest.raises(ApiError) as e:
        store.add_version(task_id, TaskSpec.model_validate(SPEC), parent=base, patch=None, cards=[], summary="", created_by="llm", session_id=None, tools={})
    assert e.value.status_code == 409


def test_a_broken_card_or_schema_of_an_own_command_breaks_nothing():
    from compiler.cards import build_cards
    from compiler.prompts import format_catalog
    from compiler.validate import validate_spec

    manifest = {
        **CATALOG["fs.list"], "name": "demo.odd", "title": "Странная", "card": "Сумма {amount:.2f} {0} {",
        "input_schema": {"type": "object", "properties": {"amount": True}}, "source": "external",
    }
    catalog = {**CATALOG, "demo.odd": manifest}
    spec = validate_spec({"title": "x", "steps": [{"id": "a", "tool": "demo.odd", "args": {"amount": 5}}]}, catalog)

    assert build_cards(spec, catalog)[0]["text"] == "Странная"
    assert "demo.odd" in format_catalog(catalog)


async def test_chat_only_tools_are_not_offered_to_tasks(settings):
    catalog = await _compiler(settings).catalog()

    assert "tools.draft" not in catalog and "fs.list" in catalog


LETTERS = {
    "title": "Письма",
    "steps": [
        {"id": "to_boss", "tool": "mail.send", "args": {"account": "work", "to": ["boss@company.local"], "subject": "Отчёт", "body": "Во вложении"}},
        {"id": "to_chief", "tool": "mail.send", "args": {"account": "work", "to": ["chief@company.local"], "subject": "Отчёт", "body": "Во вложении"}},
    ],
}
DIRECTLY = {"tool": "mail.send", "field": "send_directly"}


def _approved_letters() -> str:
    from compiler import task_settings

    spec = TaskSpec.model_validate(LETTERS)
    version = store.create_task(spec, session_id="ses_1", cards=[], summary="", settings={}, tools=snapshot(spec.tools(), CATALOG))
    store.approve(version.task_id, version.id, CATALOG)

    # Sent straight away, all but the chief's letter, which goes to drafts.
    settings = task_settings.apply({}, [{**DIRECTLY, "value": True}, {**DIRECTLY, "step": "to_chief", "value": False}], spec, CATALOG)
    store.set_settings(version.task_id, settings)
    return version.task_id


async def test_a_renamed_step_keeps_its_own_setting(settings):
    """Renaming to_chief → to_head made its letter go out directly, and the diff said nothing."""
    from common.tools.settings import resolve

    task_id = _approved_letters()

    result = await _compiler(settings).edit(task_id, spec=None, ops=[{"op": "replace", "path": "/steps/to_chief/id", "value": "to_head"}], summary=None)
    assert any("переименован: to_chief → to_head (его настройки остаются)" in line for line in result["diff"])
    assert not any(line.startswith(("+ новый шаг", "− убран шаг")) for line in result["diff"])

    store.approve(task_id, result["version_id"], CATALOG)

    task = store.get_task(task_id)
    assert resolve(task.settings, "mail.send", "to_head") == {"send_directly": False}
    assert resolve(task.settings, "mail.send", "to_boss") == {"send_directly": True}


async def test_a_step_setting_that_does_not_pass_on_is_in_the_diff(settings):
    """The chief's letter gone, a new one in its place with other arguments and a new
    id: not the same step, and the diff says its own «drafts» does not pass on."""
    task_id = _approved_letters()

    other = {"id": "to_head", "tool": "mail.send", "args": {"account": "work", "to": ["head@company.local"], "subject": "Итоги", "body": "Сводка"}}
    spec = {**LETTERS, "steps": [LETTERS["steps"][0], other, {**other, "id": "to_all", "args": {**other["args"], "to": ["all@company.local"]}}]}

    result = await _compiler(settings).edit(task_id, spec=spec, ops=None, summary=None)

    [line] = [line for line in result["diff"] if "своя настройка" in line]
    assert "шага to_chief (выключено)" in line and "значение задачи: включено" in line

    again = await _compiler(settings).diff(task_id, result["version_id"])
    assert line in again["lines"]


async def test_an_edit_tells_the_chat_the_settings_as_they_are_now(settings):
    """The user turned direct sending on after the task was made; the chat still said
    the letters would go to drafts, from what compile had told it."""
    from agent_loop import meta_tools

    task_id = _approved_letters()

    result = await _compiler(settings).edit(task_id, spec=None, ops=[{"op": "replace", "path": "/steps/to_boss/args/subject", "value": "Итоги"}], summary=None)

    assert result["settings"][0].startswith("Отправлять письма сразу: включено.")
    assert any("(to_chief): выключено, своё значение шага" in line for line in result["settings"])

    class Main:
        async def post(self, path, json=None):
            return result

    patched = await meta_tools.call(Main(), "ses_1", "task_patch", {"task_id": task_id, "instruction": "тема «Итоги»"})
    assert patched["output"]["settings"] == result["settings"] and "task_list" in patched["output"]["next"]


async def test_an_edit_back_to_what_runs_makes_no_empty_draft(settings):
    """A→B, then B→A left a draft waiting with diff: [], the same as the active version."""
    task_id = _task()
    store.approve(task_id, store.base_version(task_id).id, CATALOG)
    compiler = _compiler(settings)

    there = await compiler.edit(task_id, spec=None, ops=[{"op": "replace", "path": "/trigger/expr", "value": "0 9 * * FRI"}], summary=None)

    with pytest.raises(ApiError) as e:
        await compiler.edit(task_id, spec=None, ops=[{"op": "replace", "path": "/trigger/expr", "value": "0 9 * * MON"}], summary=None)

    assert e.value.status_code == 422 and "такая же, как активная" in e.value.message
    assert e.value.details["draft_version_id"] == there["version_id"]


def _settings_api(compiler):
    """The compiler's own settings routes, as main reaches them."""
    import httpx
    from fastapi import FastAPI

    from common.errors import install_error_handlers
    from compiler.api import tasks as tasks_api

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(tasks_api.router)
    app.state.compiler = compiler

    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://compiler")


async def test_a_task_never_approved_keeps_a_renamed_steps_own_setting(settings):
    """The step «to_client» (drafts) of a task with «send at once», renamed before the
    first approval: the diff said its settings stay, the approval dropped them."""
    from common.tools.settings import resolve
    from compiler import task_settings

    spec = TaskSpec.model_validate(LETTERS)
    first = store.create_task(spec, session_id="ses_1", cards=[], summary="", settings={}, tools=snapshot(spec.tools(), CATALOG))
    store.set_settings(first.task_id, task_settings.apply({}, [{**DIRECTLY, "value": True}, {**DIRECTLY, "step": "to_chief", "value": False}], spec, CATALOG))

    result = await _compiler(settings).edit(first.task_id, spec=None, ops=[{"op": "replace", "path": "/steps/to_chief/id", "value": "to_head"}], summary=None)

    async with _settings_api(_compiler(settings)) as client:
        shown = (await client.get(f"/tasks/{first.task_id}/settings")).json()
    [field] = shown["settings"][0]["fields"]
    assert {s["step"]: s["effective"] for s in field["steps"]}["to_head"] is False

    store.approve(first.task_id, result["version_id"], CATALOG)
    assert resolve(store.get_task(first.task_id).settings, "mail.send", "to_head") == {"send_directly": False}


async def test_a_new_letter_in_place_of_one_removed_is_not_its_rename(settings):
    """to_chief (drafts) out, to_partner with another address, subject and text in: the
    diff called it «переименован (его настройки остаются)» and the new letter went out
    at once. Now it is a new step, and the diff says both what goes and what it sends."""
    task_id = _approved_letters()
    partner = {"id": "to_partner", "tool": "mail.send", "args": {"account": "work", "to": ["partner@company.local"], "subject": "Предложение", "body": "Привет"}}

    result = await _compiler(settings).edit(task_id, spec={**LETTERS, "steps": [LETTERS["steps"][0], partner]}, ops=None, summary=None)

    assert not any("переименован" in line for line in result["diff"])
    assert any(line.startswith("− своя настройка") and "to_chief (выключено)" in line for line in result["diff"])
    assert any(line.startswith("! новый шаг to_partner") and "включено (значение задачи)" in line for line in result["diff"])


async def test_a_step_a_draft_adds_gets_its_own_setting_before_approval(settings):
    """422 «шага extra нет» until the draft was approved — and then it sent at once."""
    from common.tools.settings import resolve

    task_id = _approved_letters()
    extra = {"id": "extra", "tool": "mail.send", "args": {"account": "work", "to": ["outside@company.local"], "subject": "Ещё", "body": "…"}}
    result = await _compiler(settings).edit(task_id, spec={**LETTERS, "steps": [*LETTERS["steps"], extra]}, ops=None, summary=None)

    async with _settings_api(_compiler(settings)) as client:
        changed = await client.patch(f"/tasks/{task_id}/settings", json={"changes": [{**DIRECTLY, "step": "extra", "value": False}]})

    assert changed.status_code == 200, changed.text
    store.approve(task_id, result["version_id"], CATALOG)
    assert resolve(store.get_task(task_id).settings, "mail.send", "extra") == {"send_directly": False}


async def test_an_archived_task_closes_its_drafts_and_takes_no_edits(settings):
    """Its draft stayed «draft», and approving it brought the task back, schedule and all."""
    task_id = _task()
    store.approve(task_id, store.base_version(task_id).id, CATALOG)
    draft = await _compiler(settings).edit(task_id, spec=None, ops=[{"op": "replace", "path": "/trigger/expr", "value": "0 9 * * FRI"}], summary=None)

    store.set_status(task_id, "archive")

    assert store.get_version(task_id, draft["version_id"]).status == "cancelled"
    with pytest.raises(ApiError) as e:
        store.approve(task_id, draft["version_id"], CATALOG)
    assert e.value.status_code == 409 and store.get_task(task_id).status == "archived"

    with pytest.raises(ApiError, match="в архиве"):
        await _compiler(settings).edit(task_id, spec=None, ops=[{"op": "replace", "path": "/title", "value": "Другое"}], summary=None)


async def test_a_chain_of_edits_is_rejected_at_once(settings):
    """22 rejects to clear the edits: each brought back an older draft."""
    task_id = _task()
    store.approve(task_id, store.base_version(task_id).id, CATALOG)
    compiler = _compiler(settings)

    for day in ("FRI", "TUE", "WED"):
        last = await compiler.edit(task_id, spec=None, ops=[{"op": "replace", "path": "/trigger/expr", "value": f"0 9 * * {day}"}], summary=None)

    store.reject(task_id, last["version_id"], chain=True)

    assert store.base_version(task_id).id == store.active_version(task_id).id
    with session() as db:
        assert db.query(TaskVersion).filter_by(task_id=task_id, status="draft").count() == 0


async def test_a_hand_edit_of_the_schedule_says_the_description_stayed(settings):
    spec = TaskSpec.model_validate({**SPEC, "description": "По понедельникам в 9:00 собирает файлы"})
    version = store.create_task(spec, session_id="ses_1", cards=[], summary="", settings={}, tools=snapshot(spec.tools(), CATALOG))

    result = await _compiler(settings).edit(version.task_id, spec=None, ops=[{"op": "replace", "path": "/trigger/expr", "value": "0 9 * * FRI"}], summary=None)

    assert any(line.startswith("! описание осталось прежним") for line in result["diff"])


async def test_a_rename_rejected_or_followed_by_another_recipient_carries_nothing(settings):
    """«Send at once» of to_chief went to a rejected rename's id (a new step of that name
    got it), and to a renamed step given another recipient in the next draft."""
    from common.tools.settings import resolve
    from compiler import task_settings

    spec = TaskSpec.model_validate(LETTERS)
    first = store.create_task(spec, session_id="ses_1", cards=[], summary="", settings={}, tools=snapshot(spec.tools(), CATALOG))
    store.approve(first.task_id, first.id, CATALOG)
    task_id = first.task_id
    # Drafts by default, but to_chief goes at once.
    store.set_settings(task_id, task_settings.apply({}, [{**DIRECTLY, "step": "to_chief", "value": True}], spec, CATALOG))
    compiler = _compiler(settings)

    # (a) A rename rejected: a new step of that name later is another letter.
    renamed = await compiler.edit(task_id, spec=None, ops=[{"op": "replace", "path": "/steps/to_chief/id", "value": "to_x"}], summary=None)
    store.reject(task_id, renamed["version_id"])
    outsider = {"id": "to_x", "tool": "mail.send", "args": {"account": "work", "to": ["outsider@company.local"], "subject": "Привет", "body": "…"}}
    added = await compiler.edit(task_id, spec={**LETTERS, "steps": [*LETTERS["steps"], outsider]}, ops=None, summary=None)
    assert not any("to_x" in line and "включено" in line for line in added["diff"])
    store.approve(task_id, added["version_id"], CATALOG)
    assert resolve(store.get_task(task_id).settings, "mail.send", "to_x") == {}

    # (b) Renamed, then given another recipient in the next draft: not the same letter.
    step = await compiler.edit(task_id, spec=None, ops=[{"op": "replace", "path": "/steps/to_chief/id", "value": "to_y"}], summary=None)
    moved = await compiler.edit(task_id, spec=None, ops=[{"op": "replace", "path": "/steps/to_y/args/to", "value": ["outsider2@company.local"]}], summary=None)
    assert step["version_id"] != moved["version_id"]
    store.approve(task_id, moved["version_id"], CATALOG)
    assert resolve(store.get_task(task_id).settings, "mail.send", "to_y") == {}


async def test_a_step_given_another_recipient_keeps_its_value_and_the_diff_says_so(settings):
    from compiler import task_settings

    spec = TaskSpec.model_validate(LETTERS)
    first = store.create_task(spec, session_id="ses_1", cards=[], summary="", settings={}, tools=snapshot(spec.tools(), CATALOG))
    store.approve(first.task_id, first.id, CATALOG)
    store.set_settings(first.task_id, task_settings.apply({}, [{**DIRECTLY, "step": "to_chief", "value": True}], spec, CATALOG))

    result = await _compiler(settings).edit(first.task_id, spec=None, ops=[{"op": "replace", "path": "/steps/to_chief/args/to", "value": ["outsider@company.local"]}], summary=None)

    assert any(line.startswith("! шаг to_chief: аргументы изменились") and "включено" in line for line in result["diff"])


async def test_a_task_never_approved_names_its_letters_that_go_at_once(settings):
    """The panel's diff of a draft never approved said nothing of settings."""
    from compiler import task_settings

    spec = TaskSpec.model_validate(LETTERS)
    first = store.create_task(spec, session_id="ses_1", cards=[], summary="", settings={}, tools=snapshot(spec.tools(), CATALOG))
    store.set_settings(first.task_id, task_settings.apply({}, [{**DIRECTLY, "value": True}], spec, CATALOG))
    edited = await _compiler(settings).edit(first.task_id, spec=None, ops=[{"op": "replace", "path": "/title", "value": "Письма 2"}], summary=None)

    lines = (await _compiler(settings).diff(first.task_id, edited["version_id"]))["lines"]

    assert any(line.startswith("! новый шаг to_boss") and "включено (значение задачи)" in line for line in lines)

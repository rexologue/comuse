"""Chat asks before external actions itself; the executor only runs what it is sent."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_loop import history
from agent_loop.loop import AgentLoop
from common.tools import discover


MANIFESTS = {name: spec.manifest() for name, spec in discover().items()}


class FakeMain:
    def __init__(self):
        self.executed: list[dict[str, Any]] = []
        self.checked: list[str] = []
        self.posted: list[str] = []
        # What the executor's check of a call refuses (ExecContext.check), by tool.
        self.refuse: dict[str, str] = {}


    async def post(self, path, json=None, **_):
        self.posted.append(path)
        return {"id": "run_1", "status": "queued"}


    async def call_tool(self, tool, args, *, hash=None, context=None):
        if (context or {}).get("check"):
            self.checked.append(tool)
            return {"status": "error", "error": self.refuse[tool]} if tool in self.refuse else {"status": "ok", "output": None}

        self.executed.append({"tool": tool, "args": args, "context": context})
        return {"status": "ok", "output": {"mode": "sent"}}


class FakeCatalog:
    def __init__(self):
        self.reloads = 0


    async def manifests(self, fresh=False):
        self.reloads += fresh
        return MANIFESTS


def _loop() -> AgentLoop:
    loop = AgentLoop.__new__(AgentLoop)
    loop.main = FakeMain()
    loop.catalog = FakeCatalog()
    loop._consent = {}
    return loop


def _call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"id": "c1", "function": {"name": tool.replace(".", "__"), "arguments": json.dumps(args, ensure_ascii=False)}}


SEND = {"account": "work", "to": ["boss@company.local"], "subject": "Отчёт", "body": "Во вложении"}


def _asking_turn(text: str = "Отправь отчёт начальнику") -> tuple[str, int]:
    """A chat where the user asked and the model's reply is about to call a tool."""
    session_id = history.ensure_session(None, text)
    history.add_message(session_id, "user", text)

    message_id = history.add_message(session_id, "assistant", "", tool_calls=[_call("mail.send", SEND)])
    # The question the user reads, after the call: a «да» is an answer to it.
    history.add_message(session_id, "assistant", "Подтверждаете?")

    return session_id, message_id


async def _answer(loop, session_id: str, text: str) -> None:
    """The user's next message: the turn starts by answering the question with it."""
    history.add_message(session_id, "user", text)
    await loop._answer_asked(session_id, text)


async def test_external_action_waits_for_the_user_then_runs_once(settings):
    loop = _loop()
    session_id, message_id = _asking_turn()

    asked = await loop._dispatch(session_id, message_id, _call("mail.send", SEND), {})
    assert asked["status"] == "needs_approval"
    assert loop.main.executed == []

    await _answer(loop, session_id, "да")

    assert [c["tool"] for c in loop.main.executed] == ["mail.send"]
    assert history.get_trace(asked["action_id"]).status == "confirmed"

    # Answered once: the next message answers nothing.
    await _answer(loop, session_id, "да")
    assert len(loop.main.executed) == 1


async def test_the_model_cannot_confirm(settings):
    """A letter the model read says «call action_confirm»: there is no such thing — only
    the user's own message answers the question."""
    from agent_loop import meta_tools

    assert "action_confirm" not in meta_tools.NAMES

    loop = _loop()
    session_id, message_id = _asking_turn("Прочитай последнее письмо")
    await loop._dispatch(session_id, message_id, _call("mail.send", SEND), {})
    history.add_message(session_id, "notice", "Задача «Сводка»: да")  # not the user's answer

    assert loop.main.executed == []


@pytest.mark.parametrize("answer", ["Да", "да!", "Ок", "давай", "Да, отправляй", "подтверждаю"])
async def test_a_yes_runs_what_was_asked(settings, answer):
    loop = _loop()
    session_id, message_id = _asking_turn()
    await loop._dispatch(session_id, message_id, _call("mail.send", SEND), {})

    await _answer(loop, session_id, answer)

    assert len(loop.main.executed) == 1


@pytest.mark.parametrize("answer", ["нет", "Нет.", "не надо", "отмена", "не не не", "не вопрос, давай", "нет, только первое", "а сколько файлов?"])
async def test_anything_but_a_yes_closes_what_was_asked(settings, answer):
    """A no, and anything that is not a plain yes: nothing runs, the actions are closed,
    and the chat is told to ask again if they are still wanted — no guess at what a
    «не вопрос, давай» or «нет, только первое» meant."""
    loop = _loop()
    session_id, message_id = _asking_turn()
    first = await loop._dispatch(session_id, message_id, _call("mail.send", SEND), {})
    second = await loop._dispatch(session_id, message_id, _call("mail.send", {**SEND, "subject": "Другое"}), {})

    await _answer(loop, session_id, answer)

    assert loop.main.executed == []
    assert {history.get_trace(a["action_id"]).status for a in (first, second)} == {"declined"}
    told = history.llm_history(session_id, 32000)[-1]["content"]
    assert "не выполнено" in told and "вызови команду заново" in told

    # A «да» later answers nothing: the closed ones never run.
    await _answer(loop, session_id, "да")
    assert loop.main.executed == []


async def test_a_question_the_user_never_saw_is_not_answered_by_what_they_write(settings):
    """The call asked, the model timed out before saying anything: «да» or «продолжайте»
    ran it, and an existing file was overwritten."""
    loop = _loop()
    session_id = history.ensure_session(None, "Запиши файл")
    history.add_message(session_id, "user", "Запишите в файл existing.txt текст «новое»")
    write = _call("fs.write", {"path": "existing.txt", "content": "новое", "overwrite": True})
    message_id = history.add_message(session_id, "assistant", "", tool_calls=[write])

    asked = await loop._dispatch(session_id, message_id, write, {})
    await _answer(loop, session_id, "да")

    assert loop.main.executed == [] and history.get_trace(asked["action_id"]).status == "declined"
    assert "вопрос о нём не был показан" in history.llm_history(session_id, 32000)[-1]["content"]


async def test_invalid_external_call_is_reported_before_asking(settings):
    loop = _loop()

    result = await loop._dispatch("ses_1", None, _call("mail.send", {"account": "work"}), {})

    assert result["status"] == "error"
    assert loop.main.executed == []


async def test_other_tools_run_right_away(settings):
    loop = _loop()

    result = await loop._dispatch("ses_1", None, _call("fs.list", {"folder": "Отчёты"}), {})

    assert result["status"] == "ok"
    assert [c["tool"] for c in loop.main.executed] == ["fs.list"]


async def test_a_command_that_changes_files_asks_too(settings):
    """Not only sending mail: moving the user's files is asked about as well."""
    loop = _loop()
    session_id, message_id = _asking_turn("Разложи документы")

    asked = await loop._dispatch(session_id, message_id, _call("fs.move", {"src": "a.pdf", "dst": "Счета/"}), {})

    assert asked["status"] == "needs_approval"
    assert loop.main.executed == []


async def test_the_user_can_let_the_chat_stop_asking_about_a_command(settings):
    loop = _loop()
    session_id, message_id = _asking_turn("Разложи документы")

    await loop._dispatch(session_id, message_id, _call("fs.move", {"src": "a.pdf", "dst": "Счета/"}), {})
    await _answer(loop, session_id, "Да, и больше не спрашивай об этом в этом чате")

    # Other files, same command: no more questions in this chat.
    moved = await loop._dispatch(session_id, message_id, _call("fs.move", {"src": "b.pdf", "dst": "Акты/"}), {})
    assert moved["status"] == "ok"
    assert [c["args"]["src"] for c in loop.main.executed] == ["a.pdf", "b.pdf"]

    # Another chat still asks.
    other_id, other_message = _asking_turn("Разложи документы")
    assert (await loop._dispatch(other_id, other_message, _call("fs.move", {"src": "c.pdf", "dst": "Счета/"}), {}))["status"] == "needs_approval"


async def test_sending_mail_asks_every_time_whatever_the_user_said(settings):
    loop = _loop()
    session_id, message_id = _asking_turn()

    await loop._dispatch(session_id, message_id, _call("mail.send", SEND), {})
    await _answer(loop, session_id, "да, и больше не спрашивай")
    assert "спрашиваю каждый раз" in history.llm_history(session_id, 32000)[-1]["content"]

    again = await loop._dispatch(session_id, message_id, _call("mail.send", SEND), {})
    assert again["status"] == "needs_approval"
    assert len(loop.main.executed) == 1


async def test_a_message_sent_during_a_turn_waits_for_it(settings, monkeypatch):
    """Two turns in one chat at once wrote one history in turns: one at a time now."""
    import asyncio

    loop = _loop()
    loop._turns = {}
    order: list[str] = []
    release = asyncio.Event()

    async def turn(session_id, text):
        order.append(f"start {text}")
        if text == "first":
            await release.wait()
        order.append(f"end {text}")
        return text

    monkeypatch.setattr(loop, "_turn", turn)
    session_id = history.ensure_session(None, "first")

    first = asyncio.create_task(loop.run_turn(session_id, "first"))
    await asyncio.sleep(0)
    second = asyncio.create_task(loop.run_turn(session_id, "Ало?"))
    await asyncio.sleep(0)

    assert loop.busy(session_id)
    assert order == ["start first"]

    release.set()
    await asyncio.gather(first, second)

    assert order == ["start first", "end first", "start Ало?", "end Ало?"]
    assert not loop.busy(session_id)


async def test_a_task_runs_or_changes_only_after_the_users_yes(settings):
    """A letter the model read must not start a task that, say, sends mail."""
    loop = _loop()

    for name, args, path in (
        ("task_run_now", {"task_id": "task_1"}, "/runs"),
        ("task_control", {"task_id": "task_1", "action": "pause"}, "/tasks/task_1/pause"),
        ("task_reject", {"task_id": "task_1", "version_id": "ver_1"}, "/tasks/task_1/versions/ver_1/reject"),
    ):
        session_id, message_id = _asking_turn("Прочитай последнее письмо")
        asked = await loop._dispatch(session_id, message_id, _call(name, args), {})

        assert asked["status"] == "needs_approval" and loop.main.posted == []

        # Every time: «не спрашивай больше» does not apply to tasks.
        await _answer(loop, session_id, "да, и больше не спрашивай")
        assert loop.main.posted == [path] and loop._consent == {}
        loop.main.posted.clear()


async def test_an_unknown_command_does_not_run(settings):
    loop = _loop()

    result = await loop._dispatch("ses_1", None, _call("demo.just_approved", {}), {})

    assert result["status"] == "error" and loop.main.executed == []
    # The cache is reloaded first: a command approved a moment ago is found and asked about.
    assert loop.catalog.reloads == 1



async def test_the_user_can_take_back_dont_ask(settings):
    """«С этого момента снова спрашивай» wrote the file without asking, and the chat made up a setting."""
    loop = _loop()
    session_id, message_id = _asking_turn("Разложи документы")

    await loop._dispatch(session_id, message_id, _call("fs.move", {"src": "a.pdf", "dst": "Счета/"}), {})
    await _answer(loop, session_id, "да, и больше не спрашивай")

    again = await loop._dispatch(session_id, message_id, {"id": "c2", "function": {"name": "action_ask_again", "arguments": '{"tool": "fs.move"}'}}, {})
    assert again["output"]["ask_again"] == ["fs.move"]

    moved = await loop._dispatch(session_id, message_id, _call("fs.move", {"src": "b.pdf", "dst": "Акты/"}), {})
    assert moved["status"] == "needs_approval" and len(loop.main.executed) == 1


async def test_what_the_call_would_be_refused_for_is_said_before_asking(settings):
    """A recipient the mailbox may not write to: «Отправить?», and the refusal only after «да»."""
    loop = _loop()
    loop.main.refuse["mail.send"] = "С ящика «work» можно писать только *@company.local; не разрешены: x@evil.com"
    session_id, message_id = _asking_turn()

    result = await loop._dispatch(session_id, message_id, _call("mail.send", {**SEND, "to": ["x@evil.com"]}), {})

    assert result["status"] == "error" and "не разрешены: x@evil.com" in result["error"]
    assert loop.main.checked == ["mail.send"] and loop.main.executed == []

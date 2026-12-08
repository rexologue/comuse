"""A server that cuts every reply at its length limit (one cut at 256 tokens whatever
max_tokens said): the chat's answer stopped mid-word, a task's JSON could not be whole.
The cut reply is continued from where it stopped."""

from __future__ import annotations

import pytest

from common.clients.llm_client import LLMClient
from common.errors import ApiError


class CuttingServer(LLMClient):
    def __init__(self, parts: list[str], continues: bool = True):
        super().__init__(base_url="http://llm", api_key="", timeout=1)
        self.parts = parts
        self.continues = continues
        self.bodies: list[dict] = []


    async def _send(self, method, url, json_body=None):
        self.bodies.append(json_body)
        if json_body.get("continue_final_message") and not self.continues:
            raise ApiError(status_code=400, message="unknown field")
        text = self.parts.pop(0)
        return {"choices": [{"message": {"content": text}, "finish_reason": "length" if self.parts else "stop"}]}


async def test_a_cut_reply_is_continued_where_it_stopped():
    llm = CuttingServer(["Итого не оплачено: 224", " 500,50 руб.", " По трём контрагентам."])

    message = await llm.chat([{"role": "user", "content": "?"}], model="m")

    assert message["content"] == "Итого не оплачено: 224 500,50 руб. По трём контрагентам."
    last = llm.bodies[-1]
    assert last["continue_final_message"] and last["add_generation_prompt"] is False
    assert last["messages"][-1] == {"role": "assistant", "content": "Итого не оплачено: 224 500,50 руб."}


async def test_json_is_continued_as_text_not_under_the_grammar():
    llm = CuttingServer(['{"title": "Сво', 'дка", "n": 1}'])

    data = await llm.structured([{"role": "user", "content": "?"}], model="m", schema={"type": "object"})

    assert data == {"title": "Сводка", "n": 1}
    assert "response_format" in llm.bodies[0] and "response_format" not in llm.bodies[1]


async def test_a_server_that_cannot_continue_says_the_reply_was_cut():
    llm = CuttingServer(["Начало ответа", "не будет"], continues=False)

    message = await llm.chat([{"role": "user", "content": "?"}], model="m")

    assert message["content"].startswith("Начало ответа") and "ответ оборван" in message["content"]
    # Not asked again for this model.
    llm.parts = ["Ещё", "не будет"]
    await llm.chat([{"role": "user", "content": "?"}], model="m")
    assert sum(1 for body in llm.bodies if body.get("continue_final_message")) == 1


class RunawayServer(LLMClient):
    """Replies in order: (text, finish_reason, completion_tokens or None)."""

    def __init__(self, replies: list[tuple[str, str, int | None]]):
        super().__init__(base_url="http://llm", api_key="", timeout=1)
        self.replies = replies
        self.bodies: list[dict] = []


    async def _send(self, method, url, json_body=None):
        self.bodies.append(json_body)
        text, finish, used = self.replies.pop(0)
        data = {"choices": [{"message": {"content": text}, "finish_reason": finish}]}

        return {**data, "usage": {"completion_tokens": used}} if used is not None else data


async def test_a_reply_that_reaches_the_callers_limit_costs_an_attempt_and_is_not_continued():
    """qwen4 once answered a compilation with thousands of the same step: 113 seconds,
    then as long again. With a limit the reply stops there, and the next try is told why."""
    junk = '{"steps": [' + '{"id": "x"}, ' * 400
    llm = RunawayServer([(junk, "length", 500), ('{"n": 1}', "stop", 5)])

    data = await llm.structured([{"role": "user", "content": "?"}], model="m", schema={"type": "object"}, max_tokens=500)

    assert data == {"n": 1}
    assert [body["max_tokens"] for body in llm.bodies] == [500, 500]
    assert not any(body.get("continue_final_message") for body in llm.bodies)
    # The retry carries the start of the runaway reply, not all of it, and what went wrong.
    again = llm.bodies[1]["messages"]
    assert len(again[-2]["content"]) < len(junk) / 2 and "длиннее 500 токенов" in again[-1]["content"]


async def test_every_reply_too_long_ends_the_attempts():
    llm = RunawayServer([("{" * 900, "length", 500)] * 2)

    with pytest.raises(ApiError) as e:
        await llm.structured([{"role": "user", "content": "?"}], model="m", schema={"type": "object"}, max_tokens=500, attempts=2)

    assert "длиннее 500 токенов" in e.value.details["last_error"] and len(llm.bodies) == 2


@pytest.mark.parametrize("used", [256, None])
async def test_a_servers_own_lower_limit_is_still_continued(used):
    """Cut at 256 tokens by the server under a limit of 12000: not a runaway, the reply goes on."""
    llm = RunawayServer([('{"title": "Сво', "length", used), ('дка", "n": 1}', "stop", used)])

    data = await llm.structured([{"role": "user", "content": "?"}], model="m", schema={"type": "object"}, max_tokens=12000)

    assert data == {"title": "Сводка", "n": 1} and llm.bodies[1]["continue_final_message"]


async def test_without_a_limit_nothing_is_sent_or_refused():
    llm = RunawayServer([("Ответ", "stop", 3)])

    await llm.chat([{"role": "user", "content": "?"}], model="m")

    assert "max_tokens" not in llm.bodies[0]

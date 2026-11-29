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

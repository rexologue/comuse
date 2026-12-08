from __future__ import annotations

import re
from typing import Any

from pydantic import Field

from common.errors import ApiError
from common.tools import ToolContext, ToolError, ToolInput, ToolOutput, tool
from common.tools.fields import TextSource
from internal_tools.llm.inputs import gather_text
from internal_tools.llm.model import instruct, unanswered


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for item in value.values() for s in _strings(item)]
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    return [str(value)] if value is not None else []


class ClassifyInput(ToolInput):
    input: TextSource = Field(description="Текст или результат предыдущего шага (документ — его прочитанный text)")
    labels: list[str] = Field(min_length=2, description="Возможные категории")
    instruction: str = Field(default="", description="Как различать категории")


class ClassifyOutput(ToolOutput):
    label: str
    reason: str


@tool(
    name="llm.classify",
    title="Определить категорию",
    card="Определить категорию: {labels}",
    description="Classify a text (a document's text read by an earlier step) into exactly one of the given labels.",
    confirm=False,
)
async def classify(inp: ClassifyInput, ctx: ToolContext) -> ClassifyOutput:
    text = gather_text(inp.input, ctx, limit=20000)
    # Nothing to read is no category: a sure answer about it would be made up.
    if not text.strip():
        raise ToolError("Нет текста для классификации: шаг перед этим ничего не прочитал")

    # «-», «…», «***»: no word to judge by — a label for it would be made up too. Words of
    # the values, not of a result's field names: {"text": "—"} has none.
    if not any(re.search(r"\w", piece) for piece in _strings(inp.input)):
        raise ToolError(f"Нет текста для классификации: только «{text.strip()[:40]}», ни одного слова")

    schema = {
        "type": "object",
        "properties": {"label": {"type": "string", "enum": inp.labels}, "reason": {"type": "string"}},
        "required": ["label", "reason"],
    }

    def validate(data: Any) -> dict[str, Any]:
        if data.get("label") not in inp.labels:
            raise ValueError(f"label должен быть одним из {inp.labels}")

        return data

    try:
        data = await instruct(ctx).structured(
            [
                {
                    "role": "user",
                    "content": (
                        f"Отнеси документ к одной категории из {inp.labels}. {inp.instruction}\n"
                        "reason — одна короткая фраза.\n\n"
                        f"Документ:\n{text}"
                    ),
                }
            ],
            schema=schema,
            name="classify",
            validate=validate,
        )

    except ApiError as e:
        raise unanswered(e, "Категория не определена") from e

    return ClassifyOutput(label=data["label"], reason=data.get("reason", ""))

"""The model the llm.* group asks: the instruct role (common/llm.py). Only this group
talks to the model; any other tool that needs one gets it as an llm.* step before it."""

from __future__ import annotations

from common.errors import ApiError
from common.llm import LLM, Role
from common.tools import ToolContext, ToolError


_llm: LLM | None = None


def unanswered(e: ApiError, what: str) -> ToolError:
    """A model that gave no answer the checks take: the step says why the last one was
    not, not «LLM did not return valid structured output»."""
    details = e.details or {}
    reason = details.get("last_error")
    if not reason:
        return ToolError(f"{what}: {e.message}")

    return ToolError(f"{what}: модель не дала ответа, который проходит проверку (попыток: {details.get('attempts', '?')}); последний не принят: {reason}")


def instruct(ctx: ToolContext) -> Role:
    """Resolved on every call (common/llm.py), so a provider changed in settings applies."""
    global _llm

    if _llm is None:
        _llm = LLM(ctx.settings)

    return _llm.instruct

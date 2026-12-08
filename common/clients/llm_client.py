from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from common.errors import ApiError
from common.utils import error_body, extract_json, strip_think, truncate


log = logging.getLogger("llm")

# Fixed linear backoff between transient-connection retries (seconds * attempt).
_RETRY_BACKOFF_SEC = 1.0

# Structured output, from strict to loose; see LLMClient.structured.
_MODES = ("json_schema", "json_object", "plain")
_LAST_MODE = len(_MODES) - 1

# A reply cut at the server's length limit is continued this many times at most.
_CONTINUE_TIMES = 24
_CUT_NOTE = "\n\n[ответ оборван: сервер модели ограничивает длину ответа]"


@dataclass(slots=True, frozen=True)
class Sampling:
    """How the model generates; None leaves the server's own value (nothing is sent),
    since not every server knows every field."""
    temperature: float | None = None
    top_p: float | None = None
    # Thinking on or off for models that have it (Qwen3 and others): vLLM, SGLang and
    # llama.cpp take it as chat_template_kwargs.enable_thinking.
    thinking: bool | None = None
    # Reasoning models (gpt-oss) trade quality for latency: low / medium / high.
    reasoning_effort: str | None = None

    def body(self) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if self.temperature is not None:
            fields["temperature"] = self.temperature
        if self.top_p is not None:
            fields["top_p"] = self.top_p
        if self.thinking is not None:
            fields["chat_template_kwargs"] = {"enable_thinking": self.thinking}
        if self.reasoning_effort:
            fields["reasoning_effort"] = self.reasoning_effort

        return fields


class LLMClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout: float | httpx.Timeout,
        no_proxy: bool = True,
        max_retries: int = 2,
        name: str | None = None,
    ):

        self.base_url    = base_url
        # What errors call the server: its provider's name. Errors reach the chat and the
        # runs' logs, the server's address must not; a one-off check (no name) is of the
        # address its user has just typed, and says it.
        self.name        = f"LLM provider `{name}`" if name else f"LLM at {base_url}"
        self.api_key     = api_key
        self.timeout     = timeout
        self.max_retries = max_retries

        # `--noproxy '*'` equivalent: ignore HTTP(S)_PROXY from the environment, the
        # team's LLM server is reachable directly and corporate proxies break it.
        self._client = httpx.AsyncClient(timeout=timeout, trust_env=not no_proxy)

        # Index into _MODES of the structured-output mode that last worked per model.
        self._structured_mode: dict[str, int] = {}
        # Models whose server refused to continue a cut reply (_continued).
        self._no_continue: set[str] = set()


    @property
    def route(self) -> str:
        return f"{self.base_url}/chat/completions"


    @property
    def models_route(self) -> str:
        return f"{self.base_url}/models"


    @property
    def embeddings_route(self) -> str:
        return f"{self.base_url}/embeddings"


    @property
    def auth_header(self) -> dict:
        # The team server needs no key; sending a dummy Authorization is avoided.
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}


    async def close(self) -> None:
        await self._client.aclose()


    async def models(self) -> list[str]:
        """Model ids the server lists at /models."""
        data = await self._send("GET", self.models_route)

        try:
            return [model["id"] for model in data["data"]]

        except (KeyError, TypeError) as e:
            raise ApiError(
                status_code=502,
                message=f"Unexpected response structure from {self.name} (models)",
                details={"base_message": str(e)},
            ) from e


    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        sampling: Sampling | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """One non-streaming completion; returns the assistant message with
        reasoning blocks stripped from `content`. With `max_tokens`, a reply that
        reaches it raises ReplyTooLong: the caller knows how long a right answer can be,
        and a model that repeats itself writes on for minutes otherwise."""
        body: dict[str, Any] = {"model": model, "messages": messages, "stream": False, **(sampling or Sampling()).body()}

        if tools:
            body["tools"] = tools

        if response_format is not None:
            body["response_format"] = response_format

        if max_tokens:
            body["max_tokens"] = max_tokens

        data = await self._send("POST", self.route, json_body=body)
        message, finish = _choice(data)

        if finish == "length" and not message.get("tool_calls"):
            if max_tokens and _reached(data, message, max_tokens):
                raise ReplyTooLong(max_tokens, strip_think(message.get("content") or ""))

            # The server's own length limit (one server cut every reply at 256 tokens,
            # whatever max_tokens said): it is asked to go on from where it stopped.
            message = await self._continued(body, message)

        message["content"] = strip_think(message.get("content") or "")

        return message


    async def _continued(self, body: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
        """The cut reply, completed: the server continues the assistant's own unfinished
        message (vLLM, SGLang: continue_final_message), up to _CONTINUE_TIMES more parts.
        Not under a JSON grammar, which would start a new object: the JSON text goes on as
        text. A server that cannot continue a message gets the reply marked as cut."""
        model = body["model"]
        text = message.get("content") or ""
        log.warning("reply of %s was cut at the length limit, continuing it", model)

        for _ in range(_CONTINUE_TIMES):
            if model in self._no_continue:
                break

            follow = {key: value for key, value in body.items() if key != "response_format"}
            follow.update(
                messages=[*body["messages"], {"role": "assistant", "content": text}],
                continue_final_message=True,
                add_generation_prompt=False,
            )

            try:
                part, finish = _choice(await self._send("POST", self.route, json_body=follow))

            except ApiError as e:
                if e.status_code in (400, 422):
                    log.warning("%s cannot continue a reply (%s): cut replies stay cut", model, e.message)
                    self._no_continue.add(model)
                    break
                raise

            text += part.get("content") or ""
            if part.get("tool_calls"):
                return {**message, "content": text, "tool_calls": part["tool_calls"]}
            if finish != "length":
                return {**message, "content": text}

        return {**message, "content": text + _CUT_NOTE}


    async def embed(self, texts: list[str], *, model: str) -> list[list[float]]:
        data = await self._send("POST", self.embeddings_route, json_body={"model": model, "input": texts})

        try:
            items = sorted(data["data"], key=lambda item: item["index"])
            return [item["embedding"] for item in items]

        except (KeyError, TypeError) as e:
            raise ApiError(
                status_code=502,
                message="Unexpected embeddings structure",
                details={"response": truncate(data, 1000)},
            ) from e


    async def structured(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        schema: dict[str, Any],
        name: str = "result",
        validate: Callable[[Any], Any] | None = None,
        attempts: int = 3,
        sampling: Sampling | None = None,
        max_tokens: int | None = None,
    ) -> Any:
        """Ask for JSON matching `schema`; validation errors go back to the model. A
        reply that reaches `max_tokens` unfinished is one of them: it costs an attempt.

        Output modes are tried from strict to loose: json_schema, json_object, then
        plain text with the schema in the prompt. A server or model that rejects a mode
        or answers it with empty content (gpt-oss on Ollama does both) drops to the
        next one; the mode that worked is remembered per model. Falling back costs no
        attempt — `attempts` counts only replies the model got wrong."""
        mode = self._structured_mode.get(model, 0)

        # Constrained decoders handle recursive schemas badly (slow, and nested items
        # come out empty), so a recursive schema starts in json_object mode.
        if mode == 0 and is_recursive(schema):
            mode = 1
        conversation = list(messages)
        last_error = "no attempts made"
        attempt = 0
        passing = False

        while attempt < attempts:
            try:
                message = await self.chat(
                    _with_schema_hint(conversation, schema) if mode > 0 else conversation,
                    model=model,
                    response_format=_response_format(mode, name, schema),
                    sampling=sampling,
                    max_tokens=max_tokens,
                )
                content = message["content"]

            except ReplyTooLong as e:
                attempt += 1
                last_error = str(e)
                log.warning("structured attempt %d of %s: %s", attempt, model, last_error)
                # The start of it only: the whole would be as long again in every retry.
                conversation = conversation + [
                    {"role": "assistant", "content": truncate(e.content, 1000) or "…"},
                    {"role": "user", "content": f"{last_error}. Верни JSON заново и целиком: только то, что нужно, без повторов."},
                ]
                continue

            except ApiError as e:
                if mode < _LAST_MODE and e.status_code in (400, 422, 500, 502):
                    # A server error may be a passing one: the mode it led to is not kept.
                    passing |= e.status_code >= 500
                    log.warning("structured mode %s failed for %s (%s), trying the next", _MODES[mode], model, e.message)
                    mode += 1
                    continue
                raise

            if not content:
                if mode < _LAST_MODE:
                    log.warning("structured mode %s gave empty content for %s, trying the next", _MODES[mode], model)
                    mode += 1
                    continue

                attempt += 1
                last_error = "empty content"
                continue

            try:
                data = extract_json(content)

            except ValueError:
                # No JSON at all under a constrained mode means the mode does not work
                # for this model, not that the model got the task wrong.
                if mode < _LAST_MODE:
                    log.warning("structured mode %s gave no JSON for %s, trying the next", _MODES[mode], model)
                    mode += 1
                    continue

                data = None

            if not passing:
                self._structured_mode[model] = mode

            try:
                if data is None:
                    raise ValueError("В ответе нет JSON")

                return validate(data) if validate else data

            except (ValueError, TypeError, KeyError) as e:
                attempt += 1
                last_error = str(e)
                log.info("structured attempt %d rejected: %s", attempt, truncate(last_error, 500))
                conversation = conversation + [
                    {"role": "assistant", "content": content},
                    {
                        "role": "user",
                        "content": (
                            "Ответ не прошёл проверку:\n"
                            f"{truncate(last_error, 3000)}\n"
                            "Исправь ошибки и верни только исправленный JSON целиком."
                        ),
                    },
                ]

        raise ApiError(
            status_code=502,
            message="LLM did not return valid structured output",
            details={"last_error": truncate(last_error, 2000), "attempts": attempts, "mode": _MODES[mode]},
        )


    async def _send(self, method: str, url: str, json_body: dict[str, Any] | None = None) -> Any:
        """HTTP call with linear-backoff retries on connection errors (not on 4xx/5xx)."""
        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.request(method, url, json=json_body, headers=self.auth_header)
                break

            except httpx.RequestError as e:
                if attempt >= self.max_retries:
                    log.warning("cannot reach %s: %r", url, e)
                    raise ApiError(
                        status_code=503,
                        message=f"Cannot reach {self.name}",
                        details={"error": self._unnamed(repr(e))},
                    ) from e

                await asyncio.sleep(_RETRY_BACKOFF_SEC * (attempt + 1))

        if response.status_code >= 400:
            raise ApiError(
                status_code=502 if response.status_code >= 500 else response.status_code,
                message=f"LLM responded with HTTP {response.status_code}",
                details={"body": error_body(response)},
            )

        try:
            return response.json()

        except ValueError as e:
            raise ApiError(
                status_code=502,
                message=f"Cannot decode the response of {self.name}",
                details={"text": self._unnamed(truncate(response.text, 1000))},
            ) from e


    def _unnamed(self, text: str) -> str:
        """The text without the server's address or host, which errors may quote."""
        host = httpx.URL(self.base_url).host
        text = text.replace(self.base_url.rstrip("/"), "‹адрес›")

        return text.replace(host, "‹адрес›") if host else text


class ReplyTooLong(ValueError):
    """The reply reached the length its caller allowed and was not finished."""

    def __init__(self, max_tokens: int, content: str):
        super().__init__(
            f"Ответ оборван: он длиннее {max_tokens} токенов и не закончился — так бывает, когда в нём повторяется одно и то же"
        )

        self.max_tokens = max_tokens
        self.content = content


def _reached(data: Any, message: dict[str, Any], max_tokens: int) -> bool:
    """Cut at the caller's limit, not at a lower one of the server's own. A server that
    does not count tokens: a reply of that many tokens has at least as many characters."""
    used = (data.get("usage") or {}).get("completion_tokens") if isinstance(data, dict) else None
    if isinstance(used, int):
        return used >= max_tokens

    return len(message.get("content") or "") + len(message.get("reasoning_content") or "") >= max_tokens


def _choice(data: Any) -> tuple[dict[str, Any], str | None]:
    try:
        choice = data["choices"][0]
        return choice["message"], choice.get("finish_reason")

    except (KeyError, IndexError, TypeError) as e:
        raise ApiError(
            status_code=502,
            message="Unexpected chat completion structure",
            details={"response": truncate(data, 1000)},
        ) from e


def is_recursive(schema: dict[str, Any]) -> bool:
    """True when `$ref`s form a cycle (a definition reaches itself, or the root)."""
    defs = schema.get("$defs") or schema.get("definitions") or {}

    def refs(node: Any) -> set[str]:
        found: set[str] = set()

        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str):
                found.add(ref)

            for value in node.values():
                found |= refs(value)

        elif isinstance(node, list):
            for value in node:
                found |= refs(value)

        return found

    def target(ref: str) -> str | None:
        if ref == "#":
            return "#"

        for prefix in ("#/$defs/", "#/definitions/"):
            if ref.startswith(prefix):
                return ref[len(prefix):]

        return None

    graph = {name: {target(r) for r in refs(body)} - {None} for name, body in defs.items()}
    graph["#"] = {target(r) for r in refs({k: v for k, v in schema.items() if k not in ("$defs", "definitions")})} - {None}

    def reaches_itself(start: str) -> bool:
        stack, seen = list(graph.get(start, ())), set()

        while stack:
            node = stack.pop()
            if node == start:
                return True

            if node in seen:
                continue

            seen.add(node)
            stack.extend(graph.get(node, ()))

        return False

    return any(reaches_itself(name) for name in graph)


def _response_format(mode: int, name: str, schema: dict[str, Any]) -> dict[str, Any] | None:
    if _MODES[mode] == "json_schema":
        return {"type": "json_schema", "json_schema": {"name": name, "schema": schema}}

    if _MODES[mode] == "json_object":
        return {"type": "json_object"}

    return None


def _with_schema_hint(messages: list[dict[str, Any]], schema: dict[str, Any]) -> list[dict[str, Any]]:
    hint = (
        "Отвечай строго одним JSON-объектом без пояснений, соответствующим JSON Schema:\n"
        + json.dumps(schema, ensure_ascii=False)
    )
    # Many chat templates (Qwen on vLLM among them) accept a single system message,
    # and only as the first one: extend it instead of adding another.
    if messages and messages[0].get("role") == "system":
        first = {**messages[0], "content": f"{messages[0]['content']}\n\n{hint}"}
        return [first, *messages[1:]]

    return [{"role": "system", "content": hint}, *messages]

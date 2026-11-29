from __future__ import annotations

import asyncio

from pydantic import BaseModel, Field

from common.tools import ToolContext, ToolError, ToolInput, ToolOutput, tool
from common.tools.refs import FileRefs, file_refs
from internal_tools.docs.reader import read_document


class Input(ToolInput):
    path: FileRefs = Field(description="Документ (docx, xlsx, pdf, txt, md, csv, eml), список документов или результат шага со списком файлов")
    max_chars: int = Field(default=20000, ge=100, le=200000, description="Обрезать текст каждого документа до стольких символов")
    offset: int = Field(default=0, ge=0, description="С какого символа читать: для длинного документа — offset + max_chars прошлого вызова")
    find: str | None = Field(
        default=None,
        min_length=2,
        description="Найти в документе: вернуть только строки с этим текстом (без учёта регистра) и их соседей, каждую с её offset — оттуда можно читать дальше",
    )


class Document(BaseModel):
    # What was read of a document; its text is in the output's `text`, not again here.
    path: str
    # The text goes on past this window: read on with offset + max_chars.
    truncated: bool
    text_length: int = 0
    # With `find`: how many lines have it.
    matches: int | None = None
    # Not read (one of several): why.
    error: str | None = None


class Output(ToolOutput):
    # The first document's path; `text` is all of them, each under «### Файл <path>»
    # when there are several (one document: its text as it is).
    path: str
    text: str
    truncated: bool
    documents: list[Document]


@tool(
    name="docs.read",
    title="Прочитать документ",
    card="Прочитать «{path}»",
    description=(
        "Read documents (docx with its headers and footers, xlsx, pdf, txt, md, csv, eml letters) as text; tables become markdown tables. "
        "Its `text` is what a model step works on. A long one is read in windows: offset, max_chars; truncated=true — there is more. "
        "To find something in a long document, give `find`: only the lines with it come back, each with its offset."
    ),
    confirm=False,
    core=True,
)
async def read(inp: Input, ctx: ToolContext) -> Output:
    refs = file_refs(inp.path)
    if not refs:
        raise ToolError("Нет документов для чтения")

    documents, texts = [], []
    for ref in refs:
        path = ctx.read_path(ref)
        try:
            text = await asyncio.to_thread(read_document, path)

        except ToolError as e:
            # One file of several that cannot be read: said in its place, the others read.
            if len(refs) == 1:
                raise
            documents.append(Document(path=ctx.to_ref(path), truncated=False, error=str(e)))
            texts.append(f"(не прочитан: {e})")
            continue

        if inp.find is not None:
            found, count = _found(text[inp.offset :], inp.find, inp.offset)
            documents.append(Document(path=ctx.to_ref(path), truncated=len(found) > inp.max_chars, text_length=len(text), matches=count))
            texts.append(found[: inp.max_chars] if count else f"«{inp.find}» в документе не найдено")
            continue

        end = inp.offset + inp.max_chars
        documents.append(Document(path=ctx.to_ref(path), truncated=len(text) > end, text_length=len(text)))
        texts.append(text[inp.offset : end])

    if len(documents) == 1:
        text = texts[0]
    else:
        text = "\n\n".join(f"### Файл {document.path}\n\n{part}" for document, part in zip(documents, texts))

    return Output(path=documents[0].path, text=text, truncated=any(d.truncated for d in documents), documents=documents)


# Lines shown around a found one.
_AROUND = 1


def _found(text: str, needle: str, start: int) -> tuple[str, int]:
    """The lines with `needle` (case and extra spaces aside) and their neighbours, each
    group under «[offset N]» — where to read on from; and how many lines have it."""
    lines = text.splitlines(keepends=True)
    offsets, position = [], start
    for line in lines:
        offsets.append(position)
        position += len(line)

    wanted = " ".join(needle.split()).casefold()
    hits = [i for i, line in enumerate(lines) if wanted in " ".join(line.split()).casefold()]

    shown: list[str] = []
    last = -2
    for i in hits:
        low, high = max(0, i - _AROUND), min(len(lines), i + _AROUND + 1)
        if low > last + 1:
            shown.append(f"\n[offset {offsets[low]}]\n")
        shown.extend(lines[max(low, last + 1) : high])
        last = high - 1

    return "".join(shown).strip(), len(hits)

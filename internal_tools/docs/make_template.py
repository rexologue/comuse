"""Turn a filled-in example report into a reusable docxtpl template.

What varies (a date, a total, the rows of a table) is decided by a model outside this
tool: the agent in chat, a step of its own in a task. The tool checks that markup
against the document and edits the document in code, so formatting and layout stay
intact."""

from __future__ import annotations

import asyncio
import copy
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from common.tools import ToolContext, ToolError, ToolInput, ToolOutput, tool
from common.tools.fields import WorkspacePath


_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_PLACEHOLDER = re.compile(r"\{\{ [a-z][a-z0-9_]* \}\}")


class TemplateField(BaseModel):
    name: str = Field(description="Имя поля латиницей snake_case")
    description: str = Field(description="Что это за значение")
    example: str = Field(description="ТОЧНЫЙ фрагмент текста документа, который станет полем")


class TemplateTable(BaseModel):
    table: int = Field(ge=1, description="Номер таблицы: «Таблица T2» в тексте документа → 2")
    name: str = Field(description="Имя таблицы латиницей snake_case")
    header_rows: int = Field(ge=0, description="Сколько строк шапки остаются как есть")
    footer_rows: int = Field(default=0, ge=0, description="Сколько строк внизу таблицы (Итого) остаются как есть; значение в них можно сделать полем")
    columns: list[str] = Field(min_length=1, description="Ключи колонок по порядку, латиницей snake_case")


class Input(ToolInput):
    example: WorkspacePath = Field(description="Готовый отчёт-пример .docx")
    name: str = Field(description="Имя шаблона латиницей, например weekly_sales")
    fields: list[TemplateField] = Field(default_factory=list, description="Значения, которые меняются от раза к разу")
    tables: list[TemplateTable] = Field(default_factory=list, description="Таблицы, строки которых будут другими")
    overwrite: bool = Field(default=False, description="true — заменить шаблон с таким именем, если он уже есть (им могут пользоваться задачи)")


class TableOut(BaseModel):
    name: str
    columns: list[str]


class Output(ToolOutput):
    template: str
    fields: list[TemplateField]
    tables: list[TableOut]
    example_context: dict[str, Any]


def _before(inp: Input, ctx: ToolContext) -> None:
    """What the call would be refused for, said before the chat asks «сделать шаблон?»:
    a name not in Latin, no such example, a template of that name there, markup that
    does not fit the document — all of it came only after «да»."""
    if not _NAME_RE.match(inp.name):
        raise ToolError("Имя шаблона: латиница в нижнем регистре, цифры и _, например weekly_sales")

    source = ctx.read_path(inp.example)
    if source.suffix.lower() != ".docx" or not source.is_file():
        raise ToolError(f"Нужен существующий .docx, получено `{inp.example}`")

    if not inp.fields and not inp.tables:
        raise ToolError("Разметка пуста: укажите fields или tables — что в примере меняется от раза к разу")

    # Another task may fill this template: replaced only when asked.
    if not ctx.dry_run and ctx.write_path(f"data:templates/{inp.name}.docx").exists() and not inp.overwrite:
        raise ToolError(f"Шаблон «{inp.name}» уже есть: дайте другое имя или overwrite=true, чтобы заменить его")

    from docx import Document

    problems = _check(Document(str(source)), inp.fields, inp.tables)
    if problems:
        raise ToolError("Разметка не подходит к документу:\n- " + "\n- ".join(problems))


@tool(
    name="docs.make_template",
    title="Сделать шаблон из примера",
    card="Сделать шаблон «{name}» из примера «{example}»",
    description=(
        "Create a reusable .docx template from an example report by the given markup: "
        "`fields` (exact text fragments that vary) become {{ fields }}, `tables` (numbered "
        "as «Таблица T1» in docs.read) become row loops. Returns the template path, its "
        "fields and the example's values as a ready context for docs.fill_template."
    ),
    check=_before,
)
async def make_template(inp: Input, ctx: ToolContext) -> Output:
    await asyncio.to_thread(_before, inp, ctx)
    source = ctx.read_path(inp.example)

    # A dry run leaves data:templates alone: the template goes to the run's own outputs,
    # where it can be looked at (and filled by the next step) all the same.
    if ctx.dry_run:
        target = ctx.output_path(f"{inp.name}.docx")
        ctx.log("Пробный запуск: шаблон не сохранён в data:templates, он в результатах запуска")
    else:
        target = ctx.write_path(f"data:templates/{inp.name}.docx")
        ctx.artifacts.append(ctx.to_ref(target))

    result = await asyncio.to_thread(_make, source, target, inp.fields, inp.tables)
    result["template"] = ctx.to_ref(target)

    return Output.model_validate(result)


def _make(source: Path, target: Path, fields: list[TemplateField], tables: list[TemplateTable]) -> dict[str, Any]:
    from docx import Document

    document = Document(str(source))

    problems = _check(document, fields, tables)
    if problems:
        # Every problem at once: the caller fixes the markup in one go.
        raise ToolError("Разметка не подходит к документу:\n- " + "\n- ".join(problems))

    target.parent.mkdir(parents=True, exist_ok=True)

    return _apply_markup(document, target, fields, tables)


def _check(document, fields: list[TemplateField], tables: list[TemplateTable]) -> list[str]:
    problems: list[str] = []
    names: set[str] = set()

    def name_ok(name: str, what: str) -> None:
        if not _NAME_RE.match(name):
            problems.append(f"{what} «{name}»: имя латиницей snake_case, например report_date")
        elif name in names:
            problems.append(f"{what} «{name}»: имя уже занято")
        names.add(name)

    count = len(document.tables)

    for spec in tables:
        name_ok(spec.name, "Таблица")
        if spec.table > count:
            problems.append(f"Таблицы T{spec.table} нет: в документе таблиц — {count}")
            continue

        rows = document.tables[spec.table - 1].rows
        if spec.header_rows + spec.footer_rows >= len(rows):
            problems.append(
                f"T{spec.table}: строк {len(rows)}, после шапки из {spec.header_rows} и итогов из {spec.footer_rows} "
                "не остаётся строки данных"
            )
            continue

        # A table inside a data row: the loop copies it into its own rows, and docxtpl then
        # takes an inner row for the outer one — the filled document loses its rows and
        # all below. Refused, not made into a template that destroys what it fills.
        nested = [
            str(i + 1) for i, row in enumerate(rows)
            if spec.header_rows <= i < len(rows) - spec.footer_rows and next(row._tr.iter("{*}tbl"), None) is not None
        ]
        if nested:
            problems.append(
                f"T{spec.table}: в строках данных {', '.join(nested)} вложенная таблица — такие строки повторить нельзя. "
                "Не размечай эту таблицу (её текст можно сделать полями) или убери вложенную таблицу из примера"
            )
            continue

        # What the loop cannot copy faithfully: a merged cell (one column would take the
        # other's place), a form's field in the pattern row (its text is not the cell's),
        # rows inside a form's repeating section (invisible to the loop, they would stay
        # in every filled document).
        pattern = rows[spec.header_rows]
        why = (
            "объединённые ячейки в строке-образце" if len({id(cell._tc) for cell in pattern.cells}) < len(pattern.cells)
            else "поле формы в строке-образце" if next(pattern._tr.iter("{*}sdt"), None) is not None
            else "строки внутри поля формы (повторяющийся раздел)" if any(next(sdt.iter("{*}tr"), None) is not None for sdt in document.tables[spec.table - 1]._tbl.iterchildren("{*}sdt"))
            else None
        )
        if why:
            problems.append(f"T{spec.table}: {why} — такую таблицу циклом не сделать без потерь. Не размечай её (текст можно сделать полями)")
            continue

        width = len(rows[spec.header_rows].cells)
        if len(spec.columns) > width:
            problems.append(f"T{spec.table}: колонок {width}, а ключей {len(spec.columns)}")

        for column in spec.columns:
            if not _NAME_RE.match(column):
                problems.append(f"T{spec.table}: ключ колонки «{column}» — латиницей snake_case")

    texts = [_as_read("".join(run.text for run in _runs(p))) for p in _text_paragraphs(document, tables)]
    for field in fields:
        name_ok(field.name, "Поле")
        example = field.example.strip()
        if not example:
            problems.append(f"Поле «{field.name}»: пустой example")
        elif not any(_occurrences(example, text) for text in texts):
            problems.append(
                f"Поле «{field.name}»: фрагмента «{example}» нет в тексте документа отдельно — вне строк данных "
                "размеченных таблиц и не частью другого числа или слова («12» в «12.10.2026»)"
            )

    return problems


def _text_paragraphs(document, tables: list[TemplateTable]) -> list:
    """Every text docs.read shows that stays as it is: body paragraphs, a form's fields
    (w:sdt), headers and footers, and table rows — all of a table left alone, the header
    and the totals of one whose rows become a loop."""
    from docx.text.paragraph import Paragraph

    loops = {spec.table - 1: spec for spec in tables}
    paragraphs = list(document.paragraphs)

    # A form's field the size of a paragraph or more: its paragraphs are not the body's.
    for content in document.element.body.iterchildren("{*}sdt"):
        for p in content.iter("{*}p"):
            paragraphs.append(Paragraph(p, document._body))

    for index, table in enumerate(document.tables):
        rows = list(table.rows)
        if index in loops:
            spec = loops[index]
            rows = rows[: spec.header_rows] + (rows[len(rows) - spec.footer_rows:] if spec.footer_rows else [])

        for row in rows:
            for cell in row.cells:
                # A table inside the cell is the cell's text to docs.read: its paragraphs too.
                paragraphs.extend(Paragraph(p, cell) for p in cell._tc.iter("{*}p"))

    # Not a linked one: reading that would give the section a header of its own.
    for section in document.sections:
        for part in (section.first_page_header, section.header, section.even_page_header,
                     section.first_page_footer, section.footer, section.even_page_footer):
            if not part.is_linked_to_previous:
                paragraphs += [Paragraph(p, part) for p in part._element.iter("{*}p")]

    # A form's field inside a line of text: its runs are not the paragraph's.
    inline = [
        _Field(content, paragraph._parent)
        for paragraph in paragraphs
        for sdt in paragraph._p.iterchildren("{*}sdt")
        if (content := sdt.find("{*}sdtContent")) is not None
    ]

    return paragraphs + inline


class _Field:
    """A form's field inside a paragraph, read and changed like a paragraph of its runs."""

    def __init__(self, element, parent):
        self.element, self.parent = element, parent

    @property
    def runs(self) -> list:
        from docx.text.run import Run

        return [Run(r, self.parent) for r in self.element.iterchildren("{*}r")]

    @property
    def text(self) -> str:
        return "".join(run.text for run in self.runs)


def _runs(paragraph) -> list:
    """The paragraph's runs, and those of a tracked insertion (w:ins) in their place: its
    text is the document's to docs.read."""
    from docx.text.run import Run

    element = getattr(paragraph, "_p", None)
    if element is None:
        return paragraph.runs

    out = []
    for child in element.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1] if isinstance(child.tag, str) else ""
        if tag == "r":
            out.append(Run(child, paragraph))
        elif tag == "ins":
            out += [Run(r, paragraph) for r in child.iterchildren("{*}r")]

    return out


def _as_read(text: str) -> str:
    return text.replace("\t", " ").replace("\n", " ")


def _occurrences(example: str, text: str) -> list[int]:
    """Where `example` stands on its own: «12» in «12 шт.», not in «12.10.2026» or «120»."""
    left = r"(?<![\w])(?<!\d[.,/:\-])" if example[0].isalnum() else ""
    right = r"(?![\w])(?![.,/:\-]\d)" if example[-1].isalnum() else ""

    return [match.start() for match in re.finditer(left + re.escape(example) + right, text)]


# Template syntax the document itself has («{{ A1 }}» in an instruction, «{% if %}»): text.
_JINJA = re.compile(r"\{\{|\}\}|\{%|%\}|\{#|#\}")


def _escape_jinja(document) -> None:
    """The document's own «{{ … }}» and «{% … %}» stay text in the template: left as they
    were, a filled template would read them as its own markup (and fail on them)."""
    from docx.oxml.ns import qn

    roots = [document.element]
    for section in document.sections:
        for part in (section.header, section.first_page_header, section.even_page_header, section.footer, section.first_page_footer, section.even_page_footer):
            if not part.is_linked_to_previous:
                roots.append(part._element)

    for root in roots:
        for node in root.iter(qn("w:t")):
            if node.text and _JINJA.search(node.text):
                node.text = _JINJA.sub(lambda m: "{{ '" + m.group(0) + "' }}", node.text)


def _apply_markup(document, target: Path, fields: list[TemplateField], tables: list[TemplateTable]) -> dict[str, Any]:
    example_context: dict[str, Any] = {}
    _escape_jinja(document)

    for spec in tables:
        rows = list(document.tables[spec.table - 1].rows)
        example_context[spec.name] = [
            {key: (row.cells[i].text.strip() if i < len(row.cells) else "") for i, key in enumerate(spec.columns)}
            for row in rows[spec.header_rows : len(rows) - spec.footer_rows]
        ]

    # The fields first: the totals row is found by its place before the loop moves rows.
    paragraphs = _text_paragraphs(document, tables)
    missing: list[str] = []

    # The longest fragment first: «01.01.2025» becomes a field before «2025» could cut it.
    for field in sorted(fields, key=lambda f: len(f.example.strip()), reverse=True):
        example = field.example.strip()
        placeholder = "{{ " + field.name + " }}"
        replaced = [_replace_in_runs(paragraph, example, placeholder) for paragraph in paragraphs]

        if not any(replaced):
            missing.append(
                f"Поле «{field.name}»: фрагмент «{example}» остался только внутри другого поля "
                "или в тексте ссылки — возьми фрагмент, который стоит в тексте отдельно"
            )

        example_context[field.name] = example

    if missing:
        raise ToolError("Разметка не подходит к документу:\n- " + "\n- ".join(missing))

    for spec in tables:
        _make_row_loop(document.tables[spec.table - 1], spec.header_rows, spec.footer_rows, spec.name, spec.columns)

    document.save(str(target))

    return {
        "fields": [field.model_dump() for field in fields],
        "tables": [{"name": spec.name, "columns": spec.columns} for spec in tables],
        "example_context": example_context,
    }


def _make_row_loop(table, header: int, footer: int, name: str, columns: list[str]) -> None:
    """Keep one data row as the pattern, in its own formatting, and wrap it in docxtpl
    `{%tr for %}` rows; the totals below it stay."""
    rows = list(table.rows)
    pattern = rows[header]

    for i, cell in enumerate(pattern.cells):
        _set_cell_text(cell, "{{ row." + columns[i] + " }}" if i < len(columns) else "")

    for row in rows[header + 1 : len(rows) - footer]:
        row._tr.getparent().remove(row._tr)

    open_tr = copy.deepcopy(pattern._tr)
    close_tr = copy.deepcopy(pattern._tr)
    pattern._tr.addprevious(open_tr)
    pattern._tr.addnext(close_tr)

    _set_row_tag(open_tr, "{%tr for row in " + name + " %}")
    _set_row_tag(close_tr, "{%tr endfor %}")


def _set_cell_text(cell, text: str) -> None:
    """The text in the cell's first run, which keeps its font, size and bold; the rest emptied."""
    paragraphs = cell.paragraphs
    runs = [run for paragraph in paragraphs for run in paragraph.runs]
    if not runs:
        paragraphs[0].add_run(text)
        return

    runs[0].text = text
    for run in runs[1:]:
        run.text = ""
    for paragraph in paragraphs[1:]:
        if not any(run.text for run in paragraph.runs):
            paragraph._p.getparent().remove(paragraph._p)


def _set_row_tag(tr, tag: str) -> None:
    texts = [node for node in tr.iter() if node.tag.endswith("}t")]
    for i, node in enumerate(texts):
        node.text = tag if i == 0 else ""


def _replace_in_runs(paragraph, example: str, placeholder: str) -> bool:
    """Replace `example` where it stands, even split across runs: the placeholder takes
    the first of them, the rest of the paragraph keeps its runs and their formatting.
    Text of links and fields (not runs of the paragraph) is left alone."""
    runs = _runs(paragraph)
    # A tab or a line break reads as a space, as docs.read shows it: «Слово1 Слово2» is
    # found across a tab. One character each way, so the places stay the same.
    joined = _as_read("".join(run.text for run in runs))
    # Inside a placeholder made a moment ago («1» in «{{ day_1 }}») is not the document's text.
    taken = [match.span() for match in _PLACEHOLDER.finditer(joined)]
    starts = [
        start for start in _occurrences(example, joined)
        if not any(a < start + len(example) and start < b for a, b in taken)
    ]

    # From the end: what is replaced later does not move what comes before.
    for start in reversed(starts):
        end, position, first = start + len(example), 0, True

        for run in runs:
            run_start, run_end = position, position + len(run.text)
            position = run_end
            if run_end <= start or run_start >= end:
                continue

            text = run.text
            cut_from, cut_to = max(start, run_start) - run_start, min(end, run_end) - run_start
            run.text = text[:cut_from] + (placeholder if first else "") + text[cut_to:]
            first = False

    return bool(starts)

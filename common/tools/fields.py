"""Field types shared by tool inputs."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field


# Marks an argument whose values are workspace paths. The executor checks every such
# value before the tool runs (inside the workspace or an area of DATA_DIR, common/tools/areas.py),
# whatever the tool then does with it.
PATH_ARG = "x-path"

WorkspacePath = Annotated[str, Field(json_schema_extra={PATH_ARG: "path"})]


class ReadsText:
    """Marks an argument a tool reads as text (llm.*): a path there would be read as the
    file's name, not what is in the file. The tool refuses one when it runs; the compiler,
    from the manifest's `text_args`, a step that is given a path or a file listing by
    another step. Not in the argument's schema: how a draft is checked is not part of
    what the tool is, and tasks approved with it stay approved."""


TextSource = Annotated[Any, ReadsText()]


class Expressions:
    """Marks a mapping whose values are expressions over the given names, written without
    braces (data.map_rows: field → expression over `row`). The compiler compiles each as
    a draft is checked (the manifest's `expr_args`); like ReadsText, not in the schema."""

    def __init__(self, *names: str):
        self.names = names


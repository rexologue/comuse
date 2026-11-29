from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel

from common.errors import ApiError
from common.schemas.task import TaskSpec
from compiler import store, task_settings
from compiler.validate import SpecError, validate_spec


router = APIRouter()


class CompileBody(BaseModel):
    session_id: str
    title: str | None = None
    hint: str | None = None


class PatchBody(BaseModel):
    task_id: str
    instruction: str
    session_id: str | None = None


@router.post("/compile", summary="Chat session → draft task (nothing runs)")
async def compile_task(body: CompileBody, request: Request):
    return await request.app.state.compiler.compile(body.session_id, title=body.title, hint=body.hint)


@router.post("/patch", summary="Instruction → new draft version and diff")
async def patch_task(body: PatchBody, request: Request):
    return await request.app.state.compiler.patch(body.task_id, body.instruction, session_id=body.session_id)


class EditBody(BaseModel):
    # Exactly one: the whole new spec, or a JSON Patch (RFC 6902) to the current one.
    spec: dict[str, Any] | None = None
    ops: list[dict[str, Any]] | None = None
    summary: str | None = None


@router.post("/tasks/{task_id}/versions", summary="The user's own edit, no LLM → new draft version and diff")
async def edit_task(task_id: str, body: EditBody, request: Request):
    return await request.app.state.compiler.edit(task_id, spec=body.spec, ops=body.ops, summary=body.summary)


@router.post("/tasks/{task_id}/tools/refresh", summary="The same steps with the tools as they are now → draft version and diff")
async def refresh_tools(task_id: str, request: Request):
    return await request.app.state.compiler.refresh_tools(task_id)


@router.post("/validate", summary="Check a spec against the tool catalog")
async def validate(spec: dict[str, Any], request: Request):
    catalog = await request.app.state.compiler.catalog()

    try:
        validate_spec(spec, catalog)

    except SpecError as e:
        return {"valid": False, "errors": e.errors}

    return {"valid": True, "errors": []}


@router.get("/tasks/{task_id}/versions/{version_id}/diff", summary="Diff against the parent version")
async def diff(task_id: str, version_id: str, request: Request):
    return await request.app.state.compiler.diff(task_id, version_id)


@router.post("/tasks/{task_id}/versions/{version_id}/approve", summary="Activate a draft version")
async def approve(task_id: str, version_id: str, request: Request):
    # Fresh: the tools are checked as they are now, not as a minute ago.
    task = store.approve(task_id, version_id, await request.app.state.compiler.catalog(fresh=True))

    return {"task_id": task.id, "status": task.status, "current_version_id": task.current_version_id}


@router.post("/tasks/{task_id}/versions/{version_id}/reject", summary="Reject a draft version")
async def reject(task_id: str, version_id: str, chain: bool = False):
    version = store.reject(task_id, version_id, chain=chain)

    return {"task_id": task_id, "version_id": version.id, "status": version.status}


class SettingsChanges(BaseModel):
    # Each {tool, field, value, step?}: no step — for the whole task; value null — back.
    changes: list[dict[str, Any]]


@router.get("/tasks/{task_id}/settings", summary="The settings of the task's tools: default, for the whole task, per step")
async def get_settings(task_id: str, request: Request):
    return await _settings_view(store.get_task(task_id), request)


@router.patch("/tasks/{task_id}/settings", summary="Change settings: [{tool, field, value, step?}], value null takes it back")
async def patch_settings(task_id: str, body: SettingsChanges, request: Request):
    task = store.get_task(task_id)
    catalog = await request.app.state.compiler.catalog()

    versions = _versions(task)
    settings = task_settings.apply(_carried(task, versions), body.changes, [TaskSpec.model_validate(v.spec) for v in versions], catalog)

    return await _settings_view(store.set_settings(task_id, settings), request)


async def _settings_view(task, request: Request) -> dict[str, Any]:
    versions = _versions(task)
    catalog = await request.app.state.compiler.catalog()
    specs = [TaskSpec.model_validate(v.spec) for v in versions]

    view = task_settings.view(_carried(task, versions), specs, catalog, [card for v in versions for card in v.cards or []])

    # `lines`: the same in words, for the chat to tell the user.
    return {"task_id": task.id, "settings": view, "lines": task_settings.lines(view)}


def _carried(task, versions: list) -> dict[str, Any]:
    """The settings with the renamed steps of the newest version shown under their new ids."""
    last = versions[-1]
    renamed = task_settings.carried(store.settings_chain(task.id, TaskSpec.model_validate(last.spec), last.parent_version_id))

    return task_settings.carry(task.settings or {}, renamed)


def _versions(task) -> list:
    """The version whose settings the panel shows, and the draft waiting after it: the
    steps that draft adds get their own values before it is approved — not first run on
    the task's («send at once») the moment it is."""
    shown = _version_or_404(task)
    waiting = store.base_version(task.id)

    return [shown] if waiting.id == shown.id or waiting.status != "draft" else [shown, waiting]


def _version_or_404(task):
    version = store.shown_version(task)
    if version is None:
        raise ApiError(status_code=404, message=f"Task `{task.id}` has no version")

    return version


@router.post("/tasks/{task_id}/{action}", summary="pause | resume | archive")
async def set_status(task_id: str, action: str):
    task = store.set_status(task_id, action)

    return {"task_id": task.id, "status": task.status}

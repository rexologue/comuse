"""tasks and task_versions; compiler is their only writer."""

from __future__ import annotations

from typing import Any

from common.errors import ApiError
from common.schemas.task import TaskSpec
from common.storage.db import session
from common.storage.models import Task, TaskVersion
from common.tools.definition import changed
from common.utils import new_id, utcnow
from compiler import task_settings


def create_task(
    spec: TaskSpec,
    *,
    session_id: str | None,
    cards: list[dict[str, Any]],
    summary: str,
    settings: dict[str, Any],
    tools: dict[str, dict[str, Any]],
) -> TaskVersion:
    with session() as db:
        task = Task(
            id=new_id("task_"),
            title=spec.title,
            description=spec.description,
            status="draft",
            source_session_id=session_id,
            settings=settings,
        )
        version = TaskVersion(
            id=new_id("ver_"),
            task_id=task.id,
            version_no=1,
            spec=spec.dump(),
            status="draft",
            cards=cards,
            summary=summary,
            created_by="compile",
            session_id=session_id,
            tools=tools,
        )
        db.add_all([task, version])
        db.commit()

    return version


def add_version(
    task_id: str,
    spec: TaskSpec,
    *,
    parent: TaskVersion,
    patch: list[dict[str, Any]] | None,
    cards: list[dict[str, Any]],
    summary: str,
    created_by: str,
    session_id: str | None,
    tools: dict[str, dict[str, Any]],
) -> TaskVersion:
    # An archived task waits for nothing: an edit of it would be a draft nobody is asked about.
    if get_task(task_id).status == "archived":
        raise ApiError(status_code=409, message="Задача в архиве: правок она не принимает")

    # The change was made on `parent`, maybe minutes ago (the model was thinking): an edit
    # saved meanwhile must not be superseded unseen.
    if base_version(task_id).id != parent.id:
        raise ApiError(
            status_code=409,
            message="Задачу изменили, пока готовилась эта правка: она не сохранена, сделайте её ещё раз",
        )

    with session() as db:
        last_no = (
            db.query(TaskVersion.version_no)
            .filter(TaskVersion.task_id == task_id)
            .order_by(TaskVersion.version_no.desc())
            .first()
        )

        # The new draft carries the older drafts' changes (it was built on the newest);
        # they are no longer something to approve.
        db.query(TaskVersion).filter(TaskVersion.task_id == task_id, TaskVersion.status == "draft").update(
            {"status": "superseded"}, synchronize_session=False
        )

        version = TaskVersion(
            id=new_id("ver_"),
            task_id=task_id,
            version_no=(last_no[0] if last_no else 0) + 1,
            spec=spec.dump(),
            status="draft",
            parent_version_id=parent.id,
            patch=patch,
            cards=cards,
            summary=summary,
            created_by=created_by,
            session_id=session_id,
            tools=tools,
        )
        db.add(version)
        db.commit()

    return version


def get_task(task_id: str) -> Task:
    with session() as db:
        task = db.get(Task, task_id)

    if task is None:
        raise ApiError(status_code=404, message=f"Task `{task_id}` not found")

    return task


def get_version(task_id: str, version_id: str) -> TaskVersion:
    with session() as db:
        version = db.get(TaskVersion, version_id)

    if version is None or version.task_id != task_id:
        raise ApiError(status_code=404, message=f"Version `{version_id}` of task `{task_id}` not found")

    return version


def shown_version(task: Task) -> TaskVersion | None:
    """The version a task's panel shows: the active one, else its newest draft."""
    with session() as db:
        if task.current_version_id:
            return db.get(TaskVersion, task.current_version_id)

        return (
            db.query(TaskVersion)
            .filter(TaskVersion.task_id == task.id, TaskVersion.status == "draft")
            .order_by(TaskVersion.version_no.desc())
            .first()
        )


def active_version(task_id: str) -> TaskVersion | None:
    task = get_task(task_id)

    with session() as db:
        return db.get(TaskVersion, task.current_version_id) if task.current_version_id else None


def base_version(task_id: str) -> TaskVersion:
    """What a change builds on: the newest draft after the active version (the user is
    still shaping it: a second change must keep the first), else the active version."""
    task = get_task(task_id)

    with session() as db:
        current = db.get(TaskVersion, task.current_version_id) if task.current_version_id else None

        query = db.query(TaskVersion).filter(TaskVersion.task_id == task_id, TaskVersion.status == "draft")
        if current is not None:
            query = query.filter(TaskVersion.version_no > current.version_no)

        version = query.order_by(TaskVersion.version_no.desc()).first() or current

    if version is None:
        raise ApiError(status_code=409, message=f"Task `{task_id}` has no version to change")

    return version


def settings_chain(task_id: str, final: TaskSpec, parent_id: str | None) -> list[TaskSpec]:
    """The versions a version's step settings are worked out along (task_settings.carried):
    the active one and it; for a task never approved, every draft it was made from."""
    task = get_task(task_id)

    with session() as db:
        if task.current_version_id:
            active = db.get(TaskVersion, task.current_version_id)
            return [TaskSpec.model_validate(active.spec), final]

        chain: list[TaskSpec] = []
        while parent_id:
            version = db.get(TaskVersion, parent_id)
            if version is None:
                break
            chain.insert(0, TaskSpec.model_validate(version.spec))
            parent_id = version.parent_version_id

    return [*chain, final]


def approve(task_id: str, version_id: str, catalog: dict[str, dict[str, Any]]) -> Task:
    with session() as db:
        task = db.get(Task, task_id)
        version = db.get(TaskVersion, version_id)

        if task is None or version is None or version.task_id != task_id:
            raise ApiError(status_code=404, message=f"Version `{version_id}` of task `{task_id}` not found")

        if version.status != "draft":
            raise ApiError(status_code=409, message=f"Version is {version.status}, only drafts can be approved")

        if task.status == "archived":
            raise ApiError(status_code=409, message="Задача в архиве: её версии не одобряются")

        spec = TaskSpec.model_validate(version.spec)
        # Worked out now, from what the settings refer to: a rename carries a step's own
        # value only if its arguments are still the same.
        renamed = task_settings.carried(settings_chain(task_id, spec, version.parent_version_id))

        # The user approves the tools the draft shows: one changed since is another task.
        stale = changed(version.tools, TaskSpec.model_validate(version.spec).tools(), catalog)
        if stale:
            raise ApiError(
                status_code=409,
                message=f"После черновика изменились команды: {', '.join(stale)}. Пересоберите задачу с ними и посмотрите ещё раз",
                details={"tools_changed": stale},
            )

        # The task's settings are kept against the version its panel shows: the active one,
        # else this draft (shown_version).
        previous = db.get(TaskVersion, task.current_version_id) if task.current_version_id else None
        if previous is not None:
            previous.status = "superseded"

        version.status = "approved"
        version.approved_at = utcnow()

        task.current_version_id = version.id
        # The new version may use other tools: settings follow, the user's values stay, a
        # renamed step's with it.
        task.settings = task_settings.sync(task.settings or {}, spec, catalog, renamed)
        task.title = version.spec.get("title", task.title)
        task.description = version.spec.get("description", task.description)
        if task.status in ("draft", "archived"):
            task.status = "active"

        db.commit()

    return task


def reject(task_id: str, version_id: str, *, chain: bool = False) -> TaskVersion:
    """`chain`: the edits it was built on go too, back to what runs (or to nothing, for a
    task never approved) — not one reject per edit, each bringing an older one back."""
    with session() as db:
        version = db.get(TaskVersion, version_id)

        if version is None or version.task_id != task_id:
            raise ApiError(status_code=404, message=f"Version `{version_id}` of task `{task_id}` not found")

        if version.status != "draft":
            raise ApiError(status_code=409, message=f"Version is {version.status}, only drafts can be rejected")

        version.status = "rejected"

        # An edit of a draft: rejecting the edit gives the draft back, as it was before it.
        parent = db.get(TaskVersion, version.parent_version_id) if version.parent_version_id else None
        while chain and parent is not None and parent.status == "superseded":
            parent.status = "rejected"
            parent = db.get(TaskVersion, parent.parent_version_id) if parent.parent_version_id else None
        if parent is not None and parent.status == "superseded":
            parent.status = "draft"

        # A task never approved, its last draft gone: nothing is left of it to run or to
        # change. It goes to the archive, not to stay a «draft» with no draft.
        task = db.get(Task, task_id)
        waiting = db.query(TaskVersion).filter(TaskVersion.task_id == task_id, TaskVersion.status == "draft", TaskVersion.id != version_id).all()
        if task is not None and task.current_version_id is None and not waiting:
            task.status = "archived"

        # Values set for steps only the rejected drafts had go with them: a later step of
        # that name must not find one waiting.
        if task is not None and task.settings:
            kept = [db.get(TaskVersion, task.current_version_id)] if task.current_version_id else []
            ids = {step.id for v in [*kept, *waiting] if v is not None for step in TaskSpec.model_validate(v.spec).all_steps()}
            task.settings = task_settings.keep_steps(task.settings, ids)

        db.commit()

    return version


_TRANSITIONS = {
    "pause": ({"active"}, "paused"),
    "resume": ({"paused"}, "active"),
    "archive": ({"draft", "active", "paused"}, "archived"),
}


def set_settings(task_id: str, settings: dict[str, Any]) -> Task:
    with session() as db:
        task = db.get(Task, task_id)
        if task is None:
            raise ApiError(status_code=404, message=f"Task `{task_id}` not found")

        task.settings = settings
        db.commit()

    return task


def set_status(task_id: str, action: str) -> Task:
    """The actions are this table's: whoever forwards one does not check it first."""
    if action not in _TRANSITIONS:
        raise ApiError(status_code=404, message=f"Unknown action `{action}`; known: {', '.join(_TRANSITIONS)}")

    allowed, target = _TRANSITIONS[action]

    with session() as db:
        task = db.get(Task, task_id)
        if task is None:
            raise ApiError(status_code=404, message=f"Task `{task_id}` not found")

        if task.status not in allowed:
            raise ApiError(status_code=409, message=f"Cannot {action} a task that is {task.status}")

        task.status = target

        # Nobody waits for an archived task: its drafts are closed, not left to approve —
        # approving one would bring the task (and its schedule) back unasked.
        if target == "archived":
            db.query(TaskVersion).filter(TaskVersion.task_id == task_id, TaskVersion.status == "draft").update(
                {"status": "cancelled"}, synchronize_session=False
            )

        db.commit()

    return task

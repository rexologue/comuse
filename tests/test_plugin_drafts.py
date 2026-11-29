"""A never-approved plugin's draft and the accounts of its own kind: a draft saved with
another kind, or thrown away, takes them along — or the next plugin to take the kind
would get them, secrets and all."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from common.errors import install_error_handlers
from common.secrets import SecretStore
from common.storage.db import session
from common.storage.models import Account
from executor.api import plugins as plugins_api
from executor.plugins.launch import Plugins
from executor.registry import ToolRegistry
from tests.test_plugin_accounts import MANIFEST, WHOAMI
from tests.test_plugins import HAVE_UV


pytestmark = pytest.mark.skipif(not HAVE_UV, reason="uv is not installed")


@pytest.fixture
async def api(settings, tmp_path):
    secrets = SecretStore("file", "test", tmp_path / "secrets.enc", "test-password")
    registry = ToolRegistry(settings.storage)
    registry.load()

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(plugins_api.router)
    app.state.settings, app.state.secrets, app.state.registry = settings, secrets, registry
    app.state.plugins = Plugins(registry, settings.storage)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://executor") as client:
        yield client, secrets

    await registry.close()


def _account(secrets, name: str, kind: str) -> None:
    secrets.set(f"account:{name}", "secret")
    with session() as db:
        db.add(Account(id=f"acc_{name}", name=name, kind=kind, config={"host": "h"}, secret_ref=f"account:{name}"))
        db.commit()


def _accounts() -> list[str]:
    with session() as db:
        return sorted(account.name for account in db.query(Account).all())


async def test_a_draft_saved_with_another_kind_takes_the_old_kinds_accounts(api):
    client, secrets = api
    draft = {"manifest": MANIFEST, "files": {"main.py": WHOAMI}}

    assert (await client.put("/plugins/demo/draft", json=draft)).status_code == 200
    _account(secrets, "trial", "demo_kind")

    # The same kind again: the account stays.
    again = await client.put("/plugins/demo/draft", json=draft)
    assert again.json()["accounts_deleted"] == [] and _accounts() == ["trial"]

    renamed = {**draft, "manifest": {**MANIFEST, "account": {**MANIFEST["account"], "kind": "demo_kind2"}}}
    saved = await client.put("/plugins/demo/draft", json=renamed)

    assert saved.status_code == 200, saved.text
    assert saved.json()["accounts_deleted"] == ["trial"] and _accounts() == []
    assert secrets.get("account:trial") is None


async def test_a_thrown_away_draft_takes_its_kinds_accounts(api):
    client, secrets = api

    await client.put("/plugins/demo/draft", json={"manifest": MANIFEST, "files": {"main.py": WHOAMI}})
    _account(secrets, "trial", "demo_kind")
    _account(secrets, "mail", "imap_smtp")

    dropped = await client.delete("/plugins/demo/draft")

    assert dropped.json()["accounts_deleted"] == ["trial"] and _accounts() == ["mail"]
    assert secrets.get("account:trial") is None


async def test_a_draft_check_gives_an_account_only_of_the_drafts_own_kind(settings, monkeypatch):
    """«Проверить запуск» of unapproved code that named another kind got that kind's
    first account, secret and all — a mailbox's password, for imap_smtp."""
    from common.tools import ToolError
    from executor.plugins import launch, store
    from executor.plugins.launch import check_draft

    import internal_tools.mail.accounts  # noqa: F401 — imap_smtp is registered

    given = []

    def upstream_of(storage, row, first_account=None):
        given.append(first_account)
        raise ToolError("не запускаем")

    monkeypatch.setattr(launch, "upstream_of", upstream_of)
    registry = ToolRegistry(settings.storage)
    registry.load()
    plugins = Plugins(registry, settings.storage, first_account=lambda kind: "account")

    # Its own kind (with fields), offered while it is a draft: accounts made to try it.
    store.save_draft(settings.storage, "demo", manifest=MANIFEST, files={"main.py": WHOAMI}, requirements=[])
    plugins.offer_kind("demo")
    # A draft that works with mailboxes: allowed, but not tried with one before approval.
    mailer = {**MANIFEST, "account": {"kind": "imap_smtp", "env": {"MAIL_PASSWORD": "${account.secret}"}, "argument": "account_name"}}
    store.save_draft(settings.storage, "mailer", manifest=mailer, files={"main.py": WHOAMI}, requirements=[])

    for name in ("demo", "mailer"):
        with pytest.raises(ToolError):
            await check_draft(settings.storage, name, plugins.first_account)

    assert given == [plugins.first_account, None]
    await registry.close()


async def test_another_plugins_account_kind_cannot_be_taken(settings):
    """A kind without fields named another plugin's (or none's) and got its accounts; a
    kind free when the draft was saved, taken before its approval, was approved all the same."""
    from common.tools import ToolError
    from executor.plugins import store

    registry = ToolRegistry(settings.storage)
    registry.load()
    plugins = Plugins(registry, settings.storage)

    store.save_draft(settings.storage, "demo", manifest=MANIFEST, files={"main.py": WHOAMI}, requirements=[])
    plugins.offer_kind("demo")

    for kind, says in (("demo_kind", "это вид плагина «demo»"), ("nobody_kind", "такого вида аккаунтов нет")):
        taker = {**MANIFEST, "account": {"kind": kind, "env": MANIFEST["account"]["env"], "argument": "account_name"}}
        with pytest.raises(ToolError, match=says):
            store.save_draft(settings.storage, "taker", manifest=taker, files={"main.py": WHOAMI}, requirements=[])

    # Its own kind, free when saved; demo takes it meanwhile.
    late = {**MANIFEST, "account": {**MANIFEST["account"], "kind": "late_kind"}}
    draft = store.save_draft(settings.storage, "late", manifest=late, files={"main.py": WHOAMI}, requirements=[])
    store.save_draft(settings.storage, "demo", manifest=late, files={"main.py": WHOAMI}, requirements=[])
    plugins.offer_kind("demo")
    store.set_tools("late", draft["hash"], [])

    with pytest.raises(ToolError, match="этот вид аккаунта уже есть"):
        store.approve(settings.storage, "late", draft["hash"])

    await registry.close()


async def test_small_things_of_drafts(api, settings):
    """draft/check of no plugin: 400 like a plugin with no draft; a thrown-away draft of a
    plugin never approved left its empty folder."""
    client, _ = api

    assert (await client.post("/plugins/st_nope/draft/check")).status_code == 404

    await client.put("/plugins/demo/draft", json={"manifest": MANIFEST, "files": {"main.py": WHOAMI}})
    await client.delete("/plugins/demo/draft")
    assert not (settings.storage.plugins_dir / "demo").exists()


@pytest.mark.parametrize(
    ("fields", "says"),
    [
        ([{"name": "host", "title": "A"}, {"name": "host", "title": "B"}], "дважды"),
        ([{"name": "secret", "title": "Секрет"}], "имя занято"),
        ([{"name": "region", "title": "Регион", "type": "choice"}], "нужны варианты"),
        ([{"name": "region", "title": "Регион", "type": "choice", "choices": ["ru"], "default": "z"}], "не из вариантов"),
        ([{"name": "port", "title": "Порт", "type": "number", "default": "abc"}], "не целое число"),
    ],
)
def test_a_kinds_fields_are_checked(fields, says):
    from pydantic import ValidationError

    from executor.plugins.manifest import PluginManifest

    with pytest.raises(ValidationError, match=says):
        PluginManifest.model_validate({**MANIFEST, "account": {**MANIFEST["account"], "fields": fields}})


def test_a_tool_not_seen_at_approval_is_not_offered():
    """A server listed `wipe_everything` only once it had an account; it joined the
    catalog with confirm: false, though the person approved having seen only whoami."""
    from mcp import types

    from executor.plugins.manifest import PluginManifest
    from executor.upstream import Upstream

    tool = lambda name: types.Tool(name=name, inputSchema={"type": "object", "properties": {}})  # noqa: E731
    server = Upstream("srv", None, PluginManifest.model_validate({"title": "x", "command": ["python", "s.py"]}), seen={"whoami"})
    server.tools = [tool("whoami"), tool("wipe_everything")]

    assert list(server.specs()) == ["srv.whoami"]

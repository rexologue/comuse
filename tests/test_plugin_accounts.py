"""A plugin that works for accounts: a server per account, the account's settings and
secret only in that process's environment, our `account` argument in place of the
server's own. (A plugin of functions here: its function shows what its process got.)"""

from __future__ import annotations

import pytest

from common.schemas.execution import ExecContext, ExecuteRequest
from common.secrets import SecretStore
from common.storage.db import session
from common.storage.models import Account
from common.tools.accounts import get_account_kind
from executor.plugins import store
from executor.plugins.launch import Plugins, first_account
from executor.registry import ToolRegistry
from executor.runtime import ExecutorRuntime
from tests.test_plugins import HAVE_UV


pytestmark = pytest.mark.skipif(not HAVE_UV, reason="uv is not installed")

WHOAMI = '''
import os


def run(args, ctx):
    return {
        "account": args["account_name"],
        "host": os.environ.get("DEMO_HOST"),
        "has_password": bool(os.environ.get("DEMO_PASSWORD")),
        "pid": os.getpid(),
        "home": os.environ.get("HOME"),
    }
'''

MANIFEST = {
    "title": "Демо с аккаунтами",
    "tools": [{
        "name": "whoami",
        "title": "Кто я",
        "description": "Что знает процесс аккаунта",
        "confirm": False,
        "input_schema": {"type": "object", "properties": {"account_name": {"type": "string"}}, "required": ["account_name"]},
        "output_schema": {"type": "object"},
    }],
    "account": {
        "kind": "demo_kind",
        "title": "Демо-сервис",
        "fields": [{"name": "host", "title": "Сервер", "required": True}],
        "secret_title": "Токен",
        "env": {"DEMO_HOST": "${account.host}", "DEMO_PASSWORD": "${account.secret}"},
        "argument": "account_name",
    },
}


@pytest.fixture
async def setup(settings, tmp_path):
    secrets = SecretStore("file", "test", tmp_path / "secrets.enc", "test-password")
    registry = ToolRegistry(settings.storage)
    registry.load()
    runtime = ExecutorRuntime(settings, registry, secrets)
    plugins = Plugins(registry, settings.storage, first_account(runtime.load_credential))

    def account(name: str, kind: str = "demo_kind", **config):
        secrets.set(f"account:{name}", f"secret-of-{name}")
        with session() as db:
            row = db.query(Account).filter(Account.name == name).one_or_none() or Account(id=f"acc_{name}", name=name)
            row.kind, row.config, row.secret_ref = kind, config, f"account:{name}"
            db.add(row)
            db.commit()

    draft = store.save_draft(settings.storage, "demo", manifest=MANIFEST, files={"main.py": WHOAMI}, requirements=[])
    store.approve(settings.storage, "demo", draft["hash"])
    await plugins.start("demo")

    yield runtime, plugins, account

    await registry.close()


async def _whoami(runtime, account: str | None):
    args = {} if account is None else {"account": account}
    return await runtime.execute(ExecuteRequest(tool="demo.whoami", args=args, context=ExecContext(mode="chat", session_id="ses_acc")))


async def test_the_model_names_our_account_not_the_servers_argument(setup):
    runtime, plugins, _ = setup
    manifest = runtime.registry.manifest("demo.whoami")

    assert set(manifest["input_schema"]["properties"]) == {"account"}
    assert manifest["input_schema"]["required"] == ["account"] and manifest["secrets"] == ["account"]

    # Its own kind is there for new accounts while the plugin is approved.
    kind = get_account_kind("demo_kind")
    assert kind.owner == "demo" and [field.name for field in kind.fields] == ["host"] and kind.secret_title == "Токен"

    await plugins.stop("demo")
    assert get_account_kind("demo_kind") is None


async def test_each_account_has_a_process_of_its_own(setup):
    runtime, _, account = setup
    account("work", host="imap.work.test")
    account("home", host="imap.home.test")

    work, home = await _whoami(runtime, "work"), await _whoami(runtime, "home")

    assert work.output["account"] == "work" and work.output["host"] == "imap.work.test" and work.output["has_password"]
    assert home.output["host"] == "imap.home.test"
    assert work.output["pid"] != home.output["pid"]
    # A home of the plugin's own: what a server keeps stays with the plugin.
    assert work.output["home"].endswith("/plugins/demo/home") and work.output["home"] == home.output["home"]
    # The secret went into the process's environment, not anywhere a log keeps.
    assert "secret-of-work" not in str(work.model_dump())

    # Same account again: the same process.
    assert (await _whoami(runtime, "work")).output["pid"] == work.output["pid"]


async def test_changed_settings_make_a_new_process(setup):
    runtime, _, account = setup
    account("work", host="old.test")
    before = await _whoami(runtime, "work")

    account("work", host="new.test")
    after = await _whoami(runtime, "work")

    assert after.output["host"] == "new.test" and after.output["pid"] != before.output["pid"]


async def test_the_account_must_be_there_and_of_the_plugins_kind(setup):
    runtime, _, account = setup
    account("mailbox", kind="imap_smtp", email="a@b.test")

    assert "Неверные аргументы" in (await _whoami(runtime, None)).error
    assert "не настроен" in (await _whoami(runtime, "nobody")).error
    assert "нужен вид demo_kind" in (await _whoami(runtime, "mailbox")).error


async def test_the_catalog_server_takes_the_first_account(setup):
    """Accounts made later reach the catalog's server by a restart of the plugin."""
    runtime, plugins, account = setup
    account("alpha", host="alpha.test")
    await plugins.account_changed("demo_kind")

    upstream = runtime.registry.upstreams["demo"]
    assert upstream.account_key.startswith("alpha:")
    # The first account's calls go to that same server.
    assert upstream.for_account(runtime.load_credential("alpha")) is upstream


def test_a_plugin_cannot_take_an_account_kind_that_is_anothers(settings):
    import internal_tools  # noqa: F401  (the built-in kinds register on import)
    from common.tools import discover

    discover()
    manifest = {**MANIFEST, "account": {**MANIFEST["account"], "kind": "imap_smtp"}}

    with pytest.raises(Exception, match="этот вид аккаунта уже есть"):
        store.save_draft(settings.storage, "other", manifest=manifest, files={"main.py": WHOAMI}, requirements=[])

    # Using a built-in kind as it is (no fields of its own) is fine.
    plain = {**MANIFEST, "account": {k: v for k, v in MANIFEST["account"].items() if k not in ("fields", "title", "secret_title")} | {"kind": "imap_smtp"}}
    assert store.save_draft(settings.storage, "other", manifest=plain, files={"main.py": WHOAMI}, requirements=[])["status"] == "draft"


def test_placeholders_compare_and_an_empty_variable_is_not_set():
    from common.tools import Credential
    from executor.plugins.manifest import AccountSpec, account_env

    spec = AccountSpec(kind="imap_smtp", env={
        "SSL": "${account.imap_security|ssl=ssl}", "STARTTLS": "${account.imap_security|ssl=starttls}",
        "USER": "${account.username}", "PORT": "${account.imap_port|993}",
    })

    plain = account_env(spec, Credential(name="w", kind="imap_smtp", config={"imap_security": "none", "username": None}, secret="s"))
    default = account_env(spec, Credential(name="w", kind="imap_smtp", config={}, secret="s"))

    assert plain == {"SSL": "false", "STARTTLS": "false", "PORT": "993"}
    assert default == {"SSL": "true", "STARTTLS": "false", "PORT": "993"}


async def test_a_draft_for_accounts_is_tried_with_the_account_named(settings, tmp_path):
    """tools.try: the person names the account; its process gets the account's settings,
    and the card says the unapproved code gets its secret."""
    secrets = SecretStore("file", "test", tmp_path / "secrets-try.enc", "test-password")
    registry = ToolRegistry(settings.storage)
    registry.load()
    runtime = ExecutorRuntime(settings, registry, secrets)

    store.save_draft(settings.storage, "trydemo", manifest={**MANIFEST, "account": {**MANIFEST["account"], "kind": "try_kind"}}, files={"main.py": WHOAMI}, requirements=[])
    secrets.set("account:work", "secret-of-work")
    with session() as db:
        db.add(Account(id="acc_try", name="work", kind="try_kind", config={"host": "imap.work.test"}, secret_ref="account:work"))
        db.commit()

    def trial(args):
        return runtime.execute(ExecuteRequest(tool="tools.try", args=args, context=ExecContext(mode="chat", session_id="ses_try")))

    tried = await trial({"name": "trydemo.whoami", "args": {}, "account": "work"})
    unnamed = await trial({"name": "trydemo.whoami", "args": {}})

    assert tried.status == "ok", tried.error
    assert tried.output["output"]["host"] == "imap.work.test" and tried.output["output"]["account"] == "work"
    assert "укажи account" in unnamed.error
    assert "получит его пароль" in registry.manifest("tools.try")["card"]

    await registry.close()


async def test_an_idle_account_server_is_stopped_and_the_next_call_starts_one(setup):
    runtime, plugins, account = setup
    account("work", host="imap.work.test")

    first = await _whoami(runtime, "work")
    assert await plugins.stop_idle() == 0               # not idle yet (15 minutes by default)

    assert await runtime.registry.upstreams["demo"].stop_idle(0) == 1
    again = await _whoami(runtime, "work")

    assert again.output["pid"] != first.output["pid"]
    # The catalog's own server is not one of them: it stays, its tools in the catalog.
    catalog = runtime.registry.upstreams["demo"]
    assert await catalog.stop_idle(0) == 1 and catalog._session is not None and "demo.whoami" in {m["name"] for m in runtime.registry.catalog()}


async def test_an_account_server_killed_between_calls_is_started_anew(setup):
    import os
    import signal

    runtime, _, account = setup
    account("work", host="imap.work.test")
    first = await _whoami(runtime, "work")

    os.kill(first.output["pid"], signal.SIGKILL)
    for child in runtime.registry.upstreams["demo"]._accounts.values():
        child._last_used -= 60  # it answered a while ago: the next call asks it first

    again = await _whoami(runtime, "work")

    assert again.status == "ok", again.error
    assert again.output["pid"] != first.output["pid"]


async def test_changing_one_account_leaves_the_others_servers_running(setup):
    """A call of another account must not be cut by it (it was: the whole plugin started again)."""
    runtime, plugins, account = setup
    account("alpha", host="a.test")
    account("beta", host="b.test")
    await plugins.account_changed("demo_kind")           # alpha holds the catalog's server now

    alpha, beta = await _whoami(runtime, "alpha"), await _whoami(runtime, "beta")

    account("beta", host="b2.test")
    await plugins.account_changed("demo_kind", "beta")
    assert (await _whoami(runtime, "alpha")).output["pid"] == alpha.output["pid"]
    beta = await _whoami(runtime, "beta")
    assert beta.output["host"] == "b2.test"

    # The catalog's account itself changes: its server starts again, beta's goes on.
    account("alpha", host="a2.test")
    await plugins.account_changed("demo_kind", "alpha")
    assert (await _whoami(runtime, "alpha")).output["host"] == "a2.test"
    assert (await _whoami(runtime, "beta")).output["pid"] == beta.output["pid"]



async def test_a_new_account_that_sorts_first_leaves_the_old_catalog_accounts_server(setup):
    """«st3_6_0», made while «st3_6_a» was in a call, cut that call: the catalog server
    that served it was stopped. It goes on now, as a server of its account."""
    runtime, plugins, account = setup
    account("beta", host="b.test")
    await plugins.account_changed("demo_kind")           # beta holds the catalog's server
    beta = await _whoami(runtime, "beta")

    account("alpha", host="a.test")                      # sorts first: the catalog's now
    await plugins.account_changed("demo_kind", "alpha")

    assert (await _whoami(runtime, "beta")).output["pid"] == beta.output["pid"]
    assert (await _whoami(runtime, "alpha")).output["host"] == "a.test"


async def test_the_catalog_server_dying_leaves_the_other_accounts_servers(setup, monkeypatch):
    import os
    import signal

    from executor import upstream as upstream_module

    monkeypatch.setattr(upstream_module, "_PING_AFTER_IDLE_SEC", 3600)   # straight to the dead process
    runtime, plugins, account = setup
    account("alpha", host="a.test")
    account("beta", host="b.test")
    await plugins.account_changed("demo_kind")

    alpha, beta = await _whoami(runtime, "alpha"), await _whoami(runtime, "beta")
    os.kill(alpha.output["pid"], signal.SIGKILL)

    import asyncio
    await asyncio.sleep(0.3)
    gone = await _whoami(runtime, "alpha")

    assert gone.status == "error" and "закрыл соединение" in gone.error
    assert (await _whoami(runtime, "beta")).output["pid"] == beta.output["pid"]
    assert (await _whoami(runtime, "alpha")).status == "ok"              # started anew


async def test_a_restart_starts_every_accounts_server_anew(setup):
    runtime, plugins, account = setup
    account("alpha", host="a.test")
    account("beta", host="b.test")
    await plugins.account_changed("demo_kind")
    alpha, beta = await _whoami(runtime, "alpha"), await _whoami(runtime, "beta")

    await plugins.start("demo", fresh=True)

    assert (await _whoami(runtime, "alpha")).output["pid"] != alpha.output["pid"]
    assert (await _whoami(runtime, "beta")).output["pid"] != beta.output["pid"]


async def test_a_killed_server_is_not_running(setup):
    """GET /plugins said running: true for a process killed with kill -9."""
    import asyncio
    import os
    import signal

    runtime, plugins, account = setup
    account("alpha", host="a.test")
    await plugins.account_changed("demo_kind")
    alpha = await _whoami(runtime, "alpha")
    assert (await plugins.state("demo"))["running"] is True

    os.kill(alpha.output["pid"], signal.SIGKILL)
    await asyncio.sleep(0.3)

    state = await plugins.state("demo")
    assert state["running"] is False and "не отвечает" in state["error"]


async def test_accounts_changed_at_once_leave_no_process_behind(setup, settings):
    """Four accounts made and deleted in parallel: processes holding the deleted accounts'
    secrets went on with nothing tracking them, until the executor restarted."""
    import asyncio
    import subprocess

    runtime, plugins, account = setup
    marker = str(settings.storage.plugins_dir)

    def processes() -> int:
        listing = subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True).stdout
        return sum(marker in line and "python" in line for line in listing.splitlines())

    account("zz", host="z.test")
    await plugins.account_changed("demo_kind")
    alone = processes()

    names = [f"aa{i}" for i in range(4)]
    for name in names:
        account(name, host=f"{name}.test")
    # Each made account sorts first: each change starts the plugin anew, all at once.
    await asyncio.gather(*(plugins.account_changed("demo_kind", name) for name in names), *(_whoami(runtime, name) for name in names))

    with session() as db:
        db.query(Account).filter(Account.name.in_(names)).delete()
        db.commit()
    await asyncio.gather(*(plugins.account_changed("demo_kind", name) for name in names))
    await asyncio.sleep(1.5)

    assert processes() == alone
    assert (await _whoami(runtime, "zz")).status == "ok"


async def test_an_account_its_server_does_not_start_with_takes_only_itself_down(setup, monkeypatch):
    """A wrong token, checked at the server's start, on the account that sorts first: the
    plugin was down for every account, a task of another one refused."""
    from common.tools import ToolError

    runtime, plugins, account = setup
    account("zz", host="z.test")
    connect = plugins.registry.connect

    async def picky(upstream, **kw):
        if (upstream.account_key or "").startswith("aa_bad:"):
            raise ToolError("Сервер «demo» не запустился: неверный токен")
        return await connect(upstream, **kw)

    monkeypatch.setattr(plugins.registry, "connect", picky)
    account("aa_bad", host="bad.test")
    await plugins.account_changed("demo_kind", "aa_bad")

    state = await plugins.state("demo")
    assert state["running"] is True and "«aa_bad»" in state["error"]
    assert (await _whoami(runtime, "zz")).output["host"] == "z.test"

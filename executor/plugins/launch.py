"""How a plugin's server starts, and the executor's plugins while it runs.

A plugin of functions starts as our shim in the plugin's .venv; a plugin with a server
of its own starts its command — `python` (the plugin's) or a program of its .venv,
nothing from elsewhere on the machine. Either way: in the plugin's folder, with the
safe environment and the plugin's `env`, after its files were checked against the hash
they were approved (or saved) with. Its home is a folder of its own
(DATA_DIR/plugins/<name>/home): what a server keeps for itself (a cache, its own
settings) stays with the plugin, out of the user's home and out of the approved code.

The catalog has an approved plugin's tools as the person saw them at approval
(Upstream.approved): no server is asked for them. A plugin without accounts runs one
server; a plugin with accounts runs a server per account (Upstream.for_account),
started by the account's first call — none without an account. Its own account kind
(declared in the manifest) is offered for new accounts while the plugin is approved."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Callable

from mcp import StdioServerParameters

from common import tunables
from common.settings import StorageSettings
from common.storage.db import session
from common.storage.models import Account, Plugin
from common.tools import Credential, ToolContext, ToolError
from common.tools.accounts import AccountField, AccountKind, account_kind, drop_account_kind, get_account_kind
from executor.plugins import deps, store
from executor.plugins.folder import files_hash
from executor.plugins.manifest import PluginManifest, account_env
from executor.registry import ToolRegistry
from executor.upstream import Upstream, account_key

# The first account of a kind (by name), or None: what a draft of a plugin never approved
# is checked with (check_draft). (kind, skip=()) → but those in `skip`.
FirstAccount = Callable[..., Credential | None]


log = logging.getLogger("plugins")

SHIM = Path(__file__).with_name("shim.py")

# Besides the SDK's safe few (PATH, HOME…): so the interpreter and the OS work as usual.
_KEEP_ENV = ("LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "WINDIR", "COMSPEC")
# Where a program keeps its own files, on Linux, macOS and Windows: the plugin's home.
_HOME_ENV = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")


def server_params(storage: StorageSettings, row: Plugin) -> StdioServerParameters:
    """The server of the plugin's current code or draft (`row.status`). Builds its .venv
    on the first start (a blocking call: run it in a thread)."""
    folder = store.plugin_dir(storage, row.name, row.status)

    if files_hash(folder) != row.hash:
        raise ToolError(f"Файлы плагина «{row.name}» изменились после {'одобрения' if row.status == 'current' else 'сохранения'}: сервер не запущен")

    manifest = PluginManifest.model_validate(row.manifest)
    python = deps.ensure_venv(folder, storage.uv_cache_dir)

    if manifest.tools is not None:
        # -I ignores PYTHON* variables and the user's site, -B writes no __pycache__ into
        # the frozen folder, -X utf8 whatever the OS locale.
        command, args = str(python), ["-I", "-B", "-X", "utf8", str(SHIM), str(folder)]

    elif manifest.command[0] == "python":
        command, args = str(python), manifest.command[1:]

    else:
        program = python.parent / manifest.command[0]
        found = next((path for path in (program, program.with_suffix(".exe")) if path.is_file()), None)
        if found is None:
            raise ToolError(f"Плагин «{row.name}»: в его .venv нет программы {manifest.command[0]}")

        command, args = str(found), manifest.command[1:]

    home = storage.plugins_dir / row.name / "home"
    home.mkdir(parents=True, exist_ok=True)
    homes = {key: str(home) for key in _HOME_ENV}

    env = {key: os.environ[key] for key in _KEEP_ENV if key in os.environ} | homes | manifest.env

    return StdioServerParameters(command=command, args=args, env=env, cwd=folder)


def upstream_of(storage: StorageSettings, row: Plugin, first_account: FirstAccount | None = None) -> Upstream:
    manifest = PluginManifest.model_validate(row.manifest)
    params = server_params(storage, row)
    credential = None

    if manifest.account is not None:
        credential = first_account(manifest.account.kind) if first_account else None
        params = params.model_copy(update={"env": {**params.env, **account_env(manifest.account, credential)}})

    # The approved code offers what the person saw when they approved it, as they saw it.
    approved = list(row.tools or []) if row.status == "current" else None

    return Upstream(row.name, params, manifest, code_hash=row.hash, account_key=account_key(manifest, credential), approved=approved)


def first_account(load: Callable[[str], Credential]) -> FirstAccount:
    """FirstAccount over the accounts table and a loader of their secrets."""
    def find(kind: str, skip: tuple[str, ...] = ()) -> Credential | None:
        with session() as db:
            row = db.query(Account).filter(Account.kind == kind, Account.name.not_in(skip)).order_by(Account.name).first()

        try:
            return load(row.name) if row else None

        except ToolError:
            return None   # no password yet: as if there were no account

    return find


def kind_of(plugin: str, manifest: PluginManifest, *, draft: bool = False) -> AccountKind | None:
    """The plugin's own account kind, if its manifest declares one (`account.fields`);
    a draft's, before the plugin was ever approved, so that it can be tried with one."""
    spec = manifest.account
    if spec is None or spec.fields is None:
        return None

    # Its fields are its checks (AccountKind.settle): nothing of its own to add.
    return AccountKind(
        name=spec.kind,
        title=(spec.title or manifest.title) + (" (черновик плагина)" if draft else ""),
        fields=tuple(
            AccountField(f.name, f.title, type=f.type, required=f.required, choices=tuple(f.choices), hint=f.hint, default=f.default)
            for f in spec.fields
        ),
        secret_title=spec.secret_title,
        owner=plugin,
    )


class Plugins:
    """The approved plugins' servers in the registry; what went wrong with each."""

    def __init__(self, registry: ToolRegistry, storage: StorageSettings, first_account: FirstAccount | None = None):

        self.registry      = registry
        self.storage       = storage
        self.first_account = first_account
        # What went wrong with each, the registry's: the catalog tells whoever asks.
        self.errors = registry.unavailable
        # The account kind each plugin declared, by plugin.
        self._kinds: dict[str, str] = {}
        # One start, stop or account change of a plugin at a time: two at once each took
        # the other's servers over, and processes holding deleted accounts' secrets went
        # on with nothing tracking them.
        self._locks: dict[str, asyncio.Lock] = {}


    def _lock(self, name: str) -> asyncio.Lock:
        return self._locks.setdefault(name, asyncio.Lock())


    async def start_all(self) -> None:
        # Drafts a migration made have their packages resolved first.
        for row in store.rows("draft"):
            if row.packages is None:
                try:
                    await asyncio.to_thread(store.finish_draft, self.storage, row.name)

                except ToolError as e:
                    log.error("plugin %s: draft not finished: %s", row.name, e)

        for row in store.rows("current"):
            await self.start(row.name)

        # A plugin that is a draft only: its own account kind, to try it with an account.
        current = {row.name for row in store.rows("current")}
        for row in store.rows("draft"):
            if row.name not in current:
                self.offer_kind(row.name)


    async def start(self, name: str, *, fresh: bool = False) -> None:
        """Start (or restart) the plugin's approved code; a failure is kept, not raised.
        `fresh`: every process of it anew, its accounts' too."""
        async with self._lock(name):
            await self._start(name, fresh=fresh)


    async def _start(self, name: str, *, fresh: bool = False) -> None:
        row = store.row(name, "current")
        if row is None:
            await self._stop(name)
            return

        # Its account kind first: accounts of it can be made even before its server runs.
        manifest = PluginManifest.model_validate(row.manifest)
        self._offer_kind(name, manifest)

        try:
            # Its files checked against the approved hash, its .venv built.
            upstream = await asyncio.to_thread(upstream_of, self.storage, row)
            # One server without accounts, started now; with accounts, none until a call.
            await self.registry.connect(upstream, fresh=fresh, start=manifest.account is None)

        except ToolError as e:
            # Not the code that was approved, or a server that does not start: none runs.
            log.error("plugin %s not started: %s", name, e)
            await self.registry.disconnect(name)
            self.errors[name] = str(e)
            return

        self.errors.pop(name, None)


    async def approve(self, name: str, seen_hash: str) -> dict[str, Any]:
        """The draft the person read becomes the approved code (store.approve), and its
        server starts in place of the old code's.

        Windows deletes neither a running program's files nor a folder a process works in:
        there the old code's servers stop before its folder goes (a call in progress is
        cut, as on a restart). Elsewhere they go on until the new code's server takes over."""
        stopped = os.name == "nt" and store.row(name, "current") is not None
        if stopped:
            await self.stop(name, "одобряется новый код плагина")

        try:
            view = await asyncio.to_thread(store.approve, self.storage, name, seen_hash)

        except BaseException:
            if stopped:
                # Not approved: the old code goes on.
                await self.start(name)
            raise

        await self.start(name)

        return view


    async def stop(self, name: str, why: str = "") -> None:
        async with self._lock(name):
            await self._stop(name, why)


    async def _stop(self, name: str, why: str = "") -> None:
        self.errors.pop(name, None)
        await self.registry.disconnect(name, why)

        if name in self._kinds:
            drop_account_kind(self._kinds.pop(name), name)


    async def account_changed(self, kind: str, name: str | None = None) -> None:
        """An account of this kind was made, changed or removed: its own server stops (the
        next call starts it with the account as it is). Nothing else of the plugin is
        touched: the catalog is the approved list, not a server's."""
        if name is None:
            return

        for row in store.rows("current"):
            manifest = PluginManifest.model_validate(row.manifest)
            if manifest.account is None or manifest.account.kind != kind:
                continue

            async with self._lock(row.name):
                running = self.registry.upstreams.get(row.name)
                if running is not None:
                    await running.drop_account(name, f"аккаунт «{name}» изменён или удалён")


    def offer_kind(self, name: str) -> None:
        """After a draft is written or thrown away: the kind of the approved code if there
        is one, else the draft's, else none."""
        current, draft = store.row(name, "current"), store.row(name, "draft")
        row = current or draft

        if row is None:
            if name in self._kinds:
                drop_account_kind(self._kinds.pop(name), name)
            return

        self._offer_kind(name, PluginManifest.model_validate(row.manifest), draft=current is None)


    def _offer_kind(self, name: str, manifest: PluginManifest, *, draft: bool = False) -> None:
        kind = kind_of(name, manifest, draft=draft)

        if name in self._kinds and (kind is None or self._kinds[name] != kind.name):
            drop_account_kind(self._kinds.pop(name), name)

        if kind is not None:
            try:
                account_kind(kind)
                self._kinds[name] = kind.name

            except ValueError:
                log.error("plugin %s: account kind %s is another's", name, kind.name)


    async def stop_idle(self) -> int:
        """The account servers idle for `plugin_account_idle_min`: stopped (each a process
        holding an account's secret, kept for nothing)."""
        idle_sec = tunables.get("plugin_account_idle_min") * 60

        return sum([await upstream.stop_idle(idle_sec) for upstream in list(self.registry.upstreams.values())])


    async def state(self, name: str) -> dict[str, Any]:
        """Running is its process answering, not its server being registered: a process
        killed between calls is not running (the next call starts it anew)."""
        upstream = self.registry.upstreams.get(name)
        running = upstream is not None and await upstream.alive()
        error = self.errors.get(name) or (None if running or upstream is None else "Процесс сервера не отвечает: следующий вызов запустит его заново")

        # A plugin with accounts runs servers for its accounts only: «running» — it is offered.
        if upstream is not None and upstream.manifest.account is not None:
            running, error = name not in self.errors, self.errors.get(name)

        return {"running": running, "error": error, "tools": sorted(spec for spec in upstream.specs()) if upstream else []}


async def check_draft(storage: StorageSettings, name: str, first_account: FirstAccount | None = None) -> dict[str, Any]:
    """Run the draft's server once to see the tools it offers: what the person reads
    before approving. The person asked for it: the code is not approved yet."""
    row = store.row(name, "draft")
    if row is None:
        raise ToolError(f"У плагина «{name}» нет черновика")

    # Code not approved yet gets an account only of the kind it brings itself — accounts
    # the person made to try this very draft, of a plugin never approved; never another
    # plugin's, never a mailbox, nor those made for the approved code of the same plugin.
    spec = PluginManifest.model_validate(row.manifest).account
    registered = get_account_kind(spec.kind) if spec is not None else None
    own = (
        spec is not None and spec.fields is not None and registered is not None and registered.owner == name
        and store.row(name, "current") is None
    )
    upstream = await asyncio.to_thread(upstream_of, storage, row, first_account if own else None)

    try:
        await upstream.start()
        shown = [upstream.live(spec.remote_name) for spec in upstream.specs().values()]

    finally:
        await upstream.stop()

    await asyncio.to_thread(store.set_tools, name, row.hash, shown)

    return await asyncio.to_thread(store.view, storage, name, "draft")


async def try_draft(storage: StorageSettings, name: str, tool: str, args: dict[str, Any], ctx: ToolContext) -> Any:
    """One call of a draft's tool (tools.try in a chat): its server for this call only."""
    row = store.row(name, "draft")
    if row is None:
        raise ToolError(f"У плагина «{name}» нет черновика: сначала tools.draft")

    # A plugin for accounts: the account the person named (tools.try's `account`, its
    # secret loaded by the executor) runs a process of its own, as after approval.
    if PluginManifest.model_validate(row.manifest).account is not None and "account" not in ctx.credentials:
        raise ToolError(f"Плагин «{name}» работает от имени аккаунта: укажи account")

    upstream = await asyncio.to_thread(upstream_of, storage, row)

    try:
        await upstream.start()
        spec = upstream.specs().get(f"{name}.{tool}")
        if spec is None:
            raise ToolError(f"В черновике «{name}» нет инструмента {tool}")

        return await spec.call(spec.parse(args), ctx)

    finally:
        await upstream.stop()

// Accounts the commands use (mail and others): the form comes from the kind's declared
// fields, so nothing here knows about mail. The password goes to the secret store and
// never comes back: editing an account leaves it as it is unless a new one is typed.

import { useQueryClient } from "@tanstack/react-query";
import { Pencil, Plus, Trash2 } from "lucide-react";
import { useState } from "react";

import { api } from "@/api/client";
import { keys, useAccountKinds, useAccounts } from "@/api/queries";
import type { Account, AccountKindSpec } from "@/api/types";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Section, selectClass, useAction } from "@/settings/common";
import { Labeled } from "@/settings/Models";

export function Accounts() {
  const accounts = useAccounts();
  const kinds = useAccountKinds();
  const [adding, setAdding] = useState(false);

  return (
    <Section title="Аккаунты" description="Почта и другие учётные записи, с которыми работают команды. Пароль хранится в хранилище секретов и обратно не показывается.">
      <div className="flex flex-col gap-2">
        {accounts.data?.map((account) => (
          <AccountRow key={account.id} account={account} kind={kinds.data?.[account.kind]} />
        ))}
        {accounts.data?.length === 0 && <p className="text-sm text-muted-foreground">Аккаунтов нет.</p>}
      </div>
      {adding && kinds.data ? (
        <AccountForm kinds={kinds.data} onDone={() => setAdding(false)} />
      ) : (
        <Button variant="outline" className="self-start" onClick={() => setAdding(true)}>
          <Plus /> Добавить аккаунт
        </Button>
      )}
    </Section>
  );
}

function AccountRow({ account, kind }: { account: Account; kind: AccountKindSpec | undefined }) {
  const queryClient = useQueryClient();
  const kinds = useAccountKinds();
  const { busy, error, run } = useAction();
  const [checked, setChecked] = useState<string | null>(null);
  const [armed, setArmed] = useState(false);
  const [editing, setEditing] = useState(false);

  if (editing && kinds.data) return <AccountForm kinds={kinds.data} account={account} onDone={() => (setEditing(false), setChecked(null))} />;

  const shown = (kind?.fields ?? []).filter((field) => account.config[field.name] !== undefined && account.config[field.name] !== "").slice(0, 3);

  return (
    <div className="flex flex-col gap-2 rounded-lg border p-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{account.name}</span>
        <span className="text-sm text-muted-foreground">{kind?.title ?? account.kind}</span>
      </div>
      <div className="text-xs text-muted-foreground">{shown.map((field) => `${field.title}: ${String(account.config[field.name])}`).join(" · ")}</div>
      <div className="flex gap-2">
        <Button
          size="sm"
          variant="outline"
          onClick={() =>
            run("check", async () => {
              setChecked(null);
              const result = await api<{ status: string }>(`/accounts/${account.name}/check`, { method: "POST" });
              setChecked(result.status === "ok" ? "Вход удался" : result.status === "unchecked" ? "Этот вид не умеет проверять вход" : result.status);
            })
          }
          disabled={busy !== null}
        >
          {busy === "check" ? "Проверяю…" : "Проверить вход"}
        </Button>
        <Button size="sm" variant="ghost" onClick={() => setEditing(true)} disabled={busy !== null || !kind}>
          <Pencil /> Изменить
        </Button>
        <Button
          size="sm"
          variant={armed ? "destructive" : "ghost"}
          onBlur={() => setArmed(false)}
          onClick={
            armed
              ? () =>
                  run("delete", async () => {
                    await api(`/accounts/${account.name}`, { method: "DELETE" });
                    queryClient.invalidateQueries({ queryKey: keys.accounts });
                  })
              : () => setArmed(true)
          }
          disabled={busy !== null}
        >
          <Trash2 /> {armed ? "Точно удалить?" : "Удалить"}
        </Button>
      </div>
      {checked && <p className="text-sm text-success">{checked}</p>}
      {error && <p className="text-sm text-destructive">{error}</p>}
    </div>
  );
}

// One choice of «Вид»: a kind with one of its providers (presets), or the kind with one's
// own settings. A provider fills the fields it sets; the form asks for the rest.
type Choice = { kind: string; preset: string; title: string };

export function choices(kinds: Record<string, AccountKindSpec>): Choice[] {
  return Object.entries(kinds).flatMap(([kind, spec]) => {
    const presets = Object.keys(spec.presets);
    if (presets.length === 0) return [{ kind, preset: "", title: spec.title }];

    return [
      ...presets.map((preset) => ({ kind, preset, title: spec.preset_titles?.[preset] ?? `${spec.title}: ${preset}` })),
      { kind, preset: "", title: `${spec.title} — свой сервер` },
    ];
  });
}

// The provider a saved account was made with: the one whose every setting it has.
export function presetOf(spec: AccountKindSpec | undefined, config: Record<string, unknown>): string {
  const found = Object.entries(spec?.presets ?? {}).find(([, values]) =>
    Object.entries(values).every(([key, value]) => String(config[key] ?? "") === String(value)),
  );

  return found?.[0] ?? "";
}

// A new account, or an existing one (`account`): then the name and kind stay, the
// settings start from what is saved, and an empty password keeps the saved one.
function AccountForm({ kinds, account, onDone }: { kinds: Record<string, AccountKindSpec>; account?: Account; onDone: () => void }) {
  const queryClient = useQueryClient();
  const { busy, error, run } = useAction();
  const options = choices(kinds);
  const [kindName, setKindName] = useState(account?.kind ?? options[0]?.kind ?? "");
  const [preset, setPreset] = useState(() => (account ? presetOf(kinds[account.kind], account.config) : options[0]?.preset ?? ""));
  const [name, setName] = useState(account?.name ?? "");
  const [config, setConfig] = useState<Record<string, string>>(() =>
    Object.fromEntries(Object.entries(account?.config ?? {}).map(([key, value]) => [key, value == null ? "" : String(value)])),
  );
  const [secret, setSecret] = useState("");

  const kind = kinds[kindName];
  const presetValues = (preset && kind?.presets[preset]) || {};

  const save = () =>
    run("save", async () => {
      // Only what the user typed: the preset fills the rest on the server.
      const typed = Object.fromEntries(
        Object.entries(config)
          .filter(([, value]) => value !== "")
          .map(([key, value]) => [key, kind.fields.find((field) => field.name === key)?.type === "number" ? Number(value) : value]),
      );

      // A provider's own settings go as the provider: what the form did not show is its.
      const own = preset ? Object.fromEntries(Object.entries(typed).filter(([key]) => !kind.fields.find((f) => f.name === key)?.by_preset)) : typed;

      await api("/accounts", { method: "POST", json: { name, kind: kindName, preset: preset || null, config: own, secret: secret || null } });
      await queryClient.invalidateQueries({ queryKey: keys.accounts });
      onDone();
    });

  if (!kind) return <p className="text-sm text-muted-foreground">Ни одна группа команд не объявила видов аккаунтов.</p>;

  return (
    <div className="flex flex-col gap-2 rounded-lg border border-dashed p-3">
      <Labeled title="Вид">
        <select
          className={selectClass}
          value={`${kindName}|${preset}`}
          onChange={(e) => {
            const [nextKind, nextPreset] = e.target.value.split("|");
            // Another kind starts afresh; another provider of the same kind keeps the address.
            if (nextKind !== kindName) setConfig({});
            setKindName(nextKind);
            setPreset(nextPreset ?? "");
          }}
          disabled={account !== undefined && options.filter((option) => option.kind === account.kind).length < 2}
        >
          {options
            .filter((option) => !account || option.kind === account.kind)
            .map((option) => (
              <option key={`${option.kind}|${option.preset}`} value={`${option.kind}|${option.preset}`}>
                {option.title}
              </option>
            ))}
        </select>
      </Labeled>

      <Labeled title={account ? "Имя аккаунта — не меняется: по нему его называют задачи" : "Имя аккаунта (латиница, цифры, _ и -) — по нему его называют задачи"}>
        <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="work" disabled={account !== undefined} />
      </Labeled>

      {kind.fields.filter((field) => !(preset && field.by_preset)).map((field) => {
        const fromPreset = presetValues[field.name];
        const empty = fromPreset !== undefined ? `как у провайдера (${String(fromPreset)})` : field.default ? `по умолчанию (${field.default})` : "по умолчанию";
        const title = `${field.title}${field.required ? " *" : ""}${field.hint ? ` — ${field.hint}` : ""}`;

        return (
          <Labeled key={field.name} title={title}>
            {field.type === "choice" ? (
              <select className={selectClass} value={config[field.name] ?? ""} onChange={(e) => setConfig((c) => ({ ...c, [field.name]: e.target.value }))}>
                <option value="">{empty}</option>
                {field.choices.map((choice) => (
                  <option key={choice} value={choice}>
                    {choice}
                  </option>
                ))}
              </select>
            ) : (
              <Input
                type={field.type === "number" ? "number" : "text"}
                value={config[field.name] ?? ""}
                onChange={(e) => setConfig((c) => ({ ...c, [field.name]: e.target.value }))}
                placeholder={fromPreset !== undefined ? String(fromPreset) : field.default}
              />
            )}
          </Labeled>
        );
      })}

      <Labeled title={account ? kind.secret_title : `${kind.secret_title} *`}>
        <Input
          type="password"
          autoComplete="new-password"
          value={secret}
          onChange={(e) => setSecret(e.target.value)}
          placeholder={account ? "оставить сохранённый" : ""}
        />
      </Labeled>

      <div className="flex gap-2">
        <Button size="sm" onClick={save} disabled={busy !== null || !name || (!account && !secret)}>
          Сохранить
        </Button>
        <Button size="sm" variant="ghost" onClick={onDone}>
          Отмена
        </Button>
      </div>
      {error && <p className="text-sm text-destructive">{error}</p>}
    </div>
  );
}

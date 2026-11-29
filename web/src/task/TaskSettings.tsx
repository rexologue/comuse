// A step's settings (docs/TASKS.md#настройки): the command's default or the step's own
// value, which holds while the step is the same. Each change is saved at once.

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { api, ApiError } from "@/api/client";
import { keys, useTaskSettings } from "@/api/queries";
import type { SettingChange, SettingField, TaskSettings as Settings } from "@/api/types";
import { Input } from "@/components/ui/input";
import { selectClass } from "@/settings/common";

export function StepSettings({ taskId, versionId, step }: { taskId: string; versionId: string; step: string }) {
  const settings = useTaskSettings(taskId);
  const { change, error } = useSettingChange(taskId);

  const item = (settings.data?.settings ?? []).find((entry) => entry.step === step && entry.version_id === versionId);
  if (!item) return null;

  return (
    <div className="flex flex-col">
      <div className="pt-2 text-xs text-muted-foreground">Настройки шага</div>
      {item.fields.map((field) => (
        <Row
          key={field.name}
          field={field}
          value={field.value}
          inherit={`По умолчанию · ${shown(field.default)}`}
          onChange={(value) => change({ step, version_id: versionId, field: field.name, value })}
        />
      ))}
      {error && <p className="pt-2 text-sm text-destructive">{error}</p>}
    </div>
  );
}

function useSettingChange(taskId: string) {
  const queryClient = useQueryClient();
  const [error, setError] = useState<string | null>(null);

  const change = async (item: SettingChange) => {
    setError(null);
    try {
      const updated = await api<Settings>(`/tasks/${taskId}/settings`, { method: "PATCH", json: { changes: [item] } });
      queryClient.setQueryData(keys.taskSettings(taskId), updated);
    } catch (e) {
      const errors = e instanceof ApiError ? (e.details as { errors?: string[] } | undefined)?.errors : undefined;
      setError(errors?.join("; ") ?? String(e instanceof Error ? e.message : e));
    }
  };

  return { change, error };
}

// One setting: its title and description on the left, the value on the right. `null` is
// «not set»: the step runs on the default, named in `inherit`.
function Row({ field, value, inherit, onChange }: { field: SettingField; value: unknown; inherit: string; onChange: (value: unknown) => void }) {
  return (
    <div className="flex items-center gap-3 border-t py-2 first:border-t-0">
      <div className="min-w-0 flex-1">
        <div className="text-sm">{field.title}</div>
        {field.description && <div className="text-xs text-muted-foreground">{field.description}</div>}
      </div>
      <Value schema={field.schema} value={value} inherit={inherit} onChange={onChange} />
    </div>
  );
}

function Value({ schema, value, inherit, onChange }: { schema: Record<string, unknown>; value: unknown; inherit: string; onChange: (value: unknown) => void }) {
  const choices = (schema.enum as unknown[] | undefined) ?? (schema.type === "boolean" ? [true, false] : undefined);

  if (choices) {
    const index = value === null || value === undefined ? "" : String(choices.findIndex((choice) => choice === value));

    return (
      <select className={`${selectClass} max-w-48`} value={index} onChange={(e) => onChange(e.target.value === "" ? null : choices[Number(e.target.value)])}>
        <option value="">{inherit}</option>
        {choices.map((choice, i) => (
          <option key={String(choice)} value={String(i)}>
            {shown(choice)}
          </option>
        ))}
      </select>
    );
  }

  return <TextValue number={schema.type === "integer" || schema.type === "number"} value={value} inherit={inherit} onChange={onChange} />;
}

// Saved when the field is left or Enter pressed; emptied — back to the default.
function TextValue({ number, value, inherit, onChange }: { number: boolean; value: unknown; inherit: string; onChange: (value: unknown) => void }) {
  const [text, setText] = useState(value === null || value === undefined ? "" : String(value));

  useEffect(() => setText(value === null || value === undefined ? "" : String(value)), [value]);

  const commit = () => {
    const next = text.trim() === "" ? null : number ? Number(text) : text;
    if (next !== (value ?? null)) onChange(next);
  };

  return (
    <Input
      className="max-w-48"
      type={number ? "number" : "text"}
      value={text}
      placeholder={inherit}
      onChange={(e) => setText(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => e.key === "Enter" && commit()}
    />
  );
}

function shown(value: unknown): string {
  if (value === true) return "вкл";
  if (value === false) return "выкл";
  if (value === null || value === undefined || value === "") return "—";

  return String(value);
}


// Settings: the language model, today's token use and the daily budget, the editor citations
// open in, the local models, and where the settings are stored.

import { useEffect, useId, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { Check, Loader2 } from "lucide-react";
import type { ReactNode } from "react";

import { PageHeader } from "../components/shell/PageHeader";
import { ModelsCard } from "../components/settings/ModelsCard";
import { ProviderForm } from "../components/settings/ProviderForm";
import { useSaveSettings, useSettings, useUsage } from "../hooks/useSettings";
import { formatTokens } from "../lib/answer";
import type { EditorName, Settings } from "../lib/types";

const EDITORS: [EditorName, string][] = [
  ["vscode", "VS Code"],
  ["cursor", "Cursor"],
  ["windsurf", "Windsurf"],
  ["zed", "Zed"],
  ["idea", "IntelliJ IDEA"],
  ["pycharm", "PyCharm"],
  ["sublime", "Sublime Text"],
  ["none", "Don't offer to open files"],
];

function Section({
  id,
  title,
  description,
  children,
}: {
  id: string;
  title: string;
  description?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section
      id={id}
      aria-labelledby={`${id}-title`}
      className="scroll-mt-4 py-7 first:pt-2"
    >
      <h2 id={`${id}-title`} className="text-[15px] font-semibold">
        {title}
      </h2>
      {description && (
        <p className="mt-1 text-sm text-text-secondary">{description}</p>
      )}
      <div className="mt-4">{children}</div>
    </section>
  );
}

function BudgetForm({ settings }: { settings: Settings }) {
  const id = useId();
  const save = useSaveSettings();
  const usage = useUsage();
  const [budget, setBudget] = useState(
    String(settings.generation.daily_token_budget || ""),
  );
  const lockedBy = settings.locked["generation.daily_token_budget"];
  const value = budget.trim() === "" ? 0 : Number(budget);
  const valid = Number.isInteger(value) && value >= 0;
  const changed = value !== settings.generation.daily_token_budget;

  return (
    <div className="flex flex-col gap-5">
      {usage.data && (
        <div className="overflow-x-auto rounded-xl border border-border-subtle">
          <table className="w-full text-left text-sm">
            <caption className="sr-only">Tokens used today by model</caption>
            <thead className="text-xs text-text-secondary">
              <tr className="border-b border-border-subtle">
                <th scope="col" className="px-3.5 py-2 font-normal">
                  Model
                </th>
                <th scope="col" className="px-3.5 py-2 text-right font-normal">
                  Calls
                </th>
                <th scope="col" className="px-3.5 py-2 text-right font-normal">
                  Prompt
                </th>
                <th scope="col" className="px-3.5 py-2 text-right font-normal">
                  Cached
                </th>
                <th scope="col" className="px-3.5 py-2 text-right font-normal">
                  Answer
                </th>
              </tr>
            </thead>
            <tbody>
              {usage.data.models.length === 0 && (
                <tr>
                  <td colSpan={5} className="px-3.5 py-3 text-text-secondary">
                    No LLM calls yet today.
                  </td>
                </tr>
              )}
              {usage.data.models.map((row) => (
                <tr
                  key={`${row.backend}/${row.model}`}
                  className="border-b border-border-subtle last:border-0"
                >
                  <td className="px-3.5 py-2 font-mono text-[13px]">
                    {row.model}{" "}
                    <span className="text-text-secondary">· {row.backend}</span>
                  </td>
                  <td className="px-3.5 py-2 text-right tabular-nums">
                    {row.calls}
                  </td>
                  <td className="px-3.5 py-2 text-right tabular-nums">
                    {formatTokens(row.prompt_tokens)}
                  </td>
                  <td className="px-3.5 py-2 text-right tabular-nums">
                    {formatTokens(row.cached_tokens)}
                  </td>
                  <td className="px-3.5 py-2 text-right tabular-nums">
                    {formatTokens(row.completion_tokens)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="border-t border-border-subtle px-3.5 py-2 text-[13px] text-text-soft">
            {usage.data.billed_tokens.toLocaleString()} tokens counted today
            (cached prompt tokens don't count). The day starts at midnight UTC.
          </p>
        </div>
      )}

      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (valid) save.mutate({ generation: { daily_token_budget: value } });
        }}
        className="flex flex-col gap-1.5"
      >
        <label htmlFor={id} className="field-label">
          Daily token budget
        </label>
        <div className="flex flex-wrap items-center gap-2">
          <input
            id={id}
            inputMode="numeric"
            value={budget}
            onChange={(e) => setBudget(e.target.value.replace(/[^\d]/g, ""))}
            disabled={Boolean(lockedBy)}
            placeholder="No limit"
            aria-describedby={`${id}-help`}
            className="field w-48 tabular-nums"
          />
          <button
            type="submit"
            disabled={!valid || !changed || save.isPending}
            className="btn-secondary"
          >
            {save.isPending && <Loader2 size={14} className="animate-spin" />}
            Save
          </button>
          {save.isSuccess && !changed && (
            <span
              className="flex items-center gap-1 text-sm text-[#7ee2a0]"
              role="status"
            >
              <Check size={14} aria-hidden="true" /> Saved
            </span>
          )}
        </div>
        <p id={`${id}-help`} className="text-xs text-text-secondary">
          {lockedBy
            ? `Set by ${lockedBy}, so it can't be changed here.`
            : "Glowfin stops asking the model once this many tokens were used today. Empty means no limit. Groq's free tier allows about 200,000 a day per model."}
        </p>
        {save.isError && (
          <p className="text-sm text-danger">{save.error.message}</p>
        )}
      </form>
    </div>
  );
}

function EditorSelect({ settings }: { settings: Settings }) {
  const id = useId();
  const save = useSaveSettings();
  const lockedBy = settings.locked["ui.editor"];
  return (
    <div className="flex flex-col gap-1.5">
      <label htmlFor={id} className="field-label">
        Open cited code in
      </label>
      <div className="flex items-center gap-2">
        <select
          id={id}
          value={settings.ui.editor}
          disabled={Boolean(lockedBy) || save.isPending}
          onChange={(e) =>
            save.mutate({ editor: e.target.value as EditorName })
          }
          className="field w-64"
        >
          {EDITORS.map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
        {save.isPending && (
          <Loader2 size={15} className="animate-spin text-text-secondary" />
        )}
        {save.isSuccess && (
          <span
            className="flex items-center gap-1 text-sm text-[#7ee2a0]"
            role="status"
          >
            <Check size={14} aria-hidden="true" /> Saved
          </span>
        )}
      </div>
      <p className="text-xs text-text-secondary">
        {lockedBy
          ? `Set by ${lockedBy}, so it can't be changed here.`
          : "The code panel's Open in editor button jumps to the cited line in this editor."}
      </p>
    </div>
  );
}

export function SettingsPage() {
  const settings = useSettings();
  const { hash } = useLocation();

  useEffect(() => {
    if (!hash || !settings.data) return;
    document.getElementById(hash.slice(1))?.scrollIntoView({ block: "start" });
  }, [hash, settings.data]);

  return (
    <div className="min-h-0 flex-1 overflow-y-auto">
      <PageHeader
        title="Settings"
        subtitle="The model that writes answers, your editor, and today's token use. Saved on this computer."
      />
      <div className="mx-auto w-full max-w-[1240px] px-4 pb-16 sm:px-6">
        <div className="max-w-3xl divide-y divide-border-subtle">
          {settings.isLoading && (
            <div className="flex justify-center py-16">
              <Loader2
                size={20}
                className="animate-spin text-text-secondary"
                aria-label="Loading"
              />
            </div>
          )}
          {settings.isError && (
            <p className="py-10 text-sm text-danger">
              Couldn't load the settings: {settings.error.message}
            </p>
          )}
          {settings.data && (
            <>
              <Section
                id="model"
                title="Language model"
                description="Writes the answers from the code Glowfin finds. Only the question and the excerpts it needs are sent to the provider."
              >
                {!settings.data.llm_ready && (
                  <p className="mb-4 rounded-xl border border-warning/30 bg-warning/5 px-3.5 py-2.5 text-sm">
                    {settings.data.llm_refused ??
                      "The model isn't ready to answer yet: add an API key (or an endpoint) below."}
                  </p>
                )}
                <ProviderForm settings={settings.data} />
              </Section>
              <Section
                id="usage"
                title="Usage today"
                description="Tokens sent to and received from the language model today, on this computer."
              >
                <BudgetForm settings={settings.data} />
              </Section>
              <Section id="editor" title="Editor">
                <EditorSelect settings={settings.data} />
              </Section>
              <Section
                id="models"
                title="Local models"
                description="Search, ranking and answer checking run on this computer with these models."
              >
                <ModelsCard />
              </Section>
              <Section id="files" title="Where settings are kept">
                <dl className="grid gap-3 text-sm sm:grid-cols-[10rem_1fr]">
                  <dt className="text-text-secondary">Settings</dt>
                  <dd className="break-all font-mono text-[13px]">
                    {settings.data.files.config}
                  </dd>
                  <dt className="text-text-secondary">API keys</dt>
                  <dd className="break-all font-mono text-[13px]">
                    {settings.data.files.credentials}
                  </dd>
                </dl>
                <p className="mt-3 text-xs text-text-secondary">
                  Environment variables and a project's{" "}
                  <code className="font-mono">.glowfin.toml</code> take
                  precedence over these files. Want to walk through setup again?{" "}
                  <Link
                    to="/welcome"
                    className="text-link underline underline-offset-2"
                  >
                    Open the setup guide
                  </Link>
                  .
                </p>
              </Section>
            </>
          )}
        </div>
      </div>
    </div>
  );
}

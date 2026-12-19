import { type FormEvent, useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Loader2, X } from "lucide-react";
import {
  fetchIssueReporting,
  saveIssueReporting,
  testIssueReporting,
  type Forge,
  type IssueReportCheck,
  type IssueReportingConfig,
  type IssueReportingStatus,
} from "@/api/admin";
import { ApiError } from "@/api/client";

function errorText(err: unknown): string {
  if (err instanceof ApiError) {
    const detail = (err.body as { detail?: unknown } | null)?.detail;
    if (typeof detail === "string") return detail;
    return err.message || `HTTP ${err.status}`;
  }
  return err instanceof Error ? err.message : String(err);
}

const muted = { color: "var(--color-text-muted)" };
const field = {
  borderColor: "var(--color-border)",
  backgroundColor: "var(--color-surface)",
};

export default function IssueReportingSection() {
  const qc = useQueryClient();
  const status = useQuery<IssueReportingStatus, ApiError>({
    queryKey: ["admin", "issue-reporting"],
    queryFn: fetchIssueReporting,
    retry: (_attempt, err) => err.status >= 500,
  });

  const [form, setForm] = useState<IssueReportingConfig | null>(null);
  useEffect(() => {
    if (status.data && form === null) {
      const { enabled, forge, base_url, repository } = status.data;
      setForm({ enabled, forge, base_url, repository });
    }
  }, [status.data, form]);

  const save = useMutation({
    mutationFn: saveIssueReporting,
    onSuccess: (data) => {
      qc.setQueryData(["admin", "issue-reporting"], data);
      const { enabled, forge, base_url, repository } = data;
      setForm({ enabled, forge, base_url, repository });
    },
  });
  const test = useMutation({
    mutationFn: testIssueReporting,
    onSettled: () =>
      qc.invalidateQueries({ queryKey: ["admin", "issue-reporting"] }),
  });

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (form) save.mutate(form);
  };
  const set = (patch: Partial<IssueReportingConfig>) =>
    setForm((f) => (f ? { ...f, ...patch } : f));

  return (
    <section
      className="mb-6 rounded border p-4"
      style={{
        backgroundColor: "var(--color-surface)",
        borderColor: "var(--color-border)",
      }}
    >
      <h2 className="mb-1 text-sm font-medium">Issue reporting</h2>
      <p className="mb-3 text-xs" style={muted}>
        Posts shelf's own failures — unhandled errors in requests and
        background jobs given up after their retries — as issues on a GitHub
        or Forgejo repository. One issue per root cause; repeats add a comment
        at most once an hour and reopen it if it was closed. Reports are
        scrubbed first: no tokens, credentials, e-mails, file names or
        document text, only short hashes you can look up in shelf's log. The
        token is read from <code>SHELF_ISSUE_REPORT_TOKEN</code> on the server
        and is never set or shown here.
      </p>

      {status.isLoading && (
        <p className="text-sm" style={muted}>
          Loading…
        </p>
      )}
      {status.error && (
        <p className="text-sm text-red-600" role="alert">
          {status.error.status === 403
            ? "You no longer have the admin role."
            : `Could not load settings: ${errorText(status.error)}`}
        </p>
      )}

      {status.data && form && (
        <>
          <form onSubmit={onSubmit} className="space-y-3 text-sm">
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={form.enabled}
                onChange={(e) => set({ enabled: e.target.checked })}
              />
              Report failures as issues
            </label>

            <div className="grid gap-3 sm:grid-cols-2">
              <label className="block">
                <span className="mb-1 block text-xs" style={muted}>
                  Forge
                </span>
                <select
                  value={form.forge}
                  onChange={(e) => set({ forge: e.target.value as Forge })}
                  className="w-full rounded border px-2 py-1"
                  style={field}
                >
                  <option value="github">GitHub</option>
                  <option value="forgejo">Forgejo</option>
                </select>
              </label>
              <label className="block">
                <span className="mb-1 block text-xs" style={muted}>
                  Repository
                </span>
                <input
                  value={form.repository}
                  onChange={(e) => set({ repository: e.target.value })}
                  placeholder="owner/name"
                  className="w-full rounded border px-2 py-1"
                  style={field}
                />
              </label>
            </div>

            {form.forge === "forgejo" && (
              <label className="block">
                <span className="mb-1 block text-xs" style={muted}>
                  Base URL
                </span>
                <input
                  value={form.base_url}
                  onChange={(e) => set({ base_url: e.target.value })}
                  placeholder="https://git.example.com"
                  className="w-full rounded border px-2 py-1"
                  style={field}
                />
                <span className="mt-1 block text-xs" style={muted}>
                  {status.data.allowed_hosts.length
                    ? `Allowed hosts: ${status.data.allowed_hosts.join(", ")}`
                    : "No Forgejo host is allowed yet — list it in SHELF_ISSUE_REPORT_ALLOWED_HOSTS on the server."}
                </span>
              </label>
            )}

            <p className="text-xs" style={muted}>
              Token:{" "}
              {status.data.token_configured
                ? "set on the server"
                : "not set — nothing can be posted until SHELF_ISSUE_REPORT_TOKEN is"}
              . At most {status.data.max_new_per_hour} new issues per hour.
            </p>

            <div className="flex flex-wrap items-center gap-2">
              <button
                type="submit"
                disabled={save.isPending}
                className="rounded px-3 py-1 text-sm text-white disabled:opacity-50"
                style={{ backgroundColor: "var(--color-accent)" }}
              >
                Save
              </button>
              <button
                type="button"
                disabled={test.isPending}
                onClick={() => test.mutate(form)}
                className="rounded border px-3 py-1 text-sm disabled:opacity-50"
                style={{ borderColor: "var(--color-border)" }}
              >
                Test access
              </button>
              {(save.isPending || test.isPending) && (
                <Loader2 className="h-4 w-4 animate-spin" />
              )}
              {save.isSuccess && !save.isPending && (
                <span className="text-xs" style={muted}>
                  Saved.
                </span>
              )}
            </div>
            {save.error && (
              <p className="text-sm text-red-600" role="alert">
                {errorText(save.error)}
              </p>
            )}
            {test.error && (
              <p className="text-sm text-red-600" role="alert">
                {errorText(test.error)}
              </p>
            )}
            {test.data && <CheckList checks={test.data.checks} />}
          </form>

          <h3 className="mb-1 mt-5 text-xs uppercase tracking-widest" style={muted}>
            Recent posts
          </h3>
          <p className="mb-2 text-xs" style={muted}>
            {status.data.pending} failure
            {status.data.pending === 1 ? "" : "s"} waiting to be posted
            {status.data.failing ? `, ${status.data.failing} retrying after an error` : ""}.
          </p>
          {status.data.posts.length === 0 ? (
            <p className="text-sm" style={muted}>
              Nothing posted yet.
            </p>
          ) : (
            <ul className="space-y-1 text-xs">
              {status.data.posts.map((p, i) => (
                <li key={`${p.created_at}-${i}`} className="flex gap-2">
                  {p.ok ? (
                    <Check className="h-3.5 w-3.5 shrink-0 text-green-600" />
                  ) : (
                    <X className="h-3.5 w-3.5 shrink-0 text-red-600" />
                  )}
                  <span className="whitespace-nowrap" style={muted}>
                    {new Date(p.created_at).toLocaleString()}
                  </span>
                  <span>{p.action}</span>
                  {p.fingerprint && <code>{p.fingerprint}</code>}
                  {/* The URL comes back from the forge; only ever an https link. */}
                  {p.issue_url?.startsWith("https://") && (
                    <a
                      href={p.issue_url}
                      target="_blank"
                      rel="noreferrer noopener"
                      className="underline"
                    >
                      issue
                    </a>
                  )}
                  {p.error && <span className="break-all text-red-600">{p.error}</span>}
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </section>
  );
}

function CheckList({ checks }: { checks: IssueReportCheck[] }) {
  return (
    <ul className="space-y-1 text-xs" aria-label="Access check">
      {checks.map((c) => (
        <li key={c.name} className="flex gap-2">
          {c.ok ? (
            <Check className="h-3.5 w-3.5 shrink-0 text-green-600" />
          ) : (
            <X className="h-3.5 w-3.5 shrink-0 text-red-600" />
          )}
          <span className="font-medium">{c.name}</span>
          <span style={muted}>{c.detail}</span>
        </li>
      ))}
    </ul>
  );
}

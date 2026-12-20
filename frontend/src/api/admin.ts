import { apiFetch } from "./client";
import type { Role } from "./me";

export interface AdminUser {
  id: string;
  email: string;
  display_name: string;
  role: Role;
  created_at: string;
}

export function fetchAdminUsers(): Promise<AdminUser[]> {
  return apiFetch<AdminUser[]>("/api/admin/users");
}

export interface CreateUserInput {
  email: string;
  display_name?: string;
  role?: Role;
}

/** Pre-provision an account. Nothing is synced from the identity
 * provider, so a colleague who hasn't signed in yet doesn't exist here —
 * this is how they get into the member picker ahead of their first
 * login, which then links onto the row by email. */
export function createUser(input: CreateUserInput): Promise<AdminUser> {
  return apiFetch<AdminUser>("/api/admin/users", {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export interface UpdateUserInput {
  role?: Role;
  display_name?: string;
}

export interface AuditEvent {
  id: string;
  created_at: string;
  action: string;
  /** "web" for the app, "api" for token clients. */
  via: string;
  actor_id: string | null;
  actor_name: string | null;
  actor_email: string | null;
  space_id: string | null;
  space_name: string | null;
  target_type: string | null;
  target_id: string | null;
  target_label: string | null;
  details: Record<string, unknown> | null;
}

export interface AuditPage {
  events: AuditEvent[];
  /** Cursor for the next, older page; null at the end. */
  next: string | null;
}

export interface AuditFilters {
  /** An exact action, or a family ending in "." (`item.`). */
  action?: string;
  actor_id?: string;
  space_id?: string;
  target_id?: string;
}

export function fetchAuditEvents(
  filters: AuditFilters,
  before?: string | null,
): Promise<AuditPage> {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(filters)) if (v) qs.set(k, v);
  if (before) qs.set("before", before);
  return apiFetch<AuditPage>(`/api/admin/audit?${qs.toString()}`);
}

export function fetchAuditActions(): Promise<string[]> {
  return apiFetch<string[]>("/api/admin/audit/actions");
}

/** Partial update — send only what changed. The display name is the one
 * part of an account that's editable, and only by an admin; a later OIDC
 * sign-in won't overwrite it, so a correction here sticks. */
export function updateUser(
  userId: string,
  input: UpdateUserInput,
): Promise<AdminUser> {
  return apiFetch<AdminUser>(`/api/admin/users/${userId}`, {
    method: "PATCH",
    body: JSON.stringify(input),
  });
}

// ── Issue reporting ─────────────────────────────────────────────────────────

export type Forge = "github" | "forgejo";

/** What the panel sets. The token is not part of it: it lives only in the
 * server's environment (SHELF_ISSUE_REPORT_TOKEN), and the API says no
 * more about it than whether one is set. */
export interface IssueReportingConfig {
  enabled: boolean;
  forge: Forge;
  /** Forgejo only, e.g. https://git.example.com. */
  base_url: string;
  /** owner/name */
  repository: string;
}

export interface IssueReportPost {
  created_at: string;
  /** "open" | "comment" | "reopen" | "test" */
  action: string;
  ok: boolean;
  fingerprint: string | null;
  issue_url: string | null;
  error: string | null;
}

export interface IssueReportingStatus extends IssueReportingConfig {
  token_configured: boolean;
  allowed_hosts: string[];
  max_new_per_hour: number;
  /** Failures not yet on the tracker, and how many of those last failed to post. */
  pending: number;
  failing: number;
  posts: IssueReportPost[];
}

export interface IssueReportCheck {
  name: string;
  ok: boolean;
  detail: string;
}

export function fetchIssueReporting(): Promise<IssueReportingStatus> {
  return apiFetch<IssueReportingStatus>("/api/admin/issue-reporting");
}

export function saveIssueReporting(
  config: IssueReportingConfig,
): Promise<IssueReportingStatus> {
  return apiFetch<IssueReportingStatus>("/api/admin/issue-reporting", {
    method: "PUT",
    body: JSON.stringify(config),
  });
}

/** Checks the token can read the repository and write issues. Posts nothing. */
export function testIssueReporting(
  config: IssueReportingConfig,
): Promise<{ ok: boolean; checks: IssueReportCheck[] }> {
  return apiFetch("/api/admin/issue-reporting/test", {
    method: "POST",
    body: JSON.stringify(config),
  });
}

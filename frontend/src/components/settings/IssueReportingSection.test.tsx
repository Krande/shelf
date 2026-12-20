import { beforeEach, describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import IssueReportingSection from "./IssueReportingSection";
import { mockFetch, nthRequestBody, renderWithProviders } from "@/test/utils";

const STATUS = {
  enabled: false,
  forge: "github",
  base_url: "",
  repository: "",
  token_configured: true,
  allowed_hosts: ["git.example.org"],
  max_new_per_hour: 5,
  pending: 1,
  failing: 0,
  posts: [
    {
      created_at: "2026-12-01T10:00:00+00:00",
      action: "open",
      ok: true,
      fingerprint: "abc123def456",
      issue_url: "https://github.com/owner/repo/issues/1",
      error: null,
    },
    {
      created_at: "2026-12-01T09:00:00+00:00",
      action: "comment",
      ok: false,
      fingerprint: "abc123def456",
      issue_url: "javascript:alert(1)",
      error: "HTTP 502 forge is down",
    },
  ],
};

beforeEach(() => {
  mockFetch({ "/api/admin/issue-reporting": { body: STATUS } });
});

describe("issue reporting", () => {
  it("shows the switch off, the token state and recent posts", async () => {
    renderWithProviders(<IssueReportingSection />);
    const box = await screen.findByRole("checkbox", {
      name: /report failures as issues/i,
    });
    expect(box).not.toBeChecked();
    expect(screen.getByText(/set on the server/i)).toBeInTheDocument();
    expect(screen.getByText("HTTP 502 forge is down")).toBeInTheDocument();
    // Only the https link is rendered as one.
    expect(screen.getAllByRole("link", { name: "issue" })).toHaveLength(1);
  });

  it("asks for a base URL only for Forgejo, naming the allowed hosts", async () => {
    renderWithProviders(<IssueReportingSection />);
    const forge = await screen.findByRole("combobox");
    expect(screen.queryByText(/base url/i)).toBeNull();
    await userEvent.selectOptions(forge, "forgejo");
    expect(screen.getByText(/base url/i)).toBeInTheDocument();
    expect(screen.getByText(/git\.example\.org/)).toBeInTheDocument();
  });

  it("saves the form without any token field", async () => {
    const fetchFn = mockFetch({
      "/api/admin/issue-reporting": { body: STATUS },
    });
    renderWithProviders(<IssueReportingSection />);
    await userEvent.click(
      await screen.findByRole("checkbox", { name: /report failures/i }),
    );
    await userEvent.type(
      screen.getByPlaceholderText("owner/name"),
      "owner/repo",
    );
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByText("Saved.");
    const put = fetchFn.mock.calls.findIndex(
      (c) => (c[1] as RequestInit | undefined)?.method === "PUT",
    );
    expect(nthRequestBody(fetchFn, put)).toEqual({
      enabled: true,
      forge: "github",
      base_url: "",
      repository: "owner/repo",
    });
  });

  it("shows the access check's results", async () => {
    mockFetch({
      "/api/admin/issue-reporting/test": {
        body: {
          ok: false,
          checks: [
            { name: "read repository", ok: true, detail: "owner/repo" },
            { name: "write issues", ok: false, detail: "token may not create issues here" },
          ],
        },
      },
      "/api/admin/issue-reporting": { body: STATUS },
    });
    renderWithProviders(<IssueReportingSection />);
    await userEvent.click(
      await screen.findByRole("button", { name: /test access/i }),
    );
    expect(
      await screen.findByText("token may not create issues here"),
    ).toBeInTheDocument();
  });
});

"""A small issue-tracker client for GitHub and Forgejo.

Both forges serve the same shape — `/repos/{owner}/{name}/issues`, its
comments, a PATCH to reopen — under a different root, so one class does
both. The differences that matter:

* Root: `https://api.github.com` vs `<base>/api/v1`.
* Labels on a new issue: GitHub takes names; Forgejo wants label *ids*,
  so names are resolved against the repository's labels and created
  when missing.

The token goes in the Authorization header and nowhere else: not in a
URL, not in an error message, not in a log line. Errors carry the
status and the forge's own message, with the token stripped from it in
case a forge ever echoes one back.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

Forge = Literal["github", "forgejo"]
FORGES: tuple[Forge, ...] = ("github", "forgejo")
GITHUB_API = "https://api.github.com"
LABEL_COLOR = "b60205"
USER_AGENT = "shelf-issue-reporter"


class ForgeError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ForgeConfigError(ValueError):
    """The configuration is unusable as given; nothing was sent."""


@dataclass(frozen=True)
class Issue:
    number: int
    url: str
    state: str  # "open" | "closed"


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def validate_repository(repository: str) -> str:
    repo = repository.strip().strip("/")
    owner, sep, name = repo.partition("/")
    ok_chars = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
    if (
        not sep
        or not owner
        or not name
        or "/" in name
        or not set(owner) <= ok_chars
        or not set(name) <= ok_chars
        or owner in (".", "..")
        or name in (".", "..")
    ):
        raise ForgeConfigError("Repository must be written owner/name")
    return repo


def validate_base_url(forge: str, base_url: str, allowed_hosts: list[str]) -> str:
    """Where the token may be sent.

    GitHub is always api.github.com and ignores `base_url`. A Forgejo
    URL must be https and name a host the operator listed in
    SHELF_ISSUE_REPORT_ALLOWED_HOSTS: the URL comes from the admin
    panel, the token from the environment, and without the list anyone
    holding an admin session could send the token to a host of theirs.
    """
    if forge == "github":
        return ""
    if forge != "forgejo":
        raise ForgeConfigError(f"Unknown forge {forge!r}")
    raw = base_url.strip().rstrip("/")
    if not raw:
        raise ForgeConfigError("Forgejo needs a base URL")
    parts = urlsplit(raw)
    if parts.scheme != "https":
        raise ForgeConfigError("The base URL must start with https://")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ForgeConfigError("The base URL must not carry credentials, a query or a fragment")
    host = (parts.hostname or "").lower()
    allowed = {h.strip().lower() for h in allowed_hosts if h.strip()}
    if not allowed:
        raise ForgeConfigError(
            "No Forgejo host is allowed yet: list it in "
            "SHELF_ISSUE_REPORT_ALLOWED_HOSTS on the server"
        )
    if host not in allowed:
        raise ForgeConfigError(f"{host} is not in SHELF_ISSUE_REPORT_ALLOWED_HOSTS")
    return raw


class ForgeClient:
    def __init__(
        self,
        *,
        forge: Forge,
        repository: str,
        token: str,
        base_url: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.forge = forge
        self.repository = repository
        self._token = token
        root = GITHUB_API if forge == "github" else f"{base_url.rstrip('/')}/api/v1"
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json" if forge == "github" else "application/json",
            "User-Agent": USER_AGENT,
        }
        self._http = httpx.AsyncClient(
            base_url=root,
            headers=headers,
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
        )
        self._label_ids: dict[str, int] = {}

    async def __aenter__(self) -> ForgeClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ── plumbing ─────────────────────────────────────────────────────────

    def _clean(self, text: str) -> str:
        if self._token:
            text = text.replace(self._token, "<redacted>")
        return text[:300]

    async def _request(
        self, method: str, path: str, *, expect: tuple[int, ...] = (200, 201), **kw: Any
    ) -> httpx.Response:
        try:
            r = await self._http.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise ForgeError(self._clean(f"{method} {path}: {type(exc).__name__}: {exc}")) from None
        if r.status_code not in expect:
            detail = ""
            try:
                body = r.json()
                if isinstance(body, dict):
                    detail = str(body.get("message") or "")
            except ValueError:
                detail = r.text[:200]
            raise ForgeError(
                self._clean(f"{method} {path}: HTTP {r.status_code} {detail}".strip()),
                status=r.status_code,
            )
        return r

    def _repo(self, suffix: str = "") -> str:
        return f"/repos/{self.repository}{suffix}"

    @staticmethod
    def _issue(data: dict[str, Any]) -> Issue:
        return Issue(
            number=int(data["number"]),
            url=str(data.get("html_url") or data.get("url") or ""),
            state=str(data.get("state") or "open"),
        )

    # ── labels ───────────────────────────────────────────────────────────

    async def _ensure_label_github(self, name: str) -> None:
        # 422 = it exists already, which is the common case.
        await self._request(
            "POST",
            self._repo("/labels"),
            json={"name": name, "color": LABEL_COLOR},
            expect=(201, 422),
        )

    async def _forgejo_label_id(self, name: str) -> int:
        if name in self._label_ids:
            return self._label_ids[name]
        page = 1
        while True:
            r = await self._request(
                "GET", self._repo("/labels"), params={"page": page, "limit": 50}
            )
            batch = r.json()
            if not isinstance(batch, list):
                break
            for lab in batch:
                self._label_ids[str(lab.get("name"))] = int(lab["id"])
            if name in self._label_ids or len(batch) < 50:
                break
            page += 1
        if name not in self._label_ids:
            r = await self._request(
                "POST",
                self._repo("/labels"),
                json={"name": name, "color": f"#{LABEL_COLOR}"},
            )
            self._label_ids[name] = int(r.json()["id"])
        return self._label_ids[name]

    # ── issues ───────────────────────────────────────────────────────────

    async def find_issue(self, label: str) -> Issue | None:
        """The issue carrying `label`, open or closed; None if none does."""
        params: dict[str, Any] = {"labels": label, "state": "all"}
        if self.forge == "forgejo":
            params.update(type="issues", limit=5)
        else:
            params.update(per_page=5)
        r = await self._request("GET", self._repo("/issues"), params=params)
        for data in r.json() or []:
            # GitHub lists pull requests here too.
            if isinstance(data, dict) and "pull_request" not in data:
                return self._issue(data)
        return None

    async def get_issue(self, number: int) -> Issue:
        r = await self._request("GET", self._repo(f"/issues/{number}"))
        return self._issue(r.json())

    async def create_issue(self, title: str, body: str, labels: list[str]) -> Issue:
        label_field: list[Any]
        if self.forge == "forgejo":
            label_field = [await self._forgejo_label_id(n) for n in labels]
        else:
            for n in labels:
                await self._ensure_label_github(n)
            label_field = list(labels)
        r = await self._request(
            "POST",
            self._repo("/issues"),
            json={"title": title, "body": body, "labels": label_field},
        )
        return self._issue(r.json())

    async def comment(self, number: int, body: str) -> None:
        await self._request("POST", self._repo(f"/issues/{number}/comments"), json={"body": body})

    async def reopen(self, number: int) -> None:
        await self._request("PATCH", self._repo(f"/issues/{number}"), json={"state": "open"})

    # ── the panel's test button ──────────────────────────────────────────

    async def check(self) -> list[Check]:
        """Can this token read the repository and write its issues?

        Posts nothing. Writing is probed with an issue that has no title:
        both forges check permission before validating the body, so a
        token that may write gets 422 (missing title) and one that may
        not gets 401/403/404 — and in neither case is anything created.
        """
        checks: list[Check] = []
        try:
            r = await self._request("GET", self._repo())
            data = r.json()
            checks.append(
                Check("read repository", True, str(data.get("full_name") or self.repository))
            )
            if data.get("has_issues") is False:
                checks.append(
                    Check("issues enabled", False, "the repository has issues turned off")
                )
                return checks
        except ForgeError as exc:
            checks.append(Check("read repository", False, str(exc)))
            return checks

        try:
            await self._request("POST", self._repo("/issues"), json={}, expect=(422,))
            checks.append(Check("write issues", True, "token may create issues"))
        except ForgeError as exc:
            if exc.status in (401, 403, 404):
                detail = "token may not create issues here"
            else:
                detail = str(exc)
            checks.append(Check("write issues", False, detail))

        # Opening an issue is something any signed-in account can do on a
        # public repository, but labelling it is not: without label rights
        # the forge drops the fingerprint label silently and every repeat
        # would open a new issue. Same empty-body probe.
        try:
            await self._request("POST", self._repo("/labels"), json={}, expect=(422,))
            checks.append(Check("manage labels", True, "token may label issues"))
        except ForgeError as exc:
            if exc.status in (401, 403, 404):
                detail = "token may not create labels here (needs triage or write access)"
            else:
                detail = str(exc)
            checks.append(Check("manage labels", False, detail))
        return checks

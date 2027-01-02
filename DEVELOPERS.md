# Developing and running shelf

Everything in here is for people working on shelf or running an instance of
it. Using one — the web interface and the `shelf` CLI — is covered in the
[README](./README.md).

## Quick start (local dev)

Requires [pixi](https://pixi.sh) and Docker.

```bash
pixi install
pixi run up                  # everything, in one terminal
```

`up` starts Postgres + Redis + Gotenberg + an object store and waits on their healthchecks, applies migrations, installs the frontend's `node_modules` if they're missing, then runs the backend (`:8000`) and the vite dev server (`:5173`) side by side with prefixed output. Ctrl-C stops both servers; the containers stay up so the next `up` is quick. `pixi run dev-down` stops those when you're done.

Open http://localhost:5173. `up` sets `SHELF_DEV_LOGIN_ENABLED=true` for the backend it launches, so the login page offers a dev-login form — enter any address and you're in, no identity provider required. It's the same thing as `POST /auth/dev-login`, and `/auth/providers` reports whether it's available so the SPA knows to show it. It mints a session for any email presented, so it is off by default, and the API refuses to start with it on unless `SHELF_PUBLIC_BASE_URL` is a localhost URL (`localhost`, `127.0.0.0/8` or `[::1]`). Running `pixi run dev-api` by hand, set it in `backend/.env` (`backend/.env.example` does).

### Dependencies

`pixi.toml` and `pixi.lock` decide every package version — locally, in CI, and
in the container images, which install the locked `prod` (or `gpu`) environment
rather than resolving anything of their own. Packages come from conda-forge
unless they aren't published there; each `[pypi-dependencies]` entry in
`pixi.toml` says which case it is. Neither `pyproject.toml` lists runtime
dependencies: they hold build metadata only, and a `pip install .` of this
repo deliberately installs no dependencies.

To change a dependency: edit `pixi.toml`, run `pixi lock`, commit the lockfile
with it. CI installs with `--locked` and fails on a stale lock, which is the
point — a dependency release cannot reach production without a diff someone
reviewed. It once did: SQLAlchemy 2.1.0 moved greenlet behind an extra, the
images resolved it from PyPI at build time, and every pod died on startup with
CI green on the lockfile's 2.0.49 throughout.

### Object store

Two S3 implementations are wired up as compose profiles and are interchangeable — shelf talks to both through the same presigned-URL path:

```bash
pixi run up --s3 garage      # default — https://garagehq.deuxfleurs.fr
pixi run up --s3 rustfs      # https://github.com/rustfs/rustfs
pixi run up --s3 none        # skip it; metadata works, uploads don't
```

Both publish the S3 API on `:3900` with the same bucket, region and credentials, so `SHELF_S3_*` doesn't change when you switch and the running one is the only difference. `up` stops the other before starting the one you asked for, since they'd otherwise collide on the port. It also puts a permissive CORS rule on the bucket: uploads go from the browser straight to a presigned URL, which is cross-origin, and Garage refuses the preflight until told otherwise. Garage creates its bucket and access key on first boot from `GARAGE_DEFAULT_*`; RustFS starts empty, so `up` creates the bucket itself. RustFS also serves a web console on `:9001`.

The dev credentials are committed in `compose.yaml` on purpose so a fresh checkout needs no setup. They're throwaways — anything exported in your shell wins, so point `SHELF_S3_*` at your own store and `up` leaves it alone.

### Ports

Every port the stack publishes is a common one — `:5173` for vite, `:8000` for the backend, `:5432`, `:6379`, `:3000`, `:3900` for the containers — so any of them may already be taken by another checkout, another project's compose stack, or a service you run anyway. `up` probes each one before it starts anything and moves to the next free number, printing where it landed:

```
    5173 is in use — running the frontend on 5174
    3900 is in use — publishing the S3 API on 3901
==> Open http://localhost:5174 — ...
```

Nothing else needs adjusting when one moves. The SPA reaches the API through vite's proxy, so its calls are same-origin regardless of port, and OIDC redirect URIs come from the backend's own `SHELF_PUBLIC_BASE_URL`. A moved container port is passed to compose and written to `./.env` — which compose reads on its own, so `dev-down`, `dev-logs` and `test-db-up` address the same containers — and the matching `SHELF_DATABASE_URL` / `SHELF_REDIS_URL` / `SHELF_GOTENBERG_URL` / `SHELF_S3_ENDPOINT` is set for the backend and the migrations. Ports one of your own containers already publishes are kept rather than re-picked, so re-running `up` doesn't recreate a working container.

Two things are outside that: `--web-port` / `--api-port` pin the two servers, in which case the port is used as given rather than scanned for; and `pixi run test` reads `backend/.env` directly, so a bumped Postgres needs `SHELF_DATABASE_URL` set there before the suite will connect — `up` says so when it happens.

### One piece at a time

The individual tasks are still there if you'd rather drive one piece at a time:

```bash
pixi run dev-up              # Postgres + Redis + Gotenberg via compose.yaml
pixi run alembic-up          # apply migrations
pixi run dev-api             # backend on http://localhost:8000

# In another terminal, for the SPA:
pixi run frontend-install
pixi run frontend-dev        # http://localhost:5173 (proxies /api and /auth to the backend)
```

### An admin account locally

`pixi run up` sets `SHELF_DEV_LOGIN_ROLE=admin` for the backend it launches, so
accounts made through the dev-login form are admins and the Admin tab is there
to look at. The setting defaults to `user` everywhere else, and deliberately —
dev login mints a session for any address presented, so defaulting it to
`admin` would turn any instance with dev login on into one where anyone who
can reach it is an admin. Set it explicitly in `backend/.env` or the shell to override
what `up` picks.

Like `SHELF_ADMIN_EMAILS` it only ever grants. Env can hand out a role; only the
admin UI or `pixi run grant-admin --revoke` takes one back. A knob that demoted
would quietly strip, at the next sign-in, a role you'd set on purpose.

## Running the tests

The suite needs a live Postgres — the fixtures truncate real tables between tests rather than mocking the database. `test-all` handles that for you:

```bash
pixi run test-all       # starts Postgres, waits for it, migrates, runs pytest
```

It only starts the `postgres` service, waits on its healthcheck rather than sleeping, and is a no-op if the container is already up — so it behaves the same on Windows and Linux, and re-running it in a loop stays quick. `pixi run test` is the bare pytest if you already have a database up and migrated.

`pixi run lint` and `pixi run typecheck` need no services. `pixi run dev-down` stops the stack when you're done.

### Frontend

The SPA has its own suite — vitest and Testing Library on jsdom — which needs
no services at all: components under test talk to a stubbed `fetch`, never a
real API.

```bash
pixi run frontend-test            # once
pixi run frontend-test-watch      # on change
pixi run frontend-test-coverage   # with a v8 coverage report
```

Helpers live in `frontend/src/test/utils.tsx`: `renderWithProviders` wraps a
component in a router and a throwaway QueryClient, `mockFetch` stubs responses
by path prefix, and `makeMe` / `makeMeWithTwoAccounts` build the `/api/me`
shapes. An unstubbed request throws rather than hanging, so a test that reaches
for the network says so.

Full-page navigations go through `frontend/src/lib/navigation.ts` rather than
calling `window.location.assign` inline — partly to keep the "reload, don't
router-navigate" decision documented in one place, partly because jsdom won't
let a test intercept it otherwise.

### CLI

```bash
pixi run cli-test
```

The tests fake the client, so they need no server and no database.

### README screenshots

The screenshots in the README's web-interface section are generated, not
taken by hand. Each one is a *user story* in `scripts/ui_stories.py` — a
function that opens one screen in the state a user would see it — driven by
Playwright against the local dev stack:

```bash
pixi run up                          # in one terminal
pixi run ui-stories                  # in another: every story, into docs/screenshots/
pixi run ui-stories --list
pixi run ui-stories --story reader   # just one; repeatable
pixi run ui-stories --theme light    # <story>-light.png (the app defaults to dark)
```

Before the stories run, the script seeds a demo library through the SPA's own
session endpoints: an admin demo user, a shared Standards space with a viewer
and two editions of one standard, two papers with PDFs, collections, tags, a
highlight and a note. The PDFs are drawn with reportlab at seed time. Every
step looks before it creates, so re-running adds nothing. Seeding waits for the
worker to extract the PDFs' text, which search needs.

It runs in its own pixi environment, `ui` (Python, Playwright, reportlab,
and the CLI for its stories — none of the server), because Playwright's Node driver can't share a solve with
the OCR stack on linux-64. The Chromium it drives is downloaded into
`.pixi/ms-playwright` by `ui-stories-install`, which `ui-stories` depends on
and pixi caches: the first run on a machine downloads it, later runs skip it.

To add a story, write a function decorated with `@story("name", "summary")`
that navigates and waits for the screen to settle, then embed
`docs/screenshots/name.png` where the README describes it. A story that
returns a clip rect (`{"x", "y", "width", "height"}`) is cropped to it.

The CLI has the same, in `scripts/cli_stories.py`:

```bash
pixi run cli-stories                 # every CLI story, into docs/screenshots/cli-*.svg
pixi run cli-stories --story browse
pixi run stories                     # both sets: every figure in the README
```

It seeds the same demo library, mints an API token for the demo user (and
revokes it afterwards), then runs real `shelf` commands and records each one's
output as a terminal-window SVG with rich. `browse` is the terminal UI itself,
driven headless through textual's test pilot and saved with textual's own
screenshot support. A one-command story is a `command_story(...)` call;
anything that needs setup first — like writing the profiles `profiles-push`
pushes — is a `@story` function.

### CI

CI runs these on every pull request, each as its own status check: lint,
typecheck, and the backend suite with the
[old-code check](#migrations); the frontend's typecheck and unit tests; and
a docs check that the `shelf-cli` install commands point at the version the PR
will release (see [Releases](#releases)).

## Configuration

Settings are environment variables under the `SHELF_` prefix, read via pydantic-settings; `backend/.env.example` lists the common ones. The defaults target local development and are not safe to deploy as-is.

```
SHELF_DATABASE_URL=postgresql+asyncpg://shelf:shelf@localhost:5432/shelf
SHELF_REDIS_URL=redis://localhost:6379/0

# Any S3-compatible store. Uploads and downloads are presigned, so file
# bytes go browser <-> store without passing through the API.
SHELF_S3_ENDPOINT=http://localhost:3900
# Set this when the browser cannot reach SHELF_S3_ENDPOINT - the API and the
# browser are on different networks, so the address the server uses to reach
# the bucket is not one a browser can resolve or load. Presigned URLs are
# signed for this host instead; server-side calls keep using SHELF_S3_ENDPOINT.
# Leave unset when both sides share a network, as they do in dev.
SHELF_S3_ENDPOINT_PUBLIC=
SHELF_S3_REGION=us-east-1
SHELF_S3_BUCKET=shelf
SHELF_S3_ACCESS_KEY_ID=
SHELF_S3_SECRET_ACCESS_KEY=

SHELF_GOTENBERG_URL=http://localhost:3000
SHELF_CORS_ORIGINS=["http://localhost:5173"]

# Pages allowed to embed shelf in an iframe, as CSP source expressions. Set,
# HTML responses carry `Content-Security-Policy: frame-ancestors <list>`.
# Unset (the default) sends no framing header. See "Embedding" below.
SHELF_FRAME_ANCESTORS="'self' https://viewer.example.com"

SHELF_SESSION_SECRET_KEY=<openssl rand -hex 32>
SHELF_SESSION_COOKIE_SECURE=true
SHELF_DEV_LOGIN_ENABLED=false
SHELF_PUBLIC_BASE_URL=https://shelf.example.com

# Emails promoted to admin on login. See "Admins" below.
SHELF_ADMIN_EMAILS=["you@example.com"]

# The API checks its dependencies once at startup and refuses to serve if
# one is misconfigured - see "Startup checks" below. Set to false only to
# start the app without them on purpose; dev login and the session secret
# are checked either way.
SHELF_PREFLIGHT_ENABLED=true

# NATS JetStream, for the background workers. Empty disables job publishing;
# the API still records the queued state on the row, so nothing is lost when
# no worker is running — the PDF just never gets its text until something
# re-queues it. `pixi run up` sets this for you.
SHELF_NATS_URL=nats://nats:4222
```

### Startup checks

The API verifies its dependencies once at startup and refuses to serve if
one is misconfigured, so a broken deployment fails at boot with the reason
in its logs rather than reporting itself healthy and failing later in a
browser. It checks that the database is reachable and migrated, that the
bucket exists and the credentials can address it, that the bucket answers
a CORS preflight for `SHELF_PUBLIC_BASE_URL` (uploads go browser-to-store,
so a missing rule breaks them and nothing reaches the server), that the
browser-facing store endpoint is not plaintext when the app is served over
HTTPS, and that every OIDC issuer resolves a discovery document.

Two checks look at configuration alone. They run first, before any
dependency is waited for, and also with `SHELF_PREFLIGHT_ENABLED=false`; no
setting turns them off. Dev login is refused unless `SHELF_PUBLIC_BASE_URL`
is a localhost URL. The built-in development `SHELF_SESSION_SECRET_KEY` is
public, and an empty or blank one is trivially guessed, so anyone could forge
a login with either: both are refused unless `SHELF_PUBLIC_BASE_URL` is a
localhost URL, and there they also need dev login on or
`SHELF_PREFLIGHT_ENABLED=false`.

Failures that look transient - connection refused, timeout, 5xx - are
retried before giving up, so a dependency that is slow to start does not
become a crash loop. Configuration faults are not retried.

`/readyz` re-runs the cheap subset per request and is the readiness probe;
`/health` stays a plain liveness check that never touches a dependency, so
an outage takes an instance out of rotation rather than restarting it.
Its `queue` field reports NATS (`connected`, `idle` before the first
publish, `unreachable`, or `disabled`) without connecting. An unreachable
queue makes `status` read `degraded` but still answers 200: the instance keeps
serving, and the rows record which jobs are due. Those jobs were not sent, and
nothing sends them when the queue is back; see [Background workers](#background-workers).

Set `SHELF_PREFLIGHT_ENABLED=false` to start without the dependency checks
(the two configuration checks still run).

### Embedding

Shelf sends no framing header unless told to, so by default any page can
show it in an iframe. `SHELF_FRAME_ANCESTORS` makes that a decision: set, every
HTML response carries `Content-Security-Policy: frame-ancestors <list>`, and a
browser refuses to render shelf inside any page the list doesn't name.

```
# Shelf itself and one viewer may frame it; nothing else may.
SHELF_FRAME_ANCESTORS="'self' https://viewer.example.com"
# Nobody may.
SHELF_FRAME_ANCESTORS="'none'"
```

Entries are CSP source expressions — `'self'`, `'none'`, a scheme like
`https:`, or a host source such as `https://*.example.com:8443` — space
separated, or as a JSON list like `SHELF_CORS_ORIGINS`. `'self'` is not added
for you. `*` means any site, which is the same as leaving the setting unset.
Anything that isn't a single source expression (a bare `self`, a `;`
or `,`) stops the app at startup rather than shipping a policy that means
something else. Only HTML gets the header: it governs the document being
framed, and shelf's only document is the SPA's `index.html`.

A frame is cross-site whenever the embedding page's registrable domain
differs from shelf's, and then the browser withholds shelf's `SameSite=Lax`
session cookie: the frame shows the sign-in page, and signing in inside a
frame doesn't work with providers that forbid being framed themselves. The
setting decides who may frame shelf, not whether a session reaches the frame.
In the Helm chart the same list is `frameAncestors`.

### Issue reporting

Shelf can post its own failures as issues on a GitHub or Forgejo
repository. It is off until an admin turns it on under **Settings → Issue
reporting**, which sets the forge, the repository (`owner/name`) and, for
Forgejo, the base URL. The token is not a panel setting. It comes from the
API's environment and is never stored in the database or shown back:

```
# A token that can read the repository and write issues and labels:
# fine-grained "Issues: read and write" on GitHub, or write:issue +
# read:repository on Forgejo, from an account with triage/write access.
SHELF_ISSUE_REPORT_TOKEN=...          # ISSUE_REPORT_TOKEN is accepted too
# Forgejo only: the hosts its base URL may name. The URL is set in the
# panel and the token goes wherever it points, so the operator decides
# where that can be. https only. Not needed for GitHub (api.github.com).
SHELF_ISSUE_REPORT_ALLOWED_HOSTS='["git.example.com"]'
# Optional: cap on new issues per rolling hour (default 5), minimum time
# between comments on one issue (default 3600 s).
SHELF_ISSUE_REPORT_MAX_NEW_PER_HOUR=5
SHELF_ISSUE_REPORT_COMMENT_INTERVAL_SECONDS=3600
```

**Test access** checks that the token can read the repository, open issues
and create labels, and posts nothing.

Two kinds of failure are reported: an unhandled exception in a request (a
500), and a worker job given up after its last retry. Every failed attempt
at a job is counted and shown on the issue. An attempt that is retried and
then succeeds opens nothing. Each failure is reduced to a fingerprint built
from its exception type, shelf's frames, the route template or job kind,
and its message with ids, numbers, timestamps, UUIDs, hex and paths blanked
out. The first occurrence of a fingerprint opens an issue labelled
`failure-fp:<hash>`. Later occurrences add a comment with the count, at
most once per interval, and reopen the issue if it was closed. New issues
are capped per hour across all fingerprints. Fingerprints held back by the
cap stay queued.

Reports are scrubbed before they are stored. Tokens, credentials, cookies,
auth headers and the instance's own secrets are removed. SQL parameters
and pydantic `input_value`s are dropped, and no local variables are ever
included. E-mails, quoted values, paths and file names are replaced by
`<kind:hash>`. For a job, the API also checks the report against the job's
document: its file name and metadata (title, authors, ...) are struck
wherever they appear, and so is any run of four or more words that also
occurs in its text (the first two million characters of it). The log records each hash next to the value it stands
for (`failure report <fp>: <hash> stands for ...`), so you can look up what
a public issue refers to. A request failure has no document to check
against. Its message is scrubbed by pattern only, so user text that it
holds unquoted can still get through. Prefer a private repository if that
matters to you.

Reporting never holds up the failing request or job. If failures arrive faster than they can be queued, captures beyond 50 in flight are dropped and the drops are logged. Failures are queued
in the database (`failure_fingerprints`), and a background loop in the API
posts them, one poster per cluster under a Postgres advisory lock,
retrying with backoff. The panel lists recent posts and their errors.
Workers never talk to the tracker. On the SQL backend they write the queue
row themselves; on the HTTP backend (`SHELF_WORKER_BACKEND=api`) they send
it to `POST /api/v1/worker/failures` with their worker token. In both
cases the report is scrubbed in full by the code that writes the row.

Only the API needs the token. In the Helm chart, set
`issueReporting.tokenSecret.name` (and `.key`, default `token`) to a Secret
of its own. The chart mounts it into the API pods only, not the workers or
the migration Job. `issueReporting.allowedHosts` sets the Forgejo allow-list.

## OIDC / SSO

Providers are a JSON list and none is special-cased — Authentik, Keycloak, Entra ID, Google, or anything else OIDC-compliant. Endpoints come from `{issuer}/.well-known/openid-configuration`, and the `issuer` in that document has to be the configured one (a trailing slash doesn't matter): the login client refuses any other, so the API doesn't start with it. Two settings that cause it are Entra ID with a domain name or `common` where the tenant ID belongs, and Authentik with one issuer shared by all applications instead of one per provider.

```
SHELF_OIDC_PROVIDERS='[{"name":"authentik","issuer":"https://authentik.example.com/application/o/shelf/","client_id":"...","client_secret":"..."}]'
```

Register the redirect URI as `{SHELF_PUBLIC_BASE_URL}/auth/callback/{name}`, where `name` is the provider's label in the JSON above — so the example needs `https://shelf.example.com/auth/callback/authentik`. On first login shelf creates the user, the identity record, and a personal space; later logins match on `(idp, subject)`, so a user keeps their library if their email changes.

A first login whose email matches an existing account (one pre-provisioned by an
admin, created by another provider, or by dev login) is linked onto that account
only if the email is trusted: the provider sends `email_verified` as the boolean
`true` or the string `"true"` (any letter case; any other value, or no claim,
means unverified), or the provider is configured with
`trust_email`. Otherwise the sign-in is refused with `409 Conflict`, and nothing
is linked or created. The user can still sign in with the provider already linked
to that account. Without this check, anyone who can enter an unverified address
at a provider could sign in to that address's account.

A first login with an untrusted email that matches no account still creates one,
but with a placeholder address, `<subject>@<provider name>.local`, instead of the
claimed one. Storing an unverified address would let whoever entered it first
keep the account that its real owner is linked onto later, once they sign in
with the address verified. The placeholder is what the account shows, what
`grant-admin` and adding a space member by email have to use, and what
`SHELF_ADMIN_EMAILS` would have to list (it never matches, since the placeholder
is never a trusted claim). So **on a provider that doesn't send `email_verified`,
set `trust_email` if it is safe to do so (see below), or its users get
placeholder addresses.**

### Per-provider tuning

Three optional fields exist for providers that deviate from the common case. Both
default to what a standards-compliant provider expects, so Authentik, Keycloak,
Google and most others need none of them.

| Field | Default | Set it when |
|---|---|---|
| `subject_claim` | `sub` | the provider's `sub` isn't stable for a user across applications |
| `link_prompt` | `select_account` | the provider doesn't implement that `prompt` value |
| `trust_email` | `false` | the provider never sends `email_verified`, but every address it issues is guaranteed to belong to the user |

**`subject_claim`** picks the claim shelf keys identities on. Azure AD / Entra
needs `"oid"`: its `sub` is pairwise — a different value per application
registration — so the same person looks like a different subject to every app,
while `oid` is stable across the tenant.

Changing this on a running instance changes what gets matched in `identities`,
so existing users arrive as a new `(idp, subject)` pair. They're re-linked by
email on next login and keep their library, as long as the address still
matches and is trusted (see `trust_email`).

**`link_prompt`** is the `prompt` sent when adding a second account. The default
`select_account` is standard OIDC and makes the provider show its account
picker; without it, a provider that keeps you signed in silently returns the
same account and linking a second one is impossible. A provider that doesn't
implement it returns `account_selection_required` — shelf reports that with the
fix in the message. Set `"login"` there instead (universally supported; forces
re-authentication so a different account can be entered), or `""` to send no
prompt.

**`trust_email`** treats the provider's `email` claim as verified even without
`email_verified: true`. That claim decides email-based account linking and
`SHELF_ADMIN_EMAILS`, so enable it only for a provider whose users cannot set an
address they don't own, such as a directory that only admins can edit. On a
provider where users can type any address, enabling it lets anyone sign in to
any existing account by entering its address. Without it, an address the
provider doesn't mark as verified is never stored: those users get a
placeholder address instead.

```
# A provider on the defaults needs nothing extra:
SHELF_OIDC_PROVIDERS='[{"name":"authentik","issuer":"https://authentik.example.com/application/o/shelf/","client_id":"...","client_secret":"..."}]'

# Entra wants both:
SHELF_OIDC_PROVIDERS='[{"name":"entra","issuer":"https://login.microsoftonline.com/<tenant>/v2.0","client_id":"...","client_secret":"...","subject_claim":"oid"}]'
```

Several providers can be configured at once; the login page lists each, and the
account switcher sends "switch user" to whichever one the active account signed
in with.

Behind a reverse proxy, uvicorn needs `--proxy-headers --forwarded-allow-ips='*'` so redirect URIs are built as `https://…` and match what the IdP has registered. The Dockerfile already does this.

## Admins

A fresh instance has no admin. Name yourself in `SHELF_ADMIN_EMAILS` and log in;
over OIDC the address has to be trusted (`email_verified: true`, or `trust_email`
on the provider), otherwise the login succeeds without the role. The role is
granted on login and then lives in the database, so removing the
address later doesn't take it away. `pixi run grant-admin <email>` does the same
to an existing user without a restart, and `--revoke` reverses it. The last
remaining admin can't be demoted through the UI, so an instance can't lock
itself out by accident.

Roles are read from the database on every request, so a change takes effect on
the next one rather than whenever the session happens to expire.

Attachments uploaded from now on are stored under `spaces/{space_id}/…`, so a
bucket policy or lifecycle rule can address one space's objects without going
through the database. Existing objects keep their original keys and are not
rewritten; keys are stored per row, so both layouts coexist.

## Storage report

`pixi run storage-report` compares the bucket with the database and reports the
stored files no row names, with their number and size. It changes nothing,
neither in the bucket nor in the database. In a deployment, run it inside the
API's container, which has the settings it needs:

```sh
kubectl exec deploy/<release>-shelf-api -c api -- python -m shelf.scripts.storage_report
```

| Group | Means |
|---|---|
| in use | a row names the object, or it is the `.original` copy of an upload that has a row |
| no row yet, too recent to judge | younger than `--min-age-hours` (default 24, at least 1), or stored since the oldest transaction still open began: its row may be about to be committed |
| no row names these | left over, for example from an upload or a worker job that failed after storing its file |
| the attachment's row names another key | nothing uses the object, but it **may be the only copy of the file** |
| may not be Shelf's | in a space this database doesn't have, an unknown attachment in the old `items/…` layout, or a name Shelf doesn't give; another installation may own them |
| second copies | `<key>.original` beside its upload: identical, not proved identical, or different, in which case it is the only copy of the original |

A second copy counts as identical when both have the same size and the same
MD5-based ETag. Where the ETags prove nothing, `--verify` downloads both files
and compares them. `--keys` lists the keys, and `--json` prints the report as
JSON.

The report can't see unfinished multipart uploads, or old versions in a bucket
that keeps them. And if the database is a clone, or was restored from an older
dump, files stored since then look unused although they aren't.

There is no report, only a message and exit code 1, when the store or the
database can't be read to the end, when the database holds no attachment, or
when its role can't see the transactions of other roles (connect as the API
does).

## Background workers

Jobs go to NATS JetStream and are consumed by `python -m shelf.worker`, running from the same image as the API. Waiting jobs stay in the queue, so a worker being down delays work rather than losing it. Job state also lives on the database row, but a worker only acts on messages: a row whose message is lost or was never sent isn't picked up by itself.

`pixi run up` starts NATS and a worker alongside the API and the SPA, so a local
stack processes uploads end-to-end: upload a PDF (or a Word file, a deck, a
scan), and its text is extracted and searchable a few seconds later. Which consumers run depends on what the machine
has —

| Consumer | Does | Needs |
|---|---|---|
| `extract` | body text + per-page text, quality assessment | pypdf (always available) |
| `outline` | heading detection, generated table of contents | PyMuPDF (always available) |
| `ocr` | Tesseract pass over scanned PDFs | `tesseract` + `gs` on PATH |
| `convert` | renders non-PDF uploads to PDF, then hands them to `extract` | Gotenberg (`SHELF_GOTENBERG_URL`) for office files; images need nothing |

`convert` takes Word (`.docx`, `.doc`, `.odt`, `.rtf`), PowerPoint (`.pptx`,
`.ppt`, `.ppsx`, `.pps`, `.odp`), spreadsheets (`.xlsx`, `.xls`, `.ods`) and
images (`.png`, `.jpg`, `.tiff`, `.bmp`, `.gif`), decided by extension —
`shelf.services.conversion` is the list. Office files go to Gotenberg's
LibreOffice route (the compose stack runs one, as does the Helm chart unless
`gotenberg.enabled=false`); images are wrapped by PyMuPDF in the worker, come out
without text, and so go on to OCR. The upload itself is never changed: the PDF
is stored as a `convert` derivation beside it, which the reader opens, search
indexes, and OCR and outline start from, while **Download** still returns the
`.docx`. A file that won't convert keeps the reason on
`attachment_processing.convert_error`, shown on the attachment; rescanning it
from the admin extraction page tries again. `pixi run backfill-extract` also
queues every convertible upload that has never been converted — run it once
after the first deploy with this worker, since earlier uploads were skipped.

OCR and outline results are stored the same way, as `ocr` and `outline`
derivations; the reader opens the newest outline, else the newest OCR copy, else
the rendering or the upload. **Restore original** in the reader's processing menu
(administrators only) deletes all `ocr` and `outline` derivations of a file, for
everyone, and keeps the `convert` one. It sets both statuses to `cancelled`, so
that the extraction it queues reads the upload's own text again without starting
OCR or the outline, and a run still under way drops its result
(`shelf.services.processing_state`). Asking for either by hand works as before;
an outline run that has read a deleted OCR copy drops its result even then.

Nothing writes to an upload, so there is no second copy of it. Older versions
did rewrite PDFs in place and kept the uploaded bytes at `<storage_key>.original`
(recorded in `attachment_processing.original_preserved_at`). Those objects stay:
restore copies them back, and export, item copies and deletion know about them.

`ocr` is skipped with a note when those binaries are missing, which is the
normal case on Windows and macOS — pixi only installs them on linux-64. Override
with `pixi run up --consumers extract,ocr,outline,convert`, or run without a worker at
all via `pixi run up --no-worker`.

Anything uploaded while no queue was running has a row but no message, so
nothing ever told the worker about it. `pixi run up` re-publishes those on every
start, and `pixi run backfill-extract` does the same by hand. A file whose job is
still waiting in the queue then gets a second one and is processed twice (a
conversion or OCR stores a second copy), so run it when no jobs wait. A PDF stuck at
`extraction_status = 'pending'` with no worker running is exactly this case.

If the NATS server loses its data (storage lost, stream or consumer deleted), the
API and the workers make the stream and the consumers again by themselves and
new jobs run. The jobs that were waiting in the lost stream are not sent again:
their rows stay `queued` (`pending` for extraction).

Workers keep the PDFs they work on in temporary files, not in memory, so they need disk in proportion to the largest file, in the system's temporary directory (`TMPDIR`; in the Helm chart an `emptyDir` on `/tmp`). Measured on colour scans: reading needs the size of the PDF, outline twice that, office conversion the upload and its PDF, and Tesseract OCR about eleven times, most of it OCRmyPDF's working files (1.25 GB for a 113 MB scan of 10 pages, 5 GB for 452 MB of 40). One job of each kind can run at a time. Each job removes its files when it ends, and a starting worker removes those of one that was killed.

- **CPU tier** — text extraction, PDF quality scoring, Tesseract OCR, outline generation (a PyMuPDF font heuristic). Runs anywhere.
- **GPU tier** — olmOCR for documents the CPU tier scores as poor. Built separately from `Dockerfile.gpu` (`pixi run gpu-image-build`) because it pulls a multi-GB Torch/CUDA stack.

A GPU host outside the cluster should use `SHELF_WORKER_BACKEND=api`, which routes database writes through `/api/v1/worker/*` with a scoped token (`pixi run mint-worker-token <label>`) so that host never holds database credentials. Use `sql` only for in-cluster pods on a trusted network.

## The REST API

`/api/v1/*` is what API tokens (minted in Settings → API tokens) and the
`shelf` CLI talk to. It covers a whole import without touching the SPA:

| | |
|---|---|
| `POST /api/v1/items` | create an item with its metadata |
| `PATCH /api/v1/items/{id}` | set type and metadata fields |
| `GET /api/v1/items/{id}` | read one back |
| `PUT /api/v1/items/{id}/revision` | file it as one edition of a standard |
| `POST /api/v1/upload`, `/uploads/register`, `/uploads/{id}/complete` | attach files |
| `GET /api/v1/search`, `/collections` | find things |

`data` is the same opaque JSON the SPA writes, so whatever that item type's
form would capture goes straight in:

```bash
curl -X POST https://shelf.example.com/api/v1/items \
  -H "Authorization: Bearer $SHELF_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"item_type": "standard", "space_slug": "standards", "data": {
        "title": "Guidance on the design of widgets — Part 2: Plated widgets",
        "standardBody": "NX Standards",
        "designation": "NX-ACME 1234",
        "edition": "2015+A2:2020+NA:2020",
        "nationalAnnex": "NA:2020 (Ruritania)",
        "amendments": "AC:2017, A1:2018, A2:2020",
        "issuedOn": "2020-10-01"
      }}'
```

`PATCH` replaces `data` wholesale, matching the SPA's own PATCH. Pass
`"merge": true` to set individual keys and leave the rest standing — the mode a
script enriching existing records wants — where a key set to `null` is removed.

Filing a revision uses the same family lookup the SPA does, matched
case-insensitively on issuing body + designation, so editions loaded by an
importer and editions filed by hand land in one revision history.

A token's space and collection allow-lists apply to every route. A space outside
them answers 404, exactly as if it didn't exist; an item or collection outside the
collection list answers 403. Lists, searches and lookups leave out what the token
can't read. `PUT /items/{id}/collections` replaces only the memberships the token
can see and keeps the others. A new route needs a case in
`backend/tests/test_token_limits.py`, which fails until it has one.

## Deployment

The application image is published to the GitHub Container Registry on each
release tag, as `ghcr.io/krande/shelf:<version>` and `:latest`. It runs the API
and SPA by default, and the CPU worker with `python -m shelf.worker` (which is
how the Helm chart's worker Deployment uses it). It won't start usefully alone:
point it at PostgreSQL (`SHELF_DATABASE_URL`) and an S3-compatible store, and
at NATS (`SHELF_NATS_URL`) for background processing. The GPU worker is a
separate image built from `Dockerfile.gpu` and isn't published by CI.

The image bundles the built SPA and serves it from the same origin as the API, and installs the locked pixi environment, so what CI tested is what runs. A Helm chart is in [`deploy/helm/shelf/`](./deploy/helm/shelf/), with [`deploy/examples/values-example.yaml`](./deploy/examples/values-example.yaml) as a starting point. The chart expects a Kubernetes Secret holding at least `SHELF_DATABASE_URL` and `SHELF_SESSION_SECRET_KEY`.

## Migrations

An upgrade migrates first and replaces the pods afterwards. Until then, and for
as long as a rollout stalls, the previous release runs on the new schema, and
its readiness check accepts that. So:

- **Add now, stop using, remove in a later release.** A new column is nullable
  or has a server default. A column or table is dropped only when the last
  release no longer names it; SQLAlchemy names every generated column of a
  model in its inserts, even one nobody reads.
- **Don't hold one busy table while waiting for another**, and don't wait long:
  queries queue behind a waiting `ALTER TABLE`. Use `run_steps` from
  `shelf.migration_steps`: one transaction per step, a lock timeout of 3 s, a
  2 s pause between attempts, and after 45 s an error that names the busy table.
  The chart's Job makes up to four such runs, about 250 s together, within
  Helm's default timeout of 5 minutes. A migration that uses it does nothing
  else, and every step can be repeated (`IF EXISTS`).
- **Take a database dump before a migration that removes data**, and say in the
  release notes that it is needed.

`pixi run check-old-code` checks the first rule, and CI runs it: it migrates an
empty database with your branch and has the last release's models insert, read,
change and delete rows in every table. It needs Postgres and the git tags; what
it can't catch is listed at the top of `scripts/check_old_code.py`. A deliberate
exception goes into `backend/alembic/old_code_exceptions.toml`, with a reason.

`helm rollback` to the previous release needs no downgrade: the chart's
migration hook doesn't run on a rollback. The old image's own `alembic upgrade
head` fails, because it doesn't know the newer revision; when going back with
`helm upgrade`, set `migrations.enabled=false`.

Waiting to be dropped, once the last release no longer names them:

- `attachments.tsv`, `attachment_pages.tsv`, `notes.tsv` (unused since migration
  0031). Autogenerate proposes this drop for any new revision; leave it out
  until then.

## Releases

PRs use conventional commit titles and a `release-*` label;
[deputy](https://github.com/Krande/deputy) checks both, and merging a labelled
PR cuts the tag that publishes the image. Configuration is in
[`deputy.toml`](./deputy.toml).

The backend, the CLI and the frontend share one version number, bumped by the
release. The `pixi global install shelf-cli … --tag vX.Y.Z` commands in the
README and `cli/README.md` have to name a tag that exists and matches the API a
user is about to talk to, so they're pinned rather than pointed at `main` — and
a pin goes stale the moment the next release lands. Two things keep it current:

- The release rewrites them. `deputy.toml` runs
  `scripts/check_cli_version.py --write` as semantic-release's `build_command`,
  after the version bump and before the release commit, so the commit the new
  tag points at already carries the new tag in its install commands.
- `pixi run check-cli-version` compares every install command against the
  version in `cli/pyproject.toml`, and fails naming the file and line when one
  disagrees. The Docs workflow runs it on every PR, so a hand edit, or a new
  install snippet the rewrite can't find, is caught before merge rather than
  after the tag. A new file with an install command goes in both `DOCS` in the
  script and `assets` in `deputy.toml`.

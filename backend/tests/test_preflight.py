"""Preflight check tests.

Each case pins one misconfiguration that previously reached a user as a
runtime failure - a login 500, a blocked upload - and asserts it is now a
startup error naming the setting. The retry cases pin the other half of
the contract: a dependency that is merely slow must not be treated as
misconfigured.
"""

import asyncio
import time
from typing import Any

import httpx
import pytest
from authlib.integrations.base_client import OAuthError

from shelf import preflight
from shelf.auth.oidc import build_oauth
from shelf.config import OIDCProvider, settings


def _cors_headers(
    origin: str = "https://app.example.com",
    methods: str = "GET, HEAD, PUT, POST, DELETE",
    headers: str = "*",
) -> dict[str, str]:
    return {
        "access-control-allow-origin": origin,
        "access-control-allow-methods": methods,
        "access-control-allow-headers": headers,
    }


def _stub_options(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> None:
    """Answer the CORS preflight without a network call."""

    async def fake_request(self: Any, method: str, url: str, **_: Any) -> httpx.Response:
        return httpx.Response(status, headers=headers or {}, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)


def _stub_get(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: int = 200,
    payload: Any = None,
    text: str | None = None,
) -> None:
    """Answer the OIDC discovery fetch without a network call."""

    async def fake_get(self: Any, url: str, **_: Any) -> httpx.Response:
        req = httpx.Request("GET", url)
        if text is not None:
            return httpx.Response(status, text=text, request=req)
        return httpx.Response(status, json=payload or {}, request=req)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)


# ── browser upload ───────────────────────────────────────────────────────────


async def test_https_page_rejects_plaintext_store_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A presigned URL on an http:// host is blocked by the browser as mixed
    content before the request is sent, so nothing reaches the server."""
    monkeypatch.setattr(settings, "public_base_url", "https://app.example.com")
    monkeypatch.setattr(settings, "s3_endpoint_public", "http://store.internal:3900")

    with pytest.raises(preflight.PreflightError, match="mixed content"):
        await preflight.check_browser_upload()


async def test_missing_cors_rule_is_a_startup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bucket with no rule answers a preflight generically, which the
    browser rejects. That has to fail here, not on the user's upload."""
    monkeypatch.setattr(settings, "public_base_url", "https://app.example.com")
    monkeypatch.setattr(settings, "s3_endpoint_public", "https://store.example.com")
    _stub_options(monkeypatch, headers={"access-control-allow-origin": "*"})

    with pytest.raises(preflight.PreflightError, match="does not allow PUT"):
        await preflight.check_browser_upload()


async def test_cors_rule_omitting_content_type_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The upload sets Content-Type, so a rule that does not allow that
    header fails the preflight even though the origin matches."""
    monkeypatch.setattr(settings, "public_base_url", "https://app.example.com")
    monkeypatch.setattr(settings, "s3_endpoint_public", "https://store.example.com")
    _stub_options(monkeypatch, headers=_cors_headers(headers="x-amz-date"))

    with pytest.raises(preflight.PreflightError, match="content-type"):
        await preflight.check_browser_upload()


async def test_cors_rule_for_another_origin_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "public_base_url", "https://app.example.com")
    monkeypatch.setattr(settings, "s3_endpoint_public", "https://store.example.com")
    _stub_options(monkeypatch, headers=_cors_headers(origin="https://other.example.com"))

    with pytest.raises(preflight.PreflightError, match="CORS origin"):
        await preflight.check_browser_upload()


async def test_correct_cors_rule_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "public_base_url", "https://app.example.com")
    monkeypatch.setattr(settings, "s3_endpoint_public", "https://store.example.com")
    _stub_options(monkeypatch, headers=_cors_headers())

    assert "accepts PUT" in await preflight.check_browser_upload()


async def test_browser_check_falls_back_to_the_server_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no public endpoint set, the browser check must exercise the
    single endpoint rather than silently skip."""
    monkeypatch.setattr(settings, "public_base_url", "https://app.example.com")
    monkeypatch.setattr(settings, "s3_endpoint_public", "")
    monkeypatch.setattr(settings, "s3_endpoint", "https://store.example.com")
    _stub_options(monkeypatch, headers=_cors_headers())

    assert "store.example.com" in await preflight.check_browser_upload()


# ── OIDC ─────────────────────────────────────────────────────────────────────


def _provider(issuer: str) -> OIDCProvider:
    return OIDCProvider(name="idp", issuer=issuer, client_id="cid", client_secret="secret")


async def test_issuer_without_a_scheme_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare id in the issuer field previously surfaced only as a 500 on
    the login route, from a URL the HTTP client refused to parse."""
    monkeypatch.setattr(
        settings, "oidc_providers", [_provider("11111111-2222-3333-4444-555555555555")]
    )

    with pytest.raises(preflight.PreflightError, match="absolute http"):
        await preflight.check_oidc_providers()


async def test_discovery_document_must_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "oidc_providers", [_provider("https://idp.example.com")])
    _stub_get(monkeypatch, status=404)

    with pytest.raises(preflight.PreflightError, match="returned 404"):
        await preflight.check_oidc_providers()


async def test_discovery_document_must_be_a_discovery_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 200 that is not OIDC metadata - a login page, a proxy error page -
    is just as broken as a 404, and fails later in a stranger way."""
    monkeypatch.setattr(settings, "oidc_providers", [_provider("https://idp.example.com")])
    _stub_get(monkeypatch, payload={"issuer": "https://idp.example.com"})

    with pytest.raises(preflight.PreflightError, match="authorization_endpoint"):
        await preflight.check_oidc_providers()


async def test_valid_provider_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "oidc_providers", [_provider("https://idp.example.com")])
    _stub_get(
        monkeypatch,
        payload={
            "issuer": "https://idp.example.com",
            "authorization_endpoint": "https://idp.example.com/authorize",
        },
    )

    assert "idp" in await preflight.check_oidc_providers()


@pytest.mark.parametrize(
    ("configured", "named", "accepted"),
    [
        ("https://idp.example.com/o/app/", "https://idp.example.com/o/app/", True),
        ("https://idp.example.com/o/app", "https://idp.example.com/o/app/", True),
        ("https://idp.example.com/o/app/", "https://idp.example.com/o/app", True),
        ("https://idp.example.com/o/app/", "https://idp.example.com/", False),
        ("https://idp.example.com/o/app/", None, False),
    ],
)
async def test_the_document_must_name_the_configured_issuer(
    monkeypatch: pytest.MonkeyPatch, configured: str, named: str | None, accepted: bool
) -> None:
    """The login client refuses a document that names another issuer, so the
    startup check has to give the same answer as the client."""
    provider = _provider(configured)
    monkeypatch.setattr(settings, "oidc_providers", [provider])
    metadata = {"authorization_endpoint": "https://idp.example.com/authorize"}
    if named is not None:
        metadata["issuer"] = named
    _stub_get(monkeypatch, payload=metadata)

    client = build_oauth([provider]).create_client("idp")
    client.client_kwargs["transport"] = httpx.MockTransport(
        lambda _: httpx.Response(200, json=metadata)
    )

    if accepted:
        assert "idp" in await preflight.check_oidc_providers()
        await client.load_server_metadata()
    else:
        with pytest.raises(preflight.PreflightError, match="names the issuer"):
            await preflight.check_oidc_providers()
        with pytest.raises(OAuthError, match="mismatching_issuer"):
            await client.load_server_metadata()


async def test_no_providers_is_not_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "oidc_providers", [])
    assert await preflight.check_oidc_providers() == "none configured"


# ── session secret ───────────────────────────────────────────────────────────


async def test_dev_session_secret_rejected_outside_dev(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "dev_login_enabled", False)
    monkeypatch.setattr(settings, "public_base_url", "http://localhost:8000")
    monkeypatch.setattr(settings, "session_secret_key", preflight.DEV_SESSION_SECRET)

    with pytest.raises(preflight.PreflightError, match="development value"):
        await preflight.check_session_secret()


async def test_dev_session_secret_allowed_on_local_dev_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "dev_login_enabled", True)
    monkeypatch.setattr(settings, "public_base_url", "http://localhost:8000")
    monkeypatch.setattr(settings, "session_secret_key", preflight.DEV_SESSION_SECRET)

    assert "local dev" in await preflight.check_session_secret()


async def test_dev_session_secret_rejected_on_public_host_with_dev_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dev login being on must not wave the built-in secret through."""
    monkeypatch.setattr(settings, "dev_login_enabled", True)
    monkeypatch.setattr(settings, "public_base_url", "https://app.example.com")
    monkeypatch.setattr(settings, "session_secret_key", preflight.DEV_SESSION_SECRET)

    with pytest.raises(preflight.PreflightError, match="development value"):
        await preflight.check_session_secret()


async def test_generated_session_secret_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "dev_login_enabled", False)
    monkeypatch.setattr(settings, "public_base_url", "https://app.example.com")
    monkeypatch.setattr(settings, "session_secret_key", "0" * 64)

    assert await preflight.check_session_secret() == "set"


# ── dev login ────────────────────────────────────────────────────────────────


def test_dev_login_is_off_by_default() -> None:
    from shelf.config import Settings

    assert Settings.model_fields["dev_login_enabled"].default is False


async def test_dev_login_off_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "dev_login_enabled", False)
    monkeypatch.setattr(settings, "public_base_url", "https://app.example.com")

    assert await preflight.check_dev_login() == "disabled"


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8000",
        "http://LOCALHOST:5173/",
        "http://127.0.0.1:8000",
        "http://127.0.0.2",
        "http://[::1]:8000",
    ],
)
async def test_dev_login_allowed_on_localhost(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setattr(settings, "dev_login_enabled", True)
    monkeypatch.setattr(settings, "public_base_url", url)

    assert "enabled" in await preflight.check_dev_login()


@pytest.mark.parametrize(
    "url",
    [
        "https://app.example.com",
        "http://10.0.0.5:8000",
        "http://0.0.0.0:8000",
        "http://localhost.example.com",
        "http://127.0.0.1.example.com",
        "",
        "localhost:8000",
    ],
)
async def test_dev_login_refused_on_public_host(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setattr(settings, "dev_login_enabled", True)
    monkeypatch.setattr(settings, "public_base_url", url)

    with pytest.raises(preflight.PreflightError, match="SHELF_DEV_LOGIN_ENABLED"):
        await preflight.check_dev_login()


async def test_dev_login_refusal_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused setting fails at once; a restart cannot fix it."""
    monkeypatch.setattr(settings, "dev_login_enabled", True)
    monkeypatch.setattr(settings, "public_base_url", "https://app.example.com")
    monkeypatch.setattr(settings, "preflight_retries", 5)
    monkeypatch.setattr(settings, "preflight_retry_delay_seconds", 60)

    with pytest.raises(preflight.PreflightError, match="dev_login_enabled"):
        await preflight._retrying("dev-login", preflight.check_dev_login)


async def test_dev_login_checked_before_dependencies() -> None:
    assert preflight.STARTUP_CHECKS[0] == ("dev-login", preflight.check_dev_login)


async def test_dev_login_refused_even_with_preflight_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skipping the dependency checks must not unlock dev login."""
    from shelf.main import app

    monkeypatch.setattr(settings, "preflight_enabled", False)
    monkeypatch.setattr(settings, "dev_login_enabled", True)
    monkeypatch.setattr(settings, "public_base_url", "https://app.example.com")

    with pytest.raises(preflight.PreflightError, match="dev_login_enabled"):
        async with app.router.lifespan_context(app):
            pass


# ── configuration checks at startup ──────────────────────────────────────────

LOCAL = "http://localhost:8000"
PUBLIC = "https://app.example.com"
BUILT_IN = preflight.DEV_SESSION_SECRET
EMPTY = ""
BLANK = " "
OWN = "0" * 64

STARTS = None
DEV_LOGIN_REFUSED = "SHELF_DEV_LOGIN_ENABLED"
SECRET_REFUSED = "SHELF_SESSION_SECRET_KEY"


@pytest.mark.parametrize(
    ("checks_on", "dev_login", "url", "secret", "expected"),
    [
        (True, True, LOCAL, BUILT_IN, STARTS),
        (True, True, LOCAL, EMPTY, STARTS),
        (True, True, LOCAL, BLANK, STARTS),
        (True, True, LOCAL, OWN, STARTS),
        (True, True, PUBLIC, BUILT_IN, DEV_LOGIN_REFUSED),
        (True, True, PUBLIC, EMPTY, DEV_LOGIN_REFUSED),
        (True, True, PUBLIC, BLANK, DEV_LOGIN_REFUSED),
        (True, True, PUBLIC, OWN, DEV_LOGIN_REFUSED),
        (True, False, LOCAL, BUILT_IN, SECRET_REFUSED),
        (True, False, LOCAL, EMPTY, SECRET_REFUSED),
        (True, False, LOCAL, BLANK, SECRET_REFUSED),
        (True, False, LOCAL, OWN, STARTS),
        (True, False, PUBLIC, BUILT_IN, SECRET_REFUSED),
        (True, False, PUBLIC, EMPTY, SECRET_REFUSED),
        (True, False, PUBLIC, BLANK, SECRET_REFUSED),
        (True, False, PUBLIC, OWN, STARTS),
        (False, True, LOCAL, BUILT_IN, STARTS),
        (False, True, LOCAL, EMPTY, STARTS),
        (False, True, LOCAL, BLANK, STARTS),
        (False, True, LOCAL, OWN, STARTS),
        (False, True, PUBLIC, BUILT_IN, DEV_LOGIN_REFUSED),
        (False, True, PUBLIC, EMPTY, DEV_LOGIN_REFUSED),
        (False, True, PUBLIC, BLANK, DEV_LOGIN_REFUSED),
        (False, True, PUBLIC, OWN, DEV_LOGIN_REFUSED),
        (False, False, LOCAL, BUILT_IN, STARTS),
        (False, False, LOCAL, EMPTY, STARTS),
        (False, False, LOCAL, BLANK, STARTS),
        (False, False, LOCAL, OWN, STARTS),
        (False, False, PUBLIC, BUILT_IN, SECRET_REFUSED),
        (False, False, PUBLIC, EMPTY, SECRET_REFUSED),
        (False, False, PUBLIC, BLANK, SECRET_REFUSED),
        (False, False, PUBLIC, OWN, STARTS),
    ],
)
async def test_startup_with_each_security_setting(
    monkeypatch: pytest.MonkeyPatch,
    checks_on: bool,
    dev_login: bool,
    url: str,
    secret: str,
    expected: str | None,
) -> None:
    """Start the app through its lifespan. Only the dependency checks are
    stubbed; a refusal must come before any of them is waited for."""
    from shelf.main import app
    from shelf.services import issue_reporting

    dependencies = ("database", "object-store", "browser-upload", "oidc")
    reached: list[str] = []

    def stub(name: str) -> preflight.Check:
        async def check() -> str:
            reached.append(name)
            return "stubbed"

        return check

    async def no_posts() -> None:
        pass

    monkeypatch.setattr(
        preflight,
        "STARTUP_CHECKS",
        tuple(
            (name, stub(name) if name in dependencies else check)
            for name, check in preflight.STARTUP_CHECKS
        ),
    )
    # Not a check: the background poster would read the database.
    monkeypatch.setattr(
        issue_reporting,
        "start_poster",
        lambda: (asyncio.Event(), asyncio.create_task(no_posts())),
    )
    monkeypatch.setattr(settings, "preflight_enabled", checks_on)
    monkeypatch.setattr(settings, "dev_login_enabled", dev_login)
    monkeypatch.setattr(settings, "public_base_url", url)
    monkeypatch.setattr(settings, "session_secret_key", secret)

    if expected is None:
        async with app.router.lifespan_context(app):
            pass
        assert reached == (list(dependencies) if checks_on else [])
    else:
        with pytest.raises(preflight.PreflightError, match=expected) as err:
            async with app.router.lifespan_context(app):
                pass
        # An empty or blank value is in any message, so only these can leak.
        if secret in (BUILT_IN, OWN):
            assert secret not in str(err.value)
        assert reached == []


# ── retry policy ─────────────────────────────────────────────────────────────


async def test_transient_failure_is_retried_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store that is slow to come up must not be read as misconfigured."""
    monkeypatch.setattr(settings, "preflight_retries", 3)
    monkeypatch.setattr(settings, "preflight_retry_delay_seconds", 0)
    calls = {"n": 0}

    async def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectError("connection refused")
        return "up"

    assert (await preflight._retrying("dep", flaky)).detail == "up"
    assert calls["n"] == 3


async def test_transient_failure_gives_up_eventually(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "preflight_retries", 2)
    monkeypatch.setattr(settings, "preflight_retry_delay_seconds", 0)

    async def down() -> str:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(preflight.PreflightError, match="after 2 attempts"):
        await preflight._retrying("dep", down)


async def test_configuration_failure_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retrying a 403 or a missing bucket just delays the same error, so a
    non-transient fault must fail on the first attempt."""
    monkeypatch.setattr(settings, "preflight_retries", 5)
    monkeypatch.setattr(settings, "preflight_retry_delay_seconds", 0)
    calls = {"n": 0}

    async def denied() -> str:
        calls["n"] += 1
        raise PermissionError("access denied")

    with pytest.raises(preflight.PreflightError, match="access denied"):
        await preflight._retrying("dep", denied)
    assert calls["n"] == 1


async def test_preflight_error_passes_through_unretried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "preflight_retries", 5)
    monkeypatch.setattr(settings, "preflight_retry_delay_seconds", 0)
    calls = {"n": 0}

    async def bad_config() -> str:
        calls["n"] += 1
        raise preflight.PreflightError("issuer is not a URL")

    with pytest.raises(preflight.PreflightError, match="issuer is not a URL"):
        await preflight._retrying("dep", bad_config)
    assert calls["n"] == 1


@pytest.mark.parametrize(
    ("exc", "transient"),
    [
        (httpx.ConnectError("refused"), True),
        (TimeoutError(), True),
        (ConnectionRefusedError("refused"), True),
        # An OSError subclass, but a denial - retrying only delays it.
        (PermissionError("denied"), False),
        (ValueError("bad config"), False),
        (preflight.PreflightError("bad config"), False),
    ],
)
def test_transient_classification(exc: BaseException, transient: bool) -> None:
    assert preflight._is_transient(exc) is transient


# ── Schema version ───────────────────────────────────────────────────────────
#
# A deployment that bumps the app's image but not the migration job's comes
# up on the previous schema, and every query touching a new column 500s. The
# checks below read this build's real migration history.


def test_a_schema_at_head_is_current() -> None:
    history = preflight._migration_history()
    assert history is not None, "the migrations beside the package weren't found"
    _known, heads = history
    (head,) = heads
    assert "current" in preflight.schema_verdict(head)


def test_a_schema_behind_the_build_is_refused() -> None:
    history = preflight._migration_history()
    assert history is not None
    known, heads = history
    behind = next(r for r in sorted(known) if r not in heads)
    with pytest.raises(preflight.PreflightError, match="alembic upgrade head") as err:
        preflight.schema_verdict(behind)
    # Names both ends, so the log says what to run and why.
    assert behind in str(err.value)
    assert next(iter(heads)) in str(err.value)


def test_a_schema_ahead_of_the_build_is_served() -> None:
    # What an old pod sees mid-rollout, once the new release has migrated.
    # Refusing it would pull the old pods before the new ones are ready.
    verdict = preflight.schema_verdict("9999_from_a_newer_release")
    assert "newer than this build" in verdict


def test_without_migration_scripts_only_presence_is_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.setattr(preflight, "MIGRATIONS_DIR", tmp_path / "nowhere")
    preflight._migration_history.cache_clear()
    try:
        assert "no migration scripts" in preflight.schema_verdict("0001_initial")
    finally:
        preflight._migration_history.cache_clear()


# ── Readiness timeout ────────────────────────────────────────────────────────


async def test_readiness_times_out_when_database_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung database check must fail readiness promptly with 503 instead of
    stalling /readyz indefinitely."""
    from shelf.main import app

    async def hang() -> str:
        await asyncio.sleep(60)
        return "ok"

    async def ok() -> str:
        return "ok"

    monkeypatch.setattr(preflight, "READINESS_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(
        preflight,
        "READINESS_CHECKS",
        (("database", hang), ("object-store", ok)),
    )

    t0 = time.monotonic()
    with pytest.raises(preflight.PreflightError) as err:
        await asyncio.wait_for(preflight.run_readiness_checks(), timeout=0.5)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert "database" in str(err.value)
    assert "timed out" in str(err.value)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        t0 = time.monotonic()
        resp = await asyncio.wait_for(c.get("/readyz"), timeout=0.5)
        elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "unready"
    assert "database" in body["detail"]
    assert "timed out" in body["detail"]


async def test_readiness_timeout_bounds_all_checks_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The readiness deadline covers all checks together rather than granting a
    separate full timeout to each dependency."""

    async def slow_database() -> str:
        await asyncio.sleep(0.06)
        return "ok"

    async def hung_store() -> str:
        await asyncio.sleep(60)
        return "ok"

    monkeypatch.setattr(preflight, "READINESS_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(
        preflight,
        "READINESS_CHECKS",
        (("database", slow_database), ("object-store", hung_store)),
    )

    t0 = time.monotonic()
    with pytest.raises(preflight.PreflightError) as err:
        await asyncio.wait_for(preflight.run_readiness_checks(), timeout=0.5)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert "object-store" in str(err.value)
    assert "timed out" in str(err.value)

    # Even when every individual check finishes faster than the overall
    # budget, their combined runtime must still hit the shared deadline.
    async def medium_check() -> str:
        await asyncio.sleep(0.12)
        return "ok"

    monkeypatch.setattr(
        preflight,
        "READINESS_CHECKS",
        (("database", medium_check), ("object-store", medium_check)),
    )
    with pytest.raises(preflight.PreflightError) as combined_err:
        await asyncio.wait_for(preflight.run_readiness_checks(timeout=0.2), timeout=0.5)
    assert "object-store" in str(combined_err.value)
    assert "timed out" in str(combined_err.value)


async def test_readiness_preserves_inner_timeout_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TimeoutError raised by a check before the overall deadline expires
    must be reported with the check's own message, not as an overall timeout."""

    async def db_timeout() -> str:
        raise TimeoutError("db connect timeout")

    async def ok() -> str:
        return "ok"

    monkeypatch.setattr(preflight, "READINESS_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(
        preflight,
        "READINESS_CHECKS",
        (("database", db_timeout), ("object-store", ok)),
    )

    with pytest.raises(preflight.PreflightError) as err:
        await preflight.run_readiness_checks()
    message = str(err.value)
    assert "database" in message
    assert "db connect timeout" in message
    assert "timed out after" not in message

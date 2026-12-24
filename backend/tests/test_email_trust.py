"""Email-based account linking and admin bootstrap need a trusted email.

The `email` claim matches a new (idp, subject) onto an existing account
and is what SHELF_ADMIN_EMAILS is checked against. A provider that lets
users enter an address without verifying it would otherwise hand out any
account, admin included, to whoever types its address. An email counts
only when `email_verified` is the boolean `true` or the string "true" in
any letter case, or when the provider is configured with `trust_email`.

An untrusted address is also never stored: a new user created from one
gets the `<sub>@<provider>.local` placeholder, so a later verified sign-in
with that address cannot be linked onto the account of whoever typed it
first.
"""

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from starlette.requests import Request
from starlette.responses import RedirectResponse

from shelf.api import auth as auth_api
from shelf.auth.oidc import email_is_trusted
from shelf.config import OIDCProvider, settings
from shelf.db import session_factory
from shelf.models import ROLE_ADMIN, Identity, User

from .helpers import get_me, login


def _provider(name: str, **over: object) -> OIDCProvider:
    return OIDCProvider(
        name=name,
        issuer=f"https://{name}.example.com/",
        client_id="cid",
        client_secret="secret",
        **over,  # type: ignore[arg-type]
    )


class _FakeClient:
    def __init__(self, claims: dict[str, object]) -> None:
        self.claims = claims

    async def authorize_redirect(
        self, request: Request, redirect_uri: str, **_: object
    ) -> RedirectResponse:
        return RedirectResponse(url=f"{redirect_uri}?code=fake", status_code=302)

    async def authorize_access_token(self, request: Request) -> dict[str, object]:
        return {"userinfo": self.claims}


class _FakeOAuth:
    """Returns whatever claims the test last set, for any provider."""

    def __init__(self) -> None:
        self.claims: dict[str, object] = {}

    def create_client(self, provider: str) -> _FakeClient:
        return _FakeClient(self.claims)


@pytest.fixture
def idp(monkeypatch: pytest.MonkeyPatch) -> _FakeOAuth:
    monkeypatch.setattr(
        settings,
        "oidc_providers",
        [
            _provider("plain"),
            _provider("other"),
            _provider("vouched", trust_email=True),
        ],
    )
    fake = _FakeOAuth()
    monkeypatch.setattr(auth_api, "oauth", fake)
    return fake


async def _callback(
    client: AsyncClient, idp: _FakeOAuth, provider: str, claims: dict[str, object]
) -> httpx.Response:
    idp.claims = claims
    started = await client.get(f"/auth/login/{provider}")
    assert started.status_code in (302, 303), started.text
    return await client.get(f"/auth/callback/{provider}", params={"code": "fake"})


async def _seed_user(email: str) -> User:
    async with session_factory() as db:
        user = User(email=email, display_name="Seeded")
        db.add(user)
        await db.commit()
        await db.refresh(user)
        return user


async def _identities(user_id: object) -> list[Identity]:
    async with session_factory() as db:
        rows = await db.execute(select(Identity).where(Identity.user_id == user_id))
        return list(rows.scalars().all())


async def _user_count() -> int:
    async with session_factory() as db:
        return (await db.execute(select(func.count()).select_from(User))).scalar_one()


# ── What counts as trusted ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("claims", "provider", "expected"),
    [
        ({"email": "a@example.com", "email_verified": True}, "plain", True),
        ({"email": "a@example.com"}, "plain", False),
        ({"email": "a@example.com", "email_verified": False}, "plain", False),
        ({"email": "a@example.com", "email_verified": "true"}, "plain", True),
        ({"email": "a@example.com", "email_verified": "TRUE"}, "plain", True),
        ({"email": "a@example.com", "email_verified": "True"}, "plain", True),
        ({"email": "a@example.com", "email_verified": "false"}, "plain", False),
        ({"email": "a@example.com", "email_verified": "False"}, "plain", False),
        ({"email": "a@example.com", "email_verified": ""}, "plain", False),
        ({"email": "a@example.com", "email_verified": "yes"}, "plain", False),
        ({"email": "a@example.com", "email_verified": "1"}, "plain", False),
        ({"email": "a@example.com", "email_verified": " true"}, "plain", False),
        ({"email": "a@example.com", "email_verified": 1}, "plain", False),
        ({"email": "a@example.com", "email_verified": None}, "plain", False),
        ({"email": "a@example.com", "email_verified": ["true"]}, "plain", False),
        ({"email": "a@example.com"}, "vouched", True),
        # No usable address: the synthesised fallback is never trusted.
        ({"email_verified": True}, "plain", False),
        ({"email": "not-an-address", "email_verified": True}, "plain", False),
        ({"email_verified": True}, "vouched", False),
        ({"email": "a@example.com"}, "not-configured", False),
    ],
)
def test_email_is_trusted(
    idp: _FakeOAuth, claims: dict[str, object], provider: str, expected: bool
) -> None:
    assert email_is_trusted(claims, provider) is expected


def test_trust_email_defaults_off() -> None:
    assert _provider("x").trust_email is False


# ── Linking onto an existing account ─────────────────────────────────────────


async def test_unverified_email_matching_an_account_is_refused(
    client: AsyncClient, idp: _FakeOAuth
) -> None:
    seeded = await _seed_user("owner@example.com")
    before = await _user_count()

    r = await _callback(client, idp, "plain", {"sub": "s-1", "email": "owner@example.com"})

    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert "already exists" in detail
    assert "verif" in detail
    # Must not confirm which address matched.
    assert "owner@example.com" not in detail.lower()
    assert "shelf_session" not in r.cookies
    assert await _identities(seeded.id) == []
    assert await _user_count() == before


@pytest.mark.parametrize("verified", [True, "true", "TRUE"])
async def test_verified_as_boolean_or_string_links(
    client: AsyncClient, idp: _FakeOAuth, verified: object
) -> None:
    seeded = await _seed_user("owner@example.com")
    r = await _callback(
        client,
        idp,
        "plain",
        {"sub": "s-1", "email": "owner@example.com", "email_verified": verified},
    )
    assert r.status_code == 303, r.text
    linked = await _identities(seeded.id)
    assert [(i.idp, i.subject) for i in linked] == [("plain", "s-1")]


@pytest.mark.parametrize("verified", [False, "false", "False", "yes"])
async def test_unverified_values_are_refused(
    client: AsyncClient, idp: _FakeOAuth, verified: object
) -> None:
    seeded = await _seed_user("owner@example.com")
    r = await _callback(
        client,
        idp,
        "plain",
        {"sub": "s-1", "email": "owner@example.com", "email_verified": verified},
    )
    assert r.status_code == 409, r.text
    assert await _identities(seeded.id) == []


async def test_case_differences_do_not_bypass_the_check(
    client: AsyncClient, idp: _FakeOAuth
) -> None:
    seeded = await _seed_user("owner@example.com")
    r = await _callback(client, idp, "plain", {"sub": "s-1", "email": "OWNER@Example.com"})
    assert r.status_code == 409, r.text
    assert await _identities(seeded.id) == []


async def test_verified_email_links_onto_the_account(client: AsyncClient, idp: _FakeOAuth) -> None:
    seeded = await _seed_user("owner@example.com")
    r = await _callback(
        client,
        idp,
        "plain",
        {"sub": "s-1", "email": "owner@example.com", "email_verified": True},
    )
    assert r.status_code == 303, r.text
    assert (await get_me(client))["id"] == str(seeded.id)
    linked = await _identities(seeded.id)
    assert [(i.idp, i.subject) for i in linked] == [("plain", "s-1")]


async def test_trust_email_provider_links_without_the_claim(
    client: AsyncClient, idp: _FakeOAuth
) -> None:
    seeded = await _seed_user("owner@example.com")
    r = await _callback(client, idp, "vouched", {"sub": "v-1", "email": "owner@example.com"})
    assert r.status_code == 303, r.text
    assert (await get_me(client))["id"] == str(seeded.id)
    linked = await _identities(seeded.id)
    assert [(i.idp, i.subject) for i in linked] == [("vouched", "v-1")]


async def test_linked_identity_signs_in_without_the_claim(
    client: AsyncClient, idp: _FakeOAuth
) -> None:
    """Trust only matters for matching by email; a known (idp, subject)
    is the user it was linked to, whatever the claims say today."""
    first = await _callback(
        client,
        idp,
        "plain",
        {"sub": "s-1", "email": "owner@example.com", "email_verified": True},
    )
    assert first.status_code == 303, first.text
    user_id = (await get_me(client))["id"]

    again = await _callback(client, idp, "plain", {"sub": "s-1", "email": "owner@example.com"})
    assert again.status_code == 303, again.text
    assert (await get_me(client))["id"] == user_id


async def test_unverified_email_without_a_clash_creates_a_user(
    client: AsyncClient, idp: _FakeOAuth
) -> None:
    r = await _callback(client, idp, "plain", {"sub": "s-new", "email": "fresh@example.com"})
    assert r.status_code == 303, r.text
    me = await get_me(client)
    # The claimed address is not stored; the display name still uses it.
    assert me["email"] == "s-new@plain.local"
    assert me["display_name"] == "fresh"
    linked = await _identities(me["id"])
    assert [(i.idp, i.subject) for i in linked] == [("plain", "s-new")]


# ── Pre-claiming an address that has no account yet ─────────────────────────


async def test_verified_owner_is_not_linked_onto_a_pre_claimed_account(
    client: AsyncClient, idp: _FakeOAuth
) -> None:
    """Typing someone's address unverified before they ever sign in must
    not leave the typist holding the account they later land in."""
    claimed = await _callback(
        client, idp, "plain", {"sub": "s-first", "email": "owner@example.com"}
    )
    assert claimed.status_code == 303, claimed.text
    first = await get_me(client)
    assert first["email"] == "s-first@plain.local"

    owner = await _callback(
        client,
        idp,
        "other",
        {"sub": "o-owner", "email": "owner@example.com", "email_verified": True},
    )
    assert owner.status_code == 303, owner.text
    me = await get_me(client)
    assert me["id"] != first["id"]
    assert me["email"] == "owner@example.com"

    assert [(i.idp, i.subject) for i in await _identities(first["id"])] == [("plain", "s-first")]
    assert [(i.idp, i.subject) for i in await _identities(me["id"])] == [("other", "o-owner")]


async def test_pre_provisioned_user_links_on_a_verified_sign_in(
    client: AsyncClient, idp: _FakeOAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_emails", ["root@example.com"])
    await login(client, "root@example.com")
    created = await client.post("/api/admin/users", json={"email": "owner@example.com"})
    assert created.status_code == 201, created.text

    r = await _callback(
        client,
        idp,
        "plain",
        {"sub": "s-1", "email": "owner@example.com", "email_verified": True},
    )
    assert r.status_code == 303, r.text
    assert (await get_me(client))["id"] == created.json()["id"]


async def test_taken_placeholder_is_refused_not_linked(
    client: AsyncClient, idp: _FakeOAuth
) -> None:
    """The placeholder can only clash with a row created by hand under
    that address; linking onto it would hand that row over."""
    seeded = await _seed_user("s-z@plain.local")
    before = await _user_count()
    r = await _callback(client, idp, "plain", {"sub": "s-z", "email": "someone@example.com"})
    assert r.status_code == 409, r.text
    assert "someone@example.com" not in r.json()["detail"]
    assert "s-z@plain.local" not in r.json()["detail"]
    assert await _identities(seeded.id) == []
    assert await _user_count() == before


async def test_space_members_cannot_be_added_by_an_unverified_address(
    client: AsyncClient, idp: _FakeOAuth
) -> None:
    """A share addressed to the real owner must not reach whoever typed
    their address; the placeholder still finds the account."""
    r = await _callback(client, idp, "plain", {"sub": "s-u", "email": "owner@example.com"})
    assert r.status_code == 303, r.text

    await login(client, "sharer@example.com")
    slug = (await client.get("/api/me/spaces")).json()[0]["slug"]
    by_claim = await client.post(f"/api/spaces/{slug}/members", json={"email": "owner@example.com"})
    assert by_claim.status_code == 404, by_claim.text
    by_placeholder = await client.post(
        f"/api/spaces/{slug}/members", json={"email": "s-u@plain.local"}
    )
    assert by_placeholder.status_code == 201, by_placeholder.text


# ── Admin bootstrap ──────────────────────────────────────────────────────────


async def test_admin_bootstrap_skipped_for_an_untrusted_email(
    client: AsyncClient, idp: _FakeOAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_emails", ["boss@example.com"])
    r = await _callback(client, idp, "plain", {"sub": "s-b", "email": "boss@example.com"})
    assert r.status_code == 303, r.text
    me = await get_me(client)
    assert me["email"] == "s-b@plain.local"
    assert me["role"] != ROLE_ADMIN


@pytest.mark.parametrize("verified", [True, "true", "True"])
async def test_admin_bootstrap_applied_for_a_verified_email(
    client: AsyncClient,
    idp: _FakeOAuth,
    monkeypatch: pytest.MonkeyPatch,
    verified: object,
) -> None:
    monkeypatch.setattr(settings, "admin_emails", ["boss@example.com"])
    r = await _callback(
        client,
        idp,
        "plain",
        {"sub": "s-b", "email": "boss@example.com", "email_verified": verified},
    )
    assert r.status_code == 303, r.text
    assert (await get_me(client))["role"] == ROLE_ADMIN


async def test_admin_bootstrap_skipped_for_string_false(
    client: AsyncClient, idp: _FakeOAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_emails", ["boss@example.com"])
    r = await _callback(
        client,
        idp,
        "plain",
        {"sub": "s-b", "email": "boss@example.com", "email_verified": "false"},
    )
    assert r.status_code == 303, r.text
    assert (await get_me(client))["role"] != ROLE_ADMIN


async def test_admin_bootstrap_applied_for_a_trust_email_provider(
    client: AsyncClient, idp: _FakeOAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_emails", ["boss@example.com"])
    r = await _callback(client, idp, "vouched", {"sub": "v-b", "email": "boss@example.com"})
    assert r.status_code == 303, r.text
    assert (await get_me(client))["role"] == ROLE_ADMIN


async def test_admin_bootstrap_needs_the_verified_address_to_be_the_accounts(
    client: AsyncClient, idp: _FakeOAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An identity first seen with an unverified listed address must not
    be promoted later just because it now presents some other, verified
    address."""
    monkeypatch.setattr(settings, "admin_emails", ["boss@example.com"])
    first = await _callback(client, idp, "plain", {"sub": "s-x", "email": "boss@example.com"})
    assert first.status_code == 303, first.text

    again = await _callback(
        client,
        idp,
        "plain",
        {"sub": "s-x", "email": "other@example.com", "email_verified": True},
    )
    assert again.status_code == 303, again.text
    assert (await get_me(client))["role"] != ROLE_ADMIN


async def test_dev_login_still_bootstraps_admin(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_emails", ["boss@example.com"])
    await login(client, "boss@example.com")
    assert (await get_me(client))["role"] == ROLE_ADMIN

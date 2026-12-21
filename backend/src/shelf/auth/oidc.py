"""OIDC code-flow plumbing.

Bootstraps an authlib OAuth registry from the configured providers and
provides `upsert_user_from_claims` — the side-effect-only function that
maps an OIDC userinfo payload onto a Shelf User+Identity, creating a
personal Space on first sight. The route handlers stay thin and the
upsert is unit-testable without an OIDC server.
"""

from authlib.integrations.starlette_client import OAuth
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import OIDCProvider, settings
from ..models import Identity, User
from .provisioning import create_user_with_personal_space


def build_oauth(providers: list[OIDCProvider]) -> OAuth:
    """Build an authlib OAuth registry. Separated from the module-level
    singleton so tests can construct a fresh registry per case."""
    oauth = OAuth()
    for p in providers:
        oauth.register(
            name=p.name,
            client_id=p.client_id,
            client_secret=p.client_secret,
            server_metadata_url=f"{p.issuer.rstrip('/')}/.well-known/openid-configuration",
            client_kwargs={"scope": " ".join(p.scopes)},
        )
    return oauth


oauth = build_oauth(settings.oidc_providers)


def provider_names() -> list[str]:
    return [p.name for p in settings.oidc_providers]


def is_known_provider(name: str) -> bool:
    return name in provider_names()


def provider_config(name: str) -> OIDCProvider | None:
    for p in settings.oidc_providers:
        if p.name == name:
            return p
    return None


def claims_to_subject(claims: dict[str, object], provider: str) -> str | None:
    """The stable per-user identifier for this provider.

    Reads whichever claim the provider is configured with — `sub` for
    most, `oid` for Azure AD, where `sub` differs per application
    registration and so isn't stable across apps. Falls back to `sub`
    when the configured claim is absent, which keeps a provider that
    only sometimes emits the richer claim working rather than locking
    those users out.
    """
    config = provider_config(provider)
    claim = config.subject_claim if config is not None else "sub"
    value = claims.get(claim)
    if isinstance(value, str) and value:
        return value
    fallback = claims.get("sub")
    return fallback if isinstance(fallback, str) and fallback else None


class UntrustedEmailConflictError(Exception):
    """A new (idp, subject) claims the email of an existing account, but
    the provider has not verified that address.

    Linking on an unverified address would hand the existing account to
    whoever typed it in at the provider, so the sign-in is refused and
    nothing is written.


    The message names neither address: it goes back to the browser, and
    echoing the address that matched would confirm which one has an
    account here.
    """

    def __init__(self, idp: str) -> None:
        super().__init__(
            f"An account with this email address already exists, and {idp} "
            f"did not confirm that the address is verified. Sign in with the "
            f"provider already linked to that account, or with a provider "
            f"that verifies email addresses."
        )
        self.idp = idp


def _claims_email_verified(value: object) -> bool:
    """Read `email_verified`, which the standard defines as a boolean.

    Some providers send it as the string "true" instead, so that is
    accepted too, in any letter case. Everything else (false, "false",
    a missing claim, numbers, "yes", padded strings) means unverified.
    """
    if value is True:
        return True
    return isinstance(value, str) and value.lower() == "true"


def email_is_trusted(claims: dict[str, object], provider: str) -> bool:
    """Whether the `email` claim may be used to match an existing account.

    True only for a real address in the claims (not the synthesised
    fallback from `claims_to_email`) that the provider either marks as
    verified or is configured to vouch for with `trust_email`.
    """
    email = claims.get("email")
    if not (isinstance(email, str) and "@" in email):
        return False
    if _claims_email_verified(claims.get("email_verified")):
        return True
    config = provider_config(provider)
    return config is not None and config.trust_email


async def upsert_user_from_claims(
    db: AsyncSession,
    *,
    idp: str,
    sub: str,
    email: str,
    display_name: str,
    email_trusted: bool,
) -> User:
    """Map an OIDC identity onto a Shelf User.

    Lookup order:
      1. Exact (idp, sub) match in `identities` → existing user, whatever
         the email claims say now.
      2. Match by email (case-insensitive via CITEXT) → link this idp to
         that user, but only when `email_trusted`. An untrusted match
         raises `UntrustedEmailConflictError` and writes nothing.
      3. Otherwise create a fresh User + personal Space, then link. The
         user stores the claimed email only when `email_trusted`; an
         untrusted one gets the per-(idp, sub) placeholder from
         `fallback_email` instead. Stored, an unverified address would be
         matched by step 2 when its real owner later signs in with it
         verified, and they would be linked onto the account of whoever
         typed it first. If the placeholder itself is already taken (only
         possible if someone created that address by hand), the sign-in
         is refused like an untrusted match rather than linked onto it.

    Email-based linking is what lets a pre-provisioned or dev-login user
    keep their account on first OIDC sign-in, and lets one person use
    several providers without ending up with two User rows.
    """
    identity = (
        await db.execute(
            select(Identity).where(Identity.idp == idp, Identity.subject == sub)
        )
    ).scalar_one_or_none()

    if identity is not None:
        user = await db.get(User, identity.user_id)
        if user is None:
            raise RuntimeError(
                f"Identity {identity.id} references missing user {identity.user_id}"
            )
        return user

    user = (
        await db.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()

    if user is not None and not email_trusted:
        raise UntrustedEmailConflictError(idp)

    if user is None:
        stored_email = email if email_trusted else fallback_email(idp, sub)
        if stored_email != email:
            taken = (
                await db.execute(select(User.id).where(User.email == stored_email))
            ).scalar_one_or_none()
            if taken is not None:
                raise UntrustedEmailConflictError(idp)
        user = await create_user_with_personal_space(
            db, email=stored_email, display_name=display_name
        )

    db.add(Identity(user_id=user.id, idp=idp, subject=sub))
    await db.commit()
    await db.refresh(user)
    return user


def fallback_email(idp: str, sub: str) -> str:
    """The stable placeholder address for an (idp, sub) pair.

    Under the reserved `.local` suffix, so it never belongs to anyone,
    and it never comes from a claim, so no other sign-in can present it.
    """
    return f"{sub}@{idp}.local"


def claims_to_email(claims: dict[str, object], idp: str, sub: str) -> str:
    """Pull an email out of OIDC userinfo claims, with a stable fallback.

    Most providers send `email`. If they don't (rare for OIDC; some
    minimal setups omit it), synthesise a stable per-(idp, sub) string
    so the User row still has a unique value.
    """
    email = claims.get("email")
    if isinstance(email, str) and "@" in email:
        return email
    return fallback_email(idp, sub)


def claims_to_display_name(claims: dict[str, object], email: str) -> str:
    for key in ("name", "preferred_username", "nickname"):
        v = claims.get(key)
        if isinstance(v, str) and v.strip():
            return v
    return email.split("@", 1)[0]

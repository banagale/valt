"""Account identity shared by the API and the dashboard.

Owns email canonicalization, registration (user plus tenant), credential
verification and the active-tenant lookup. Routers keep status codes, HTML,
redirects, form password confirmation and cookies.
"""

from __future__ import annotations

import logging
import re
import secrets

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.models import Tenant, User
from valt.server.schemas import Email
from valt.server.services.passwords import (
    DUMMY_PASSWORD_HASH,
    hash_password_in_thread,
    password_problem,
    verify_password_in_thread,
)
from valt.server.services.tenant import create_tenant

logger = logging.getLogger(__name__)

_EMAIL = TypeAdapter(Email)


class RegistrationError(Exception):
    """Registration refused. The message is safe to show the user."""


class InvalidRegistration(RegistrationError):
    """The email or password does not meet the rules."""


class EmailAlreadyRegistered(RegistrationError):
    """An account with this email (in any letter case) exists."""


def canonical_email(value: str) -> str:
    """Validate an email address and return it lowercased. Raises ValueError."""
    try:
        return _EMAIL.validate_python(value)
    except ValidationError as exc:
        raise ValueError("Enter a valid email address.") from exc


def _slugify(name: str) -> str:
    """Convert a name to a URL-safe slug."""
    slug = name.lower().strip()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = slug.strip("-")
    return slug or "tenant"


async def register_user(db: AsyncSession, email: str, password: str) -> tuple[User, Tenant]:
    """Create a user and their tenant, and commit.

    Applies the same email and password rules to every caller. Raises a
    RegistrationError subclass when the request is refused.
    """
    try:
        email = canonical_email(email)
    except ValueError as exc:
        raise InvalidRegistration(str(exc)) from exc
    problem = password_problem(password)
    if problem is not None:
        raise InvalidRegistration(problem)

    result = await db.execute(select(User.id).where(User.email == email))
    if result.scalar_one_or_none() is not None:
        raise EmailAlreadyRegistered("Email already registered")

    hashed = await hash_password_in_thread(password)
    user = User(email=email, hashed_password=hashed, token_version=0)
    db.add(user)
    await db.flush()  # Get user.id assigned

    local_part = email.split("@")[0]
    # Ensure slug uniqueness by appending random suffix
    slug = f"{_slugify(local_part)}-{secrets.token_hex(4)}"
    tenant = await create_tenant(db, user_id=user.id, name=local_part, slug=slug)

    await db.commit()
    logger.info("Registered user=%s tenant=%s", user.id, tenant.id)
    return user, tenant


async def authenticate(db: AsyncSession, email: str, password: str) -> User | None:
    """Return the user these credentials belong to, or None.

    Runs exactly one bcrypt verification whether or not the email exists
    (against a dummy hash when it does not), so a miss is not faster than a
    wrong password. Does not check is_active; callers report that separately.
    """
    user: User | None = None
    try:
        lookup = canonical_email(email)
    except ValueError:
        lookup = None
    if lookup is not None:
        result = await db.execute(select(User).where(User.email == lookup))
        user = result.scalar_one_or_none()

    hashed = user.hashed_password if user is not None else DUMMY_PASSWORD_HASH
    matched = await verify_password_in_thread(password, hashed)
    return user if matched and user is not None else None


async def active_tenant(db: AsyncSession, user: User) -> Tenant | None:
    """Return the user's active tenant, if any."""
    result = await db.execute(select(Tenant).where(Tenant.owner_id == user.id, Tenant.is_active.is_(True)))
    return result.scalar_one_or_none()

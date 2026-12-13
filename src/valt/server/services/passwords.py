"""Password policy, hashing, and verification shared by the API and dashboard."""

from __future__ import annotations

import secrets

import bcrypt
from starlette.concurrency import run_in_threadpool

# bcrypt only reads the first 72 bytes and bcrypt >= 5 raises ValueError
# beyond that, so the limits are in UTF-8 bytes, not characters.
PASSWORD_MIN_BYTES = 8
PASSWORD_MAX_BYTES = 72


def password_problem(password: str) -> str | None:
    """Return a user-facing message if a NEW password is unacceptable."""
    size = len(password.encode())
    if size < PASSWORD_MIN_BYTES:
        return f"Password must be at least {PASSWORD_MIN_BYTES} characters."
    if size > PASSWORD_MAX_BYTES:
        return f"Password must be at most {PASSWORD_MAX_BYTES} bytes."
    return None


def validate_new_password(password: str) -> str:
    """Pydantic validator for new passwords."""
    problem = password_problem(password)
    if problem is not None:
        raise ValueError(problem)
    return password


BCRYPT_ROUNDS = 12


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode()


def verify_password(password: str, hashed_password: str) -> bool:
    """Check a submitted password. Never raises on oversize input.

    No minimum is applied here: accounts that set a short password before the
    policy existed must still be able to log in.
    """
    raw = password.encode()
    if len(raw) > PASSWORD_MAX_BYTES:
        return False
    return bcrypt.checkpw(raw, hashed_password.encode())


# Verified against when a login names an unknown email, so a miss costs the
# same bcrypt work as a hit and response time does not reveal which emails
# have accounts. Same rounds as real hashes; the password is never known.
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))


async def hash_password_in_thread(password: str) -> str:
    """hash_password off the event loop."""
    return await run_in_threadpool(hash_password, password)


async def verify_password_in_thread(password: str, hashed_password: str) -> bool:
    """verify_password off the event loop."""
    return await run_in_threadpool(verify_password, password, hashed_password)

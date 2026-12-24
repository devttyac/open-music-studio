"""Administrative CLI for Open Music Studio (`bootstrap-admin`, `rotate-mfa-key`)."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys

from sqlalchemy import select

from oms.audit import append_audit_event
from oms.auth import ensure_user_defaults
from oms.config import Settings
from oms.db import create_engine_and_sessionmaker
from oms.models import User, UserMFA, utcnow
from oms.security import hash_password, rotate_totp_ciphertext, validate_password_policy


async def _bootstrap_admin_async(
    *,
    email: str,
    display_name: str,
    password: str,
    settings: Settings,
) -> tuple[str, bool]:
    validate_password_policy(password)
    normalized_email = email.strip().lower()
    if "@" not in normalized_email or "." not in normalized_email.split("@", 1)[-1]:
        raise ValueError("Invalid email address")

    engine, session_factory = create_engine_and_sessionmaker(settings.database_url)
    try:
        async with session_factory() as db:
            existing = (
                await db.execute(select(User).where(User.email == normalized_email))
            ).scalar_one_or_none()
            if existing is not None:
                return existing.id, False

            user = User(
                email=normalized_email,
                display_name=display_name.strip() or "Studio Admin",
                password_hash=hash_password(password),
                role="admin",
                is_active=True,
                mfa_required=True,
                mfa_enrolled_at=None,
            )
            db.add(user)
            await db.flush()
            await ensure_user_defaults(db, user, settings)
            await append_audit_event(
                db,
                action="cli.bootstrap_admin",
                actor_user_id=user.id,
                target_type="user",
                target_id=user.id,
                metadata={"email": user.email, "role": "admin"},
            )
            return user.id, True
    finally:
        await engine.dispose()


async def _rotate_mfa_keys_async(settings: Settings) -> int:
    """Re-encrypt all `user_mfa.totp_secret_enc` rows under the current primary MFA key."""
    engine, session_factory = create_engine_and_sessionmaker(settings.database_url)
    try:
        async with session_factory() as db:
            rows = (await db.execute(select(UserMFA))).scalars().all()
            rotated = 0
            now = utcnow()
            for row in rows:
                row.totp_secret_enc = rotate_totp_ciphertext(
                    row.totp_secret_enc,
                    settings.session_secret,
                    mfa_encryption_key=settings.mfa_encryption_key,
                    mfa_encryption_key_previous=settings.mfa_encryption_key_previous,
                )
                row.updated_at = now
                rotated += 1
            await append_audit_event(
                db,
                action="cli.rotate_mfa_key",
                target_type="user_mfa",
                target_id="all",
                metadata={"rotated_count": rotated, "severity": "high_privilege"},
            )
            return rotated
    finally:
        await engine.dispose()


def _cmd_bootstrap_admin(args: argparse.Namespace) -> int:
    settings = Settings()
    email = (
        args.email
        or os.environ.get("BOOTSTRAP_ADMIN_EMAIL")
        or input("Admin email: ").strip()
    )
    display_name = args.display_name or os.environ.get("BOOTSTRAP_ADMIN_NAME") or "Studio Admin"
    password = os.environ.get("BOOTSTRAP_ADMIN_PASSWORD")
    if not password:
        password = getpass.getpass("Admin password (min 12 chars, upper+lower+digit): ")
        confirm = getpass.getpass("Confirm admin password: ")
        if password != confirm:
            print("Error: passwords do not match", file=sys.stderr)
            return 1

    try:
        user_id, created = asyncio.run(
            _bootstrap_admin_async(
                email=email,
                display_name=display_name,
                password=password,
                settings=settings,
            )
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if created:
        print(
            f"Created admin account id={user_id} email={email.strip().lower()} "
            "(mandatory TOTP MFA enrollment required on first login)."
        )
    else:
        print(f"Admin account already exists id={user_id} email={email.strip().lower()}.")
    return 0


def _cmd_rotate_mfa_key(_args: argparse.Namespace) -> int:
    settings = Settings()
    try:
        rotated = asyncio.run(_rotate_mfa_keys_async(settings))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Rotated TOTP encryption ciphertext for {rotated} user MFA record(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m oms.cli", description="Open Music Studio CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    boot = sub.add_parser("bootstrap-admin", help="Create initial studio admin account")
    boot.add_argument("--email", default=None, help="Admin email (or BOOTSTRAP_ADMIN_EMAIL env)")
    boot.add_argument("--display-name", default=None, help="Display name")
    boot.set_defaults(func=_cmd_bootstrap_admin)

    rot = sub.add_parser("rotate-mfa-key", help="Re-encrypt stored TOTP secrets under current primary MFA key")
    rot.set_defaults(func=_cmd_rotate_mfa_key)

    parsed = parser.parse_args(argv)
    return int(parsed.func(parsed))


if __name__ == "__main__":
    raise SystemExit(main())

"""Admin commands. Run them inside the api container; `make token` wraps the common one.

    python -m app.cli token [EMAIL] [--minutes N]

`token` prints an access token for a user without their password. It signs the token with
SECRET_KEY, which anyone who can run commands in the container already holds.
"""

import argparse
from datetime import timedelta

from sqlmodel import Session, col, func, select

from app.core.config import get_settings
from app.core.db import get_sync_engine, sync_session
from app.core.security import create_token
from app.models import User


class CliError(Exception):
    pass


def find_user(session: Session, email: str | None) -> User:
    """The user with `email`, or the only user if no email is given."""
    if email:
        user = session.exec(select(User).where(User.email == email.lower())).first()
        if user is None:
            raise CliError(f"no user with email {email}")
    else:
        count = session.exec(select(func.count()).select_from(User)).one()
        if count != 1:
            reason = "no users yet; register first" if count == 0 else f"{count} users exist"
            raise CliError(f"{reason}. Pass an email: make token email=you@example.com")
        user = session.exec(select(User).order_by(col(User.created_at))).one()
    if not user.is_active:
        raise CliError(f"user {user.email} is inactive")
    return user


def mint_access_token(
    session: Session, email: str | None = None, minutes: int | None = None
) -> str:
    user = find_user(session, email)
    lifetime = minutes or get_settings().access_token_expire_minutes
    return create_token(user.id, "access", timedelta(minutes=lifetime))


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Admin commands")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_token = sub.add_parser("token", help="Print an access token for a user")
    p_token.add_argument("email", nargs="?", help="Defaults to the only user, if there is one")
    p_token.add_argument(
        "--minutes", type=_positive, help="Lifetime (default ACCESS_TOKEN_EXPIRE_MINUTES)"
    )
    args = parser.parse_args(argv)

    if args.cmd == "token":
        try:
            with sync_session() as session:
                token = mint_access_token(session, args.email, args.minutes)
        except CliError as exc:
            raise SystemExit(f"error: {exc}") from None
        finally:
            get_sync_engine().dispose()  # close pooled connections before exit
        print(token)  # stdout carries only the token, so TOKEN=$(make token) works


if __name__ == "__main__":
    main()

"""Admin commands. Run them inside the api container; `make token` and `make superuser`
wrap them.

    python -m app.cli token [EMAIL] [--minutes N]
    python -m app.cli superuser EMAIL [--remove]
    python -m app.cli api-key EMAIL --name NAME [--scope metrics] [--days N]
    python -m app.cli api-keys [--all]
    python -m app.cli revoke-api-key PREFIX
    python -m app.cli create-user EMAIL [--name NAME] [--superuser]
    python -m app.cli set-password EMAIL
    python -m app.cli delete-user EMAIL --yes
    python -m app.cli seed EMAIL [--days N] [--name NAME]
    python -m app.cli signups [open|invite|closed|setting]

`token` prints an access token for a user without their password. It signs the token with
SECRET_KEY, which anyone who can run commands in the container already holds.

`superuser` grants (or with --remove, takes away) superuser rights. It needs an explicit
email, unlike `token`, so a privilege is never granted by default.

`create-user` adds an account whatever SIGNUPS says (how the first user is made when sign-ups
are closed or by invite). It reads the password from a prompt, or from stdin when piped, so
it never appears in the shell history.

`set-password` gives a user a new password the same way (there's no emailed reset), and ends
all their logins, phone app devices included, as a password change in the GUI does.

`delete-user` deletes an account and everything of theirs, for good (Strava's API Policy
requires it when a user asks), as "Delete account" in Settings does. It needs --yes.

`seed` makes a new account full of made-up activities, gear, measurements and daily totals
(`app.services.seed`), so a development server has something to show. It refuses on
production and an email already registered, and reads the password like `create-user`.
`delete-user` removes it again.

`signups` says who may sign up, or chooses it as Admin's Sign-ups does: open, invite or
closed, or `setting` to go back to the SIGNUPS setting. It applies at once, without a restart.

`api-key` creates a key owned by EMAIL and prints only the key, so KEY=$(make api-key ...)
works. It's never shown again. `api-keys` lists keys (without them); `revoke-api-key` stops
one by the prefix those listings show.
"""

import argparse
import getpass
import sys
from datetime import UTC, datetime, timedelta

from redis import Redis
from sqlmodel import Session, col, delete, func, select, update

from app.core.config import get_settings
from app.core.db import get_sync_engine, sync_session
from app.core.security import create_token, hash_password
from app.models import ApiKey, Device, User
from app.models.api_key import ApiKeyScope
from app.services import apns, seed, users
from app.services.api_keys import ApiKeyError, new_api_key


class CliError(Exception):
    pass


def _by_email(session: Session, email: str) -> User:
    user = session.exec(select(User).where(User.email == email.lower())).first()
    if user is None:
        raise CliError(f"no user with email {email}")
    return user


def find_user(session: Session, email: str | None) -> User:
    """The active user with `email`, or the only user if no email is given."""
    if email:
        user = _by_email(session, email)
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
    return create_token(user.id, "access", timedelta(minutes=lifetime), user.session_epoch)


def set_superuser(session: Session, email: str, enabled: bool) -> str:
    """Grant or remove superuser rights. Returns a line describing the result."""
    user = _by_email(session, email)
    if enabled and not user.is_active:
        raise CliError(f"user {user.email} is inactive")
    if user.is_superuser == enabled:
        return f"{user.email} {'is already' if enabled else 'was not'} a superuser"
    user.is_superuser = enabled
    session.add(user)
    session.commit()
    return f"{user.email} {'is now' if enabled else 'is no longer'} a superuser"


def create_api_key(
    session: Session, email: str, name: str, scopes: list[ApiKeyScope], days: int | None
) -> str:
    """Create a key owned by `email`. Returns the plain key."""
    owner = _by_email(session, email)
    try:
        row, key = new_api_key(owner, name, scopes, days)
    except ApiKeyError as exc:
        raise CliError(str(exc)) from None
    session.add(row)
    session.commit()
    return key


def list_api_keys(session: Session, include_revoked: bool = False) -> str:
    query = (
        select(ApiKey, User.email)
        .join(User, col(User.id) == col(ApiKey.user_id))
        .order_by(col(ApiKey.created_at))
    )
    if not include_revoked:
        query = query.where(col(ApiKey.revoked_at).is_(None))
    now = datetime.now(UTC)

    def describe(key: ApiKey, email: str) -> str:
        if key.revoked_at:
            state = "revoked"
        elif key.expires_at and key.expires_at <= now:
            state = "expired"
        else:
            state = f"expires {key.expires_at:%Y-%m-%d}" if key.expires_at else "active"
        used = "never used"
        if key.last_used_at:
            used = f"last used {key.last_used_at:%Y-%m-%d %H:%M} UTC"
        return "  ".join([key.prefix, key.name, email, ",".join(key.scopes), state, used])

    lines = [describe(key, email) for key, email in session.exec(query)]
    return "\n".join(lines) or "no API keys"


def revoke_api_key(session: Session, prefix: str) -> str:
    key = session.exec(select(ApiKey).where(ApiKey.prefix == prefix)).first()
    if key is None:
        raise CliError(f"no API key with prefix {prefix}")
    if key.revoked_at is not None:
        return f"{prefix} ({key.name}) was already revoked"
    key.revoked_at = datetime.now(UTC)
    session.add(key)
    session.commit()
    return f"{prefix} ({key.name}) is revoked"


def create_user(
    session: Session, email: str, password: str, name: str | None, superuser: bool
) -> str:
    email = email.strip().lower()
    if "@" not in email:
        raise CliError(f"{email} isn't an email address")
    if session.exec(select(User).where(User.email == email)).first():
        raise CliError(f"{email} is already registered")
    if not 8 <= len(password) <= 128:
        raise CliError("the password must be 8 to 128 characters")
    user = User(
        email=email,
        full_name=name,
        hashed_password=hash_password(password),
        is_superuser=superuser,
    )
    session.add(user)
    session.commit()
    return f"created {email}{' (superuser)' if superuser else ''}"


def set_password(session: Session, email: str, password: str) -> str:
    """Give the user a new password and end their logins (as `users.log_out_everywhere`)."""
    user = _by_email(session, email)
    if not 8 <= len(password) <= 128:
        raise CliError("the password must be 8 to 128 characters")
    session.exec(
        update(User)
        .where(col(User.id) == user.id)
        .values(
            hashed_password=hash_password(password),
            session_epoch=col(User.session_epoch) + 1,
        )
    )
    session.exec(delete(Device).where(col(Device.user_id) == user.id))
    session.commit()
    return f"password set for {user.email}; their logins have ended"


def delete_user(session: Session, email: str, confirmed: bool) -> str:
    """Delete the user and everything of theirs (`users.delete_user`)."""
    user = _by_email(session, email)
    email, user_id = user.email, user.id  # read now: the row is gone afterwards
    if not confirmed:
        raise CliError(f"this deletes {email} and all their data for good; add --yes")
    try:
        users.delete_user(session, user_id)
    except users.StravaRevokeError:
        raise CliError(
            "couldn't revoke access at Strava, so nothing was deleted; try again"
        ) from None
    return f"deleted {email} and all their data"


def seed_user(session: Session, email: str, password: str, name: str | None, days: int) -> str:
    """A new account with `days` of made-up data (`app.services.seed`)."""
    try:
        seed.check_allowed(days)  # before the account is made
    except seed.SeedRefusedError as exc:
        raise CliError(str(exc)) from None
    create_user(session, email, password, name or "Made-up Runner", superuser=False)
    user = _by_email(session, email)
    user_id = user.id
    try:
        seeded = seed.seed(session, user, days)
    except Exception:
        # Not an empty account left behind, which a second try would find registered.
        session.rollback()
        users.delete_user(session, user_id)
        raise
    return f"created {user.email} with {seeded.summary()} (made up)"


SIGNUP_CHOICES = (*users.SIGNUP_MODES, "setting")


def signups(session: Session, choice: str | None) -> str:
    """Who may sign up (`users.signups_sync`), after choosing it if `choice` is given."""
    if choice is None:
        mode, chosen = users.signups_sync(session)
    else:
        new: users.SignupMode | None = None
        for candidate in users.SIGNUP_MODES:
            if candidate == choice:
                new = candidate
        if new is None and choice != "setting":
            raise CliError(f"unknown sign-up mode {choice!r}: one of {', '.join(SIGNUP_CHOICES)}")
        mode, chosen = users.set_signups_sync(session, new)
    where = "chosen on Admin or with this command" if chosen else "the SIGNUPS setting"
    return f"sign-ups are {mode} ({where})"


def apns_check(sandbox: bool) -> str:
    """Whether Apple takes the APNS_* settings, without a phone (`apns.check`)."""
    if not get_settings().push_configured:
        raise CliError(
            "APNs isn't set up on this server: set APNS_KEY, APNS_KEY_ID, APNS_TEAM_ID and "
            "APNS_TOPIC (with the compose stack, in .env, then `make up` or "
            "`docker compose up -d`), and check again"
        )
    where = "sandbox (development builds)" if sandbox else "production"
    # The worker's Redis, so the check uses its provider token rather than making another
    # (Apple refuses tokens renewed too often); without it, one of its own.
    redis = Redis.from_url(get_settings().redis_url, socket_timeout=2, socket_connect_timeout=2)
    try:
        with apns.new_client() as client:
            answer = apns.check(client, redis, sandbox=sandbox)
    except apns.ApnsUnavailableError as exc:
        raise CliError(f"couldn't reach APNs {where} ({exc}); try again") from None
    if answer.result is apns.Result.unregistered:
        return f"APNs {where} accepted the key (it answered {answer.reason} to a made-up phone)"
    raise CliError(f"APNs {where} refused: {answer.reason or answer.result.value}")


def read_password() -> str:
    """From stdin when piped (`echo pw | ...`), else a prompt asked twice."""
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\n")
    first = getpass.getpass("Password: ")
    if getpass.getpass("Again: ") != first:
        raise CliError("the passwords don't match")
    return first


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parser() -> argparse.ArgumentParser:
    """The command line (the docs' Commands page is written from it)."""
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Admin commands")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_token = sub.add_parser("token", help="Print an access token for a user")
    p_token.add_argument("email", nargs="?", help="Defaults to the only user, if there is one")
    p_token.add_argument(
        "--minutes", type=_positive, help="Lifetime (default ACCESS_TOKEN_EXPIRE_MINUTES)"
    )
    p_super = sub.add_parser("superuser", help="Grant or remove superuser rights")
    p_super.add_argument("email", help="The user's email")
    p_super.add_argument("--remove", action="store_true", help="Take superuser rights away")
    p_key = sub.add_parser("api-key", help="Create an API key and print it (shown only once)")
    p_key.add_argument("email", help="Owner. Metrics keys need a superuser")
    p_key.add_argument("--name", required=True, help='Label, e.g. "prometheus"')
    p_key.add_argument(
        "--scope",
        action="append",
        type=ApiKeyScope,
        choices=list(ApiKeyScope),
        help="Repeat for several (default: metrics)",
    )
    p_key.add_argument("--days", type=_positive, help="Expire after N days (default: never)")
    p_keys = sub.add_parser("api-keys", help="List API keys (not the keys themselves)")
    p_keys.add_argument("--all", action="store_true", help="Include revoked keys")
    p_revoke = sub.add_parser("revoke-api-key", help="Revoke an API key by its prefix")
    p_revoke.add_argument("prefix", help="The key's prefix, from api-keys")
    p_create = sub.add_parser("create-user", help="Add an account (ignores SIGNUPS)")
    p_create.add_argument("email", help="Their email, which they log in with")
    p_create.add_argument("--name", help="Full name")
    p_create.add_argument("--superuser", action="store_true", help="Make them a superuser")
    p_password = sub.add_parser(
        "set-password", help="Give a user a new password and end their logins"
    )
    p_password.add_argument("email", help="The user's email")
    p_delete = sub.add_parser(
        "delete-user", help="Delete an account and everything of theirs, for good"
    )
    p_delete.add_argument("email", help="The user's email")
    p_delete.add_argument("--yes", action="store_true", help="Required: yes, delete it")
    p_seed = sub.add_parser(
        "seed", help="Make a new account full of made-up data (not on production)"
    )
    p_seed.add_argument("email", help="The new account's email (refused if registered)")
    p_seed.add_argument(
        "--days",
        type=_positive,
        default=seed.DAYS,
        help=f"How many days up to today (default {seed.DAYS}, at most {seed.MAX_DAYS})",
    )
    p_seed.add_argument("--name", help='Full name (default "Made-up Runner")')
    p_signups = sub.add_parser(
        "signups", help="Show who may sign up, or choose it (applies at once, no restart)"
    )
    p_signups.add_argument(
        "mode",
        nargs="?",
        choices=SIGNUP_CHOICES,
        help="open (anyone), invite (with a code from Admin), closed (nobody), or setting (back "
        "to the SIGNUPS setting); left out, it only shows",
    )
    p_apns = sub.add_parser(
        "apns-check", help="Check Apple takes the APNS_* settings (no phone needed)"
    )
    p_apns.add_argument(
        "--sandbox", action="store_true", help="Ask APNs's sandbox (development builds)"
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    args = parser().parse_args(argv)
    if args.cmd == "apns-check":  # no database needed
        try:
            print(apns_check(args.sandbox))
        except CliError as exc:
            raise SystemExit(f"error: {exc}") from None
        return

    try:
        with sync_session() as session:
            if args.cmd == "token":
                # stdout carries only the token, so TOKEN=$(make token) works
                output = mint_access_token(session, args.email, args.minutes)
            elif args.cmd == "superuser":
                output = set_superuser(session, args.email, enabled=not args.remove)
            elif args.cmd == "api-key":
                scopes = args.scope or [ApiKeyScope.metrics]
                output = create_api_key(session, args.email, args.name, scopes, args.days)
            elif args.cmd == "api-keys":
                output = list_api_keys(session, include_revoked=args.all)
            elif args.cmd == "create-user":
                password = read_password()
                output = create_user(session, args.email, password, args.name, args.superuser)
            elif args.cmd == "delete-user":
                output = delete_user(session, args.email, args.yes)
            elif args.cmd == "seed":
                seed.check_allowed(args.days)  # before asking for a password
                if session.exec(select(User).where(User.email == args.email.lower())).first():
                    raise CliError(f"{args.email} is already registered")
                output = seed_user(session, args.email, read_password(), args.name, args.days)
            elif args.cmd == "signups":
                output = signups(session, args.mode)
            elif args.cmd == "set-password":
                output = set_password(session, args.email, read_password())
            else:
                output = revoke_api_key(session, args.prefix)
    except (CliError, seed.SeedRefusedError) as exc:
        raise SystemExit(f"error: {exc}") from None
    finally:
        get_sync_engine().dispose()  # close pooled connections before exit
    print(output)


if __name__ == "__main__":
    main()

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt
from cryptography.fernet import Fernet
from pwdlib import PasswordHash

from app.core.config import get_settings

# web_session: the web GUI's login cookie (see app/web/session.py).
TokenType = Literal["access", "refresh", "strava_state", "web_session"]

password_hash = PasswordHash.recommended()  # argon2id


def hash_password(password: str) -> str:
    return password_hash.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    return password_hash.verify(password, hashed)


def create_token(
    subject: str | uuid.UUID, token_type: TokenType, expires_in: timedelta, epoch: int = 0
) -> str:
    """A signed token. `epoch` is the user's session_epoch: bumping it ("log out
    everywhere") invalidates every token issued before (see TokenClaims)."""
    settings = get_settings()
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": str(subject),
        "type": token_type,
        "iat": now,
        "exp": now + expires_in,
        "jti": uuid.uuid4().hex,
        "ep": epoch,
    }
    return jwt.encode(
        payload, settings.secret_key.get_secret_value(), algorithm=settings.jwt_algorithm
    )


def create_access_token(user_id: uuid.UUID, epoch: int = 0) -> str:
    minutes = get_settings().access_token_expire_minutes
    return create_token(user_id, "access", timedelta(minutes=minutes), epoch)


def create_refresh_token(user_id: uuid.UUID, epoch: int = 0) -> str:
    days = get_settings().refresh_token_expire_days
    return create_token(user_id, "refresh", timedelta(days=days), epoch)


class InvalidTokenError(Exception):
    pass


@dataclass(frozen=True)
class TokenClaims:
    user_id: uuid.UUID
    # The user's session_epoch when the token was issued. Only tokens whose epoch matches
    # the user's current one are accepted. Tokens from before epochs existed count as 0.
    epoch: int

    def current_for(self, session_epoch: int) -> bool:
        return self.epoch == session_epoch


def decode_token(token: str, expected_type: TokenType) -> uuid.UUID:
    """Validate signature, expiry and token type. Returns the subject (user id)."""
    return decode_claims(token, expected_type).user_id


def decode_claims(token: str, expected_type: TokenType) -> TokenClaims:
    """Like decode_token, with the epoch too. Login tokens must be checked against the
    user's session_epoch; decode_token is for tokens that don't log anyone in."""
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.secret_key.get_secret_value(),
            algorithms=[settings.jwt_algorithm],
            options={"require": ["exp", "sub", "type"]},
        )
        if payload["type"] != expected_type:
            raise InvalidTokenError("wrong token type")
        epoch = payload.get("ep", 0)
        if not isinstance(epoch, int):
            raise InvalidTokenError("bad epoch")
        return TokenClaims(uuid.UUID(payload["sub"]), epoch)
    except (jwt.PyJWTError, ValueError) as exc:
        raise InvalidTokenError(str(exc)) from exc


def _fernet() -> Fernet:
    return Fernet(get_settings().token_encryption_key.get_secret_value().encode())


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(value: str) -> str:
    return _fernet().decrypt(value.encode()).decode()

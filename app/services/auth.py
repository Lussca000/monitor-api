import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt
import jwt
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import RefreshToken, User
from app.schemas.auth import UserCreate


logger = logging.getLogger(__name__)

# bcrypt only uses the first 72 bytes of a password, and bcrypt>=5 raises
# ValueError for longer input instead of silently truncating it.
BCRYPT_MAX_PASSWORD_BYTES = 72


def hash_password(password: str) -> str:
    """Hash a password with bcrypt (random salt, library default cost).

    Callers must validate the length first (UserCreate does); passwords longer
    than BCRYPT_MAX_PASSWORD_BYTES raise ValueError.
    """
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("ascii")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its bcrypt hash.

    Returns False (never raises) for passwords bcrypt cannot handle or for a
    malformed stored hash, so a login attempt can never become a 500.
    """
    password_bytes = plain_password.encode("utf-8")
    if len(password_bytes) > BCRYPT_MAX_PASSWORD_BYTES:
        return False
    try:
        return bcrypt.checkpw(password_bytes, hashed_password.encode("ascii"))
    except ValueError:
        return False


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Create a JWT access token (type: access)."""
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.access_token_expire_minutes)
    )
    to_encode.update({"exp": expire, "type": "access"})
    return jwt.encode(to_encode, settings.secret_key, algorithm=settings.algorithm)


def create_refresh_token(db: Session, user_id: int) -> str:
    """Create a JWT refresh token (type: refresh, long-lived) and register it.

    The token carries a unique 'jti' claim that is stored in refresh_tokens.
    Only registered, non-revoked tokens are accepted by rotate_refresh_token.
    The caller is responsible for committing the session.
    """
    jti = uuid.uuid4().hex
    expire = datetime.now(timezone.utc) + timedelta(days=settings.refresh_token_expire_days)
    db.add(RefreshToken(jti=jti, user_id=user_id, expires_at=expire))
    to_encode = {"sub": str(user_id), "jti": jti, "exp": expire, "type": "refresh"}
    return jwt.encode(to_encode, settings.secret_key, algorithm=settings.algorithm)


def revoke_all_refresh_tokens(db: Session, user_id: int) -> None:
    """Revoke every active refresh token of a user. The caller commits."""
    db.query(RefreshToken).filter(
        RefreshToken.user_id == user_id,
        RefreshToken.revoked_at.is_(None),
    ).update({RefreshToken.revoked_at: datetime.now(timezone.utc)}, synchronize_session=False)


def rotate_refresh_token(db: Session, token: str) -> Optional[tuple[User, str]]:
    """Validate a refresh token, revoke it and issue a new one.

    Returns (user, new_refresh_token) or None when the token must be rejected:
    invalid signature, expired, wrong type, unknown jti, already revoked,
    or user missing/inactive.

    If an already revoked token is presented, it was either stolen or replayed,
    so all active refresh tokens of that user are revoked as well.
    """
    payload = verify_token(token, expected_type="refresh")
    if not payload:
        return None

    jti = payload.get("jti")
    sub = payload.get("sub")
    if not jti or not sub:
        return None

    stored = db.query(RefreshToken).filter(RefreshToken.jti == jti).first()
    if stored is None or str(stored.user_id) != sub:
        return None

    if stored.revoked_at is not None:
        revoke_all_refresh_tokens(db, stored.user_id)
        db.commit()
        logger.warning(
            "Revoked refresh token reused; all user sessions revoked",
            extra={"event": "refresh_token_reuse", "user_id": stored.user_id},
        )
        return None

    # Conditional update so two concurrent calls with the same token
    # cannot both succeed.
    revoked_rows = (
        db.query(RefreshToken)
        .filter(RefreshToken.id == stored.id, RefreshToken.revoked_at.is_(None))
        .update({RefreshToken.revoked_at: datetime.now(timezone.utc)}, synchronize_session=False)
    )
    if revoked_rows != 1:
        db.rollback()
        replayed = db.query(RefreshToken).filter(RefreshToken.jti == jti).first()
        if replayed is not None:
            revoke_all_refresh_tokens(db, replayed.user_id)
            db.commit()
            logger.warning(
                "Concurrent refresh token replay; all user sessions revoked",
                extra={"event": "refresh_token_reuse", "user_id": replayed.user_id},
            )
        return None

    user = db.query(User).filter(User.id == stored.user_id, User.is_active).first()
    if user is None:
        db.commit()
        return None

    new_token = create_refresh_token(db, user.id)
    db.commit()
    return user, new_token


def verify_token(token: str, expected_type: str = "access") -> Optional[dict]:
    """
    Verify a JWT token and return its payload.

    Rejects tokens whose 'type' claim does not match expected_type,
    preventing refresh tokens from being used as access tokens and vice versa.
    """
    try:
        payload = jwt.decode(
            token, settings.secret_key, algorithms=[settings.algorithm]
        )
        if payload.get("type") != expected_type:
            return None
        return payload
    except jwt.InvalidTokenError:
        return None


def create_user(db: Session, user_data: UserCreate) -> User:
    """
    Create a new user with hashed password.
    
    Args:
        db: Database session
        user_data: User creation data
    
    Returns:
        Created user
    
    Raises:
        ValueError: If username already exists
    """
    # Check if username already exists
    existing_user = db.query(User).filter(User.username == user_data.username).first()
    if existing_user:
        raise ValueError(f"Username '{user_data.username}' already exists")
    
    # Create new user with hashed password
    hashed_pwd = hash_password(user_data.password)
    user = User(username=user_data.username, hashed_password=hashed_pwd)
    
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError(f"Username '{user_data.username}' already exists") from exc
    db.refresh(user)
    return user


def get_user_by_username(db: Session, username: str) -> Optional[User]:
    """Get user by username."""
    return db.query(User).filter(User.username == username).first()


def authenticate_user(db: Session, username: str, password: str) -> Optional[User]:
    """
    Authenticate a user by username and password.
    
    Args:
        db: Database session
        username: Username
        password: Plain text password
    
    Returns:
        User if authenticated, None otherwise
    """
    user = get_user_by_username(db, username)
    if not user:
        return None
    
    if not verify_password(password, user.hashed_password):
        return None
    
    if not user.is_active:
        return None
    
    return user

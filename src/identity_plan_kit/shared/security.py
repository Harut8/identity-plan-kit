"""Security utilities for token generation and verification."""

import base64
import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any

import bcrypt
import jwt
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from identity_plan_kit.shared.logging import get_logger

logger = get_logger(__name__)

# bcrypt reads only the first 72 bytes of a password. passlib (used before 1.3.0)
# truncated silently; bcrypt>=5 raises instead. New passwords longer than this are
# rejected (hash_password); verify_password still truncates so hashes stored by
# earlier releases from longer passwords stay verifiable.
BCRYPT_MAX_PASSWORD_BYTES = 72


# Minimum secret key length for security
MIN_SECRET_KEY_LENGTH = 32


def _validate_secret_key(secret_key: str) -> None:
    """
    Validate that secret key meets minimum security requirements.

    Args:
        secret_key: The secret key to validate

    Raises:
        ValueError: If secret key is too short
    """
    if len(secret_key) < MIN_SECRET_KEY_LENGTH:
        raise ValueError(
            f"Secret key must be at least {MIN_SECRET_KEY_LENGTH} characters. "
            f"Got {len(secret_key)} characters."
        )


def create_access_token(
    data: dict[str, Any],
    secret_key: str,
    algorithm: str = "HS256",
    expires_delta: timedelta | None = None,
) -> str:
    """
    Create a JWT access token.

    Args:
        data: Claims to encode in the token
        secret_key: Secret key for signing (minimum 32 characters)
        algorithm: JWT algorithm (default: HS256)
        expires_delta: Token expiration time

    Returns:
        Encoded JWT string

    Raises:
        ValueError: If secret key is too short

    Example:
        >>> token = create_access_token(
        ...     {"sub": "user-id", "type": "access"},
        ...     secret_key="...",
        ...     expires_delta=timedelta(minutes=15)
        ... )
    """
    _validate_secret_key(secret_key)
    to_encode = data.copy()
    expire = datetime.now(UTC) + (expires_delta or timedelta(minutes=15))
    to_encode.update(
        {
            "exp": expire,
            "iat": datetime.now(UTC),
            "type": "access",
        }
    )
    return jwt.encode(to_encode, secret_key, algorithm=algorithm)


def create_refresh_token(
    data: dict[str, Any],
    secret_key: str,
    algorithm: str = "HS256",
    expires_delta: timedelta | None = None,
) -> tuple[str, str]:
    """
    Create a refresh token pair (token + hash for storage).

    The actual token is returned to the client, while only the hash
    is stored in the database for security.

    Args:
        data: Claims to encode in the token
        secret_key: Secret key for signing (minimum 32 characters)
        algorithm: JWT algorithm
        expires_delta: Token expiration time

    Returns:
        Tuple of (token, token_hash)

    Raises:
        ValueError: If secret key is too short

    Example:
        >>> token, token_hash = create_refresh_token(
        ...     {"sub": "user-id"},
        ...     secret_key="...",
        ...     expires_delta=timedelta(days=30)
        ... )
        >>> # Store token_hash in database
        >>> # Return token to client
    """
    _validate_secret_key(secret_key)
    # Generate a random token ID for uniqueness
    token_id = secrets.token_urlsafe(32)

    to_encode = data.copy()
    expire = datetime.now(UTC) + (expires_delta or timedelta(days=30))
    to_encode.update(
        {
            "exp": expire,
            "iat": datetime.now(UTC),
            "jti": token_id,
            "type": "refresh",
        }
    )

    token = jwt.encode(to_encode, secret_key, algorithm=algorithm)
    token_hash = hash_token(token)

    return token, token_hash


def decode_token(
    token: str,
    secret_key: str,
    algorithm: str = "HS256",
    verify_exp: bool = True,
) -> dict[str, Any]:
    """
    Decode and validate a JWT token.

    Args:
        token: The JWT token string
        secret_key: Secret key for verification (minimum 32 characters)
        algorithm: JWT algorithm
        verify_exp: Whether to verify expiration

    Returns:
        Decoded token claims

    Raises:
        TokenExpiredError: If token has expired
        TokenInvalidError: If token is invalid
        ValueError: If secret key is too short

    Example:
        >>> claims = decode_token(token, secret_key)
        >>> user_id = claims["sub"]
    """
    _validate_secret_key(secret_key)
    # Late-bind auth-domain exceptions to keep shared.security free of an
    # auth-feature import at module load. Raising the canonical types ensures
    # the registered FastAPI exception handlers fire (instead of falling
    # through to the generic BaseError handler).
    from identity_plan_kit.auth.domain.exceptions import (
        TokenExpiredError,
        TokenInvalidError,
    )

    try:
        # PyJWT requires options to be passed with 'verify_' prefix
        return jwt.decode(
            token,
            secret_key,
            algorithms=[algorithm],
            options={"verify_exp": verify_exp},
        )
    except jwt.ExpiredSignatureError as e:
        # SECURITY FIX: Don't log any part of the token content
        logger.debug("token_expired")
        raise TokenExpiredError("Token has expired") from e
    except (jwt.DecodeError, jwt.InvalidTokenError) as e:
        # Log the exception type only — InvalidTokenError str() can include
        # internal token detail useful to attackers with log read access.
        logger.warning("token_invalid", error_type=type(e).__name__)
        raise TokenInvalidError("Token is invalid") from e


def hash_token(token: str) -> str:
    """
    Hash a token for secure storage.

    Uses SHA-256 for fast, secure hashing of tokens.

    Args:
        token: The token to hash

    Returns:
        Hex-encoded hash string
    """
    return hashlib.sha256(token.encode()).hexdigest()


def verify_token_hash(token: str, token_hash: str) -> bool:
    """
    Verify a token against its stored hash.

    Args:
        token: The token to verify
        token_hash: The stored hash

    Returns:
        True if token matches hash
    """
    return secrets.compare_digest(hash_token(token), token_hash)


def hash_password(password: str) -> str:
    """
    Hash a password for storage.

    Args:
        password: Plain text password

    Returns:
        Hashed password string

    Raises:
        ValueError: If the password is longer than 72 bytes in UTF-8
    """
    encoded = password.encode("utf-8")
    if len(encoded) > BCRYPT_MAX_PASSWORD_BYTES:
        raise ValueError(f"Password must be at most {BCRYPT_MAX_PASSWORD_BYTES} bytes")
    return bcrypt.hashpw(encoded, bcrypt.gensalt()).decode("ascii")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """
    Verify a password against its hash.

    Args:
        plain_password: Plain text password to verify
        hashed_password: Stored password hash

    Returns:
        True if password matches
    """
    return bcrypt.checkpw(_bcrypt_input(plain_password), hashed_password.encode("utf-8"))


def _bcrypt_input(password: str) -> bytes:
    # Verify only: legacy hashes were made from the first 72 bytes.
    return password.encode("utf-8")[:BCRYPT_MAX_PASSWORD_BYTES]


# =============================================================================
# SYMMETRIC ENCRYPTION FOR CACHE DATA
# =============================================================================


# Domain-separation label so the Fernet cache key cannot collide with the JWT
# signing key, even though both are derived from the same application secret.
_CACHE_ENCRYPTION_HKDF_INFO = b"identity-plan-kit/v1/cache-encryption"


def _derive_fernet_key(secret_key: str) -> bytes:
    """
    Derive a Fernet-compatible key from the application secret using HKDF.

    HKDF (RFC 5869) provides domain separation via the ``info`` parameter,
    so the cache encryption key cannot be confused with the JWT signing key
    even though both originate from the same ``secret_key``.

    Args:
        secret_key: The application secret key

    Returns:
        Base64-encoded 32-byte key suitable for Fernet
    """
    derived = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=_CACHE_ENCRYPTION_HKDF_INFO,
    ).derive(secret_key.encode())
    return base64.urlsafe_b64encode(derived)


@lru_cache(maxsize=4)
def _fernet_for_key(secret_key: str) -> Fernet:
    """Return a Fernet instance for the secret, deriving the key once.

    ``secret_key`` is constant for the process lifetime, so HKDF derivation
    and Fernet construction are pure functions of it. Memoizing avoids
    re-running HKDF-SHA256 on every encrypt/decrypt (hot on POST /refresh).
    ``maxsize=4`` leaves room for a secret-rotation window.
    """
    return Fernet(_derive_fernet_key(secret_key))


def encrypt_for_cache(data: str, secret_key: str) -> str:
    """
    Encrypt data for safe storage in cache.

    Uses Fernet symmetric encryption which provides:
    - AES-128-CBC encryption
    - HMAC-SHA256 authentication
    - Timestamp for optional TTL validation

    Args:
        data: The plaintext data to encrypt
        secret_key: The application secret key (minimum 32 characters)

    Returns:
        Base64-encoded encrypted ciphertext

    Example:
        >>> encrypted = encrypt_for_cache("sensitive_token", secret_key)
        >>> # Store encrypted in cache
    """
    _validate_secret_key(secret_key)
    fernet = _fernet_for_key(secret_key)
    encrypted = fernet.encrypt(data.encode())
    return encrypted.decode()


def decrypt_from_cache(encrypted_data: str, secret_key: str) -> str | None:
    """
    Decrypt data retrieved from cache.

    Args:
        encrypted_data: The encrypted ciphertext
        secret_key: The application secret key

    Returns:
        Decrypted plaintext, or None if decryption fails
        (indicates tampering or wrong key)

    Example:
        >>> decrypted = decrypt_from_cache(encrypted, secret_key)
        >>> if decrypted is None:
        ...     # Data was tampered or key changed
    """
    try:
        _validate_secret_key(secret_key)
        fernet = _fernet_for_key(secret_key)
        decrypted = fernet.decrypt(encrypted_data.encode())
        return decrypted.decode()
    except (InvalidToken, ValueError) as e:
        # Log only the exception type; str(e) on InvalidToken/ValueError can
        # include internal cipher detail.
        logger.warning("cache_decryption_failed", error_type=type(e).__name__)
        return None

"""Passwords over bcrypt's 72-byte limit are rejected on set, truncated on verify."""

import bcrypt
import pytest

from identity_plan_kit.auth.domain.exceptions import PasswordValidationError
from identity_plan_kit.auth.services.auth_service import AuthService
from identity_plan_kit.shared.security import hash_password, verify_password


def test_hash_password_rejects_over_72_bytes() -> None:
    with pytest.raises(ValueError, match="at most 72 bytes"):
        hash_password("A1!" + "a" * 70)


def test_hash_password_counts_bytes_not_characters() -> None:
    # 40 characters, 80 bytes
    with pytest.raises(ValueError, match="at most 72 bytes"):
        hash_password("я" * 40)


def test_hash_password_accepts_exactly_72_bytes() -> None:
    password = "A1!" + "a" * 69
    assert verify_password(password, hash_password(password))


def test_verify_still_accepts_legacy_hash_of_long_password() -> None:
    long_password = "A1!" + "a" * 100
    legacy_hash = bcrypt.hashpw(long_password.encode()[:72], bcrypt.gensalt()).decode()
    assert verify_password(long_password, legacy_hash)


def test_validate_password_rejects_over_72_bytes() -> None:
    validate = AuthService._validate_password
    with pytest.raises(PasswordValidationError, match="at most 72 bytes"):
        validate(None, "A1!" + "a" * 70)  # type: ignore[arg-type]
    validate(None, "A1!" + "a" * 69)  # type: ignore[arg-type]

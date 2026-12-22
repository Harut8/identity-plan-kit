"""Auth request DTOs."""

import math
import re
from typing import Any

from pydantic import Field, field_validator

from identity_plan_kit.shared.schemas import BaseRequest


def _is_storable(value: Any) -> bool:
    """Whether PostgreSQL accepts every string and number in a JSON value."""
    if isinstance(value, str):
        return not re.search("[\x00\ud800-\udfff]", value)
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_is_storable(key) and _is_storable(item) for key, item in value.items())
    if isinstance(value, list):
        return all(_is_storable(item) for item in value)
    return True


class OAuthCallbackRequest(BaseRequest):
    """OAuth callback request data."""

    code: str = Field(
        ...,
        description="Authorization code from OAuth provider",
    )
    state: str | None = Field(
        default=None,
        description="State parameter for CSRF protection",
    )
    error: str | None = Field(
        default=None,
        description="Error code if authentication failed",
    )
    error_description: str | None = Field(
        default=None,
        description="Human-readable error description",
    )


class RefreshTokenRequest(BaseRequest):
    """Refresh token request."""

    refresh_token: str | None = Field(
        default=None,
        description="Refresh token (if not in cookie)",
    )


class LogoutRequest(BaseRequest):
    """Logout request."""

    everywhere: bool = Field(
        default=False,
        description="Revoke all sessions (logout everywhere)",
    )


class UpdateProfileRequest(BaseRequest):
    """Profile update request."""

    display_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="User display name (1-100 characters)",
    )
    picture_url: str | None = Field(
        default=None,
        max_length=500,
        description="Profile picture URL (max 500 characters, or empty string to clear)",
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Metadata to merge into existing metadata, or null to clear all metadata",
    )

    @field_validator("display_name", "picture_url", "metadata")
    @classmethod
    def _reject_unstorable(cls, value: Any) -> Any:
        """PostgreSQL can't store NUL characters, lone surrogates, NaN or Infinity."""
        if not _is_storable(value):
            raise ValueError("contains characters or numbers that can't be stored")
        return value

    @field_validator("picture_url", mode="before")
    @classmethod
    def _normalize_picture_url(cls, value: str | None) -> str | None:
        """Treat empty string as 'clear' (None) — explicit semantics for clients."""
        if value == "":
            return None
        return value

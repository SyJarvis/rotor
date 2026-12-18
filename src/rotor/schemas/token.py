from pydantic import BaseModel, Field, ConfigDict, field_validator
from typing import Optional, List
from datetime import datetime, timezone


def utc_datetime(value: Optional[datetime]) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return value


class TokenBase(BaseModel):
    """Base token schema."""
    key: str = Field(..., description="API token key", min_length=10)
    name: str = Field(..., min_length=1, max_length=100, description="Token name")
    user_id: Optional[str] = Field(None, description="User ID")
    quota: Optional[int] = Field(None, ge=0, description="Token quota (null = unlimited)")
    group: str = Field(default="default", description="User group")
    allowed_channels: Optional[List[int]] = Field(None, description="Allowed channel IDs")
    enabled: bool = Field(default=True, description="Enable status")
    expire_time: Optional[datetime] = Field(None, description="Expiration time")

    _normalize_expiry = field_validator("expire_time")(utc_datetime)


class TokenCreate(TokenBase):
    """Schema for creating a token."""
    pass


class TokenUpdate(BaseModel):
    """Schema for updating a token."""
    key: Optional[str] = None
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    user_id: Optional[str] = None
    quota: Optional[int] = Field(None, ge=0)
    group: Optional[str] = None
    allowed_channels: Optional[List[int]] = None
    enabled: Optional[bool] = None
    expired: Optional[bool] = None
    expire_time: Optional[datetime] = None

    _normalize_expiry = field_validator("expire_time")(utc_datetime)


class TokenPublic(BaseModel):
    """Schema for read responses: the API key itself is never serialized."""
    model_config = ConfigDict(from_attributes=True)

    id: int
    owner_id: Optional[int] = None
    is_base: bool = False
    # Masked form only, e.g. "sk-abcd••••wxyz"; the full key is returned once on creation.
    key_hint: str
    name: str
    user_id: Optional[str] = None
    group: str = "default"
    allowed_channels: Optional[List[int]] = None
    allowed_models: Optional[List[str]] = None
    enabled: bool
    expired: bool
    quota: Optional[int] = None
    used_quota: int
    expire_time: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    last_used_at: Optional[datetime] = None
    request_count: int
    token_count: int


class TokenResponse(TokenPublic):
    """Schema for token creation: the full key is disclosed exactly once."""
    key: str = Field(..., description="Full API token key, returned only on creation")


class TokenListItem(BaseModel):
    """Schema for token list items."""
    model_config = ConfigDict(from_attributes=True)

    id: int
    owner_id: Optional[int] = None
    is_base: bool = False
    allowed_models: Optional[List[str]] = None
    key_hint: str
    name: str
    user_id: Optional[str]
    enabled: bool
    expired: bool
    quota: Optional[int]
    used_quota: int
    group: str
    created_at: datetime

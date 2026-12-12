"""API and session-digest schemas for outbound Knowledge Sources (ADR 0075)."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

KnowledgeSourceTransport = Literal["streamable_http", "sse"]
KnowledgeSourceAuthMode = Literal["user_oauth", "org_shared_token"]
KnowledgeSourceStatus = Literal["active", "disabled", "needs_reapproval"]
KnowledgeSourceToolStatus = Literal["approved", "drift_suspended"]
KnowledgeGrantMemberStatus = Literal["ready", "auth_required", "expired", "revoked", "org_shared"]


class KnowledgeOAuthMetadata(BaseModel):
    issuer: str | None = None
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    client_id: str | None = None
    scopes: str | None = None
    resource: str | None = None


class KnowledgeSourceDigest(BaseModel):
    """Agent-visible summary of an active Knowledge Source (no raw MCP tool descriptions)."""

    source_slug: str
    name: str
    usage_hint: str
    grant_status: Literal["ready", "auth_required", "org_shared"]
    approved_tools: list[str] = Field(default_factory=list)


class KnowledgeSourceToolPreview(BaseModel):
    tool_name: str
    description: str | None = None
    input_schema: dict[str, object] = Field(default_factory=dict)
    output_schema: dict[str, object] | None = None
    schema_hash: str


class KnowledgeSourceToolPinInput(BaseModel):
    tool_name: str = Field(min_length=1, max_length=120)
    pinned_schema_hash: str = Field(min_length=64, max_length=64)
    pinned_input_schema: dict[str, object] = Field(default_factory=dict)
    pinned_output_schema: dict[str, object] | None = None
    enabled: bool = True

    @field_validator("tool_name")
    @classmethod
    def strip_tool_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            msg = "tool_name must not be empty"
            raise ValueError(msg)
        return cleaned


class KnowledgeSourceToolResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tool_name: str
    pinned_schema_hash: str
    pinned_input_schema: dict[str, object]
    pinned_output_schema: dict[str, object] | None = None
    enabled: bool
    status: KnowledgeSourceToolStatus
    approved_at: datetime


class KnowledgeSourceDiscoverRequest(BaseModel):
    endpoint_url: str = Field(min_length=1, max_length=2048)
    transport: KnowledgeSourceTransport = "streamable_http"
    bearer_token: str | None = Field(default=None, max_length=4096)


class KnowledgeSourceDiscoverResponse(BaseModel):
    endpoint_url: str
    transport: KnowledgeSourceTransport
    oauth_metadata: KnowledgeOAuthMetadata | None = None
    tools: list[KnowledgeSourceToolPreview] = Field(default_factory=list)
    auth_required: bool = False


class KnowledgeSourceCreate(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9-]{2,40}$")
    name: str = Field(min_length=1, max_length=80)
    endpoint_url: str = Field(min_length=1, max_length=2048)
    transport: KnowledgeSourceTransport = "streamable_http"
    usage_hint: str = Field(min_length=1, max_length=500)
    auth_mode: KnowledgeSourceAuthMode = "user_oauth"
    oauth_metadata: KnowledgeOAuthMetadata | None = None
    oauth_client_id: str | None = Field(default=None, max_length=256)
    oauth_client_secret: str | None = Field(default=None, max_length=4096)
    shared_token: str | None = Field(default=None, max_length=4096)
    confirm_shared_scope: bool = False
    tools: list[KnowledgeSourceToolPinInput] = Field(default_factory=list)

    @field_validator("name", "endpoint_url", "usage_hint")
    @classmethod
    def strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            msg = "must not be empty"
            raise ValueError(msg)
        return cleaned


class KnowledgeSourceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    usage_hint: str | None = Field(default=None, min_length=1, max_length=500)
    status: KnowledgeSourceStatus | None = None
    auth_mode: KnowledgeSourceAuthMode | None = None
    oauth_metadata: KnowledgeOAuthMetadata | None = None
    oauth_client_id: str | None = Field(default=None, max_length=256)
    oauth_client_secret: str | None = Field(default=None, max_length=4096)
    shared_token: str | None = Field(default=None, max_length=4096)
    confirm_shared_scope: bool = False

    @field_validator("name", "usage_hint")
    @classmethod
    def strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            msg = "must not be empty"
            raise ValueError(msg)
        return cleaned


class KnowledgeSourceReapproveRequest(BaseModel):
    tool_names: list[str] = Field(min_length=1)
    bearer_token: str | None = Field(default=None, max_length=4096)


class KnowledgeSourceResponse(BaseModel):
    id: uuid.UUID
    company_id: uuid.UUID
    slug: str
    name: str
    endpoint_url: str
    transport: KnowledgeSourceTransport
    usage_hint: str
    auth_mode: KnowledgeSourceAuthMode
    oauth_metadata: KnowledgeOAuthMetadata | None = None
    has_oauth_client_secret: bool = False
    has_shared_token: bool = False
    shared_token_last4: str | None = None
    status: KnowledgeSourceStatus
    tools: list[KnowledgeSourceToolResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class KnowledgeSourceListResponse(BaseModel):
    items: list[KnowledgeSourceResponse] = Field(default_factory=list)


class KnowledgeGrantStatus(BaseModel):
    source_id: uuid.UUID
    source_slug: str
    source_name: str
    auth_mode: KnowledgeSourceAuthMode
    status: KnowledgeGrantMemberStatus
    expires_at: datetime | None = None
    scopes: str | None = None


class KnowledgeGrantListResponse(BaseModel):
    items: list[KnowledgeGrantStatus] = Field(default_factory=list)


class KnowledgeOAuthStartResponse(BaseModel):
    authorization_url: str

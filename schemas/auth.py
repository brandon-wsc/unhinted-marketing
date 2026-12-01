import uuid
from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, EmailStr, Field, model_validator


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(min_length=1, max_length=120)
    organization_name: str | None = Field(default=None, max_length=200)
    # ADR 0026: on-prem self-serve register is invite-only after setup.
    invite_token: str | None = Field(default=None, max_length=200)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class UserUpdate(BaseModel):
    # ADR 0046: self-service rename via PATCH /auth/me.
    display_name: str = Field(min_length=1, max_length=120)


class VerifyPasswordRequest(BaseModel):
    # ADR 0055: step 1 of the two-step change-password flow.
    password: str = Field(min_length=1, max_length=128)


class ChangePasswordRequest(BaseModel):
    # ADR 0055: step 2 — server re-checks current_password before saving.
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class OrganizationSummary(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    role: str


class UserResponse(BaseModel):
    id: uuid.UUID
    email: EmailStr
    display_name: str
    is_active: bool
    platform_level: int  # ADR 0005 ladder: member=3, admin=6, superadmin=9
    created_at: datetime
    organizations: list[OrganizationSummary]


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserResponse


class RegisterPendingResponse(BaseModel):
    status: Literal["pending_verification"]
    email: EmailStr


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=32, max_length=200)


class AlreadyVerifiedResponse(BaseModel):
    status: Literal["already_verified"]


class ResendVerificationRequest(BaseModel):
    email: EmailStr | None = None
    token: str | None = Field(default=None, min_length=32, max_length=200)

    @model_validator(mode="after")
    def exactly_one_identifier(self) -> Self:
        if (self.email is None) == (self.token is None):
            msg = "exactly one of email or token is required"
            raise ValueError(msg)
        return self


class MessageResponse(BaseModel):
    message: str

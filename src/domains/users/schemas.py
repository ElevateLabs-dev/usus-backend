from datetime import datetime
from enum import Enum
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, computed_field

from src.core.dependencies import UserRole
from src.infrastructure.storage.r2 import public_url


class UserCreate(BaseModel):
    email: EmailStr
    role: UserRole
    tenant_id: UUID | None = None
    is_active: bool = True


class UserRead(BaseModel):
    id: UUID
    email: EmailStr
    role: UserRole
    tenant_id: UUID | None
    is_active: bool

    model_config = {"from_attributes": True}


class UserUpdate(BaseModel):
    email: EmailStr | None = None
    role: UserRole | None = None
    tenant_id: UUID | None = None
    is_active: bool | None = None


# ---------------------------------------------------------------------------
# Trainee onboarding (organization adds its own trainees)
# ---------------------------------------------------------------------------

MAX_BULK_TRAINEES = 500


class ErrorResponse(BaseModel):
    detail: str


class TraineeCreate(BaseModel):
    email: EmailStr = Field(description="Trainee's email; stored lower-case")
    full_name: str | None = Field(
        default=None, max_length=255, description="Used in the invite email"
    )

    model_config = {
        "json_schema_extra": {
            "example": {"email": "jane.doe@acme.com", "full_name": "Jane Doe"}
        }
    }


class TraineeInvite(TraineeCreate):
    team_ids: list[UUID] = Field(
        default=[], max_length=50, description="Teams to add them to (GET /teams)"
    )


class BulkTraineeCreate(BaseModel):
    trainees: list[TraineeCreate] = Field(
        min_length=1,
        max_length=MAX_BULK_TRAINEES,
        description=f"Between 1 and {MAX_BULK_TRAINEES} trainees",
    )
    team_ids: list[UUID] = Field(
        default=[],
        max_length=50,
        description="Teams to add every trainee to (GET /teams)",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "trainees": [
                    {"email": "jane.doe@acme.com", "full_name": "Jane Doe"},
                    {"email": "john.smith@acme.com", "full_name": "John Smith"},
                ]
            }
        }
    }


class OrgUserRead(BaseModel):
    """A user as seen by their organization's admins/managers and by themselves."""

    id: UUID
    # Plain str: emails were validated on the way in, and accounts created
    # from the CLI (e.g. admin@usus.local) must not break a whole list.
    email: str
    full_name: str | None
    role: UserRole
    tenant_id: UUID | None = Field(description="The user's organization")
    is_active: bool
    must_change_password: bool = Field(
        description="True until the user replaces their temporary password"
    )
    invite_sent_at: datetime | None = Field(
        description="When the last invite email was sent; null if it failed or "
        "has not gone out yet"
    )
    created_at: datetime
    avatar_key: str | None = Field(default=None, exclude=True)

    @computed_field
    @property
    def avatar_url(self) -> str | None:
        """The profile picture, or null for the default one."""
        return public_url(self.avatar_key)

    model_config = {"from_attributes": True}


class MeRead(OrgUserRead):
    """Your own profile, with your organization's name and logo for branding."""

    organization_name: str | None = Field(
        default=None, description="Null for platform admins"
    )
    organization_logo_key: str | None = Field(default=None, exclude=True)

    @computed_field
    @property
    def organization_logo_url(self) -> str | None:
        """Your company's logo, or null to show the Usus logo."""
        return public_url(self.organization_logo_key)


class SkippedTrainee(BaseModel):
    email: str
    reason: str = Field(
        description="'Invalid email address', 'Duplicate in this upload' or "
        "'Email already registered'"
    )


class BulkTraineeResult(BaseModel):
    created: list[OrgUserRead] = Field(description="Trainees created and invited")
    skipped: list[SkippedTrainee] = Field(description="Rows that were not created")


class InviteResendResponse(BaseModel):
    status: str = Field(
        description="Always 'sending'; the email goes out in the background"
    )
    email: EmailStr


# ---------------------------------------------------------------------------
# Managing an organization's users
# ---------------------------------------------------------------------------


class OrgRole(str, Enum):
    """Roles a user can have inside an organization."""

    TRAINEE = "trainee"
    MANAGER = "manager"
    COMPANY_ADMIN = "company_admin"


class UserInvite(BaseModel):
    email: EmailStr = Field(description="Stored lower-case")
    full_name: str | None = Field(default=None, max_length=255)
    role: OrgRole = Field(
        default=OrgRole.TRAINEE,
        description="Managers may only invite trainees; company admins may invite "
        "any of the three roles",
    )
    team_ids: list[UUID] = Field(
        default=[], max_length=50, description="Teams to add them to (GET /teams)"
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "email": "team.lead@acme.com",
                "full_name": "Tunde Bello",
                "role": "manager",
            }
        }
    }


class OrgUserUpdate(BaseModel):
    full_name: str | None = Field(default=None, max_length=255)
    role: OrgRole | None = Field(
        default=None, description="Company admins only. You cannot change your own."
    )
    is_active: bool | None = Field(
        default=None,
        description="false deactivates the user immediately (they can no longer "
        "sign in or use the API); true restores access. You cannot deactivate "
        "yourself.",
    )

    model_config = {"json_schema_extra": {"example": {"is_active": False}}}


class ProfileUpdate(BaseModel):
    full_name: str = Field(min_length=1, max_length=255)

    model_config = {"json_schema_extra": {"example": {"full_name": "Jane Doe"}}}

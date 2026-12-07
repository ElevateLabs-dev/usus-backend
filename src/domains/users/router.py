"""
Users router — organizations add and manage their own trainees.

Trainees cannot self-register. A company admin or manager adds them (one by
one, as a JSON batch, or from an Excel/CSV file); each trainee is emailed a
temporary password and must replace it on first sign-in
(see POST /auth/change-password).
"""

import logging
import uuid
from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import AsyncSessionLocal, get_db
from src.core.dependencies import (
    AuthContext,
    UserRole,
    get_auth_context_allow_password_change,
    require_roles,
)
from src.domains.billing import service as billing
from src.domains.teams import service as teams_service
from src.domains.tenants.models import Tenant
from src.domains.users import service
from src.domains.users.crud import user as user_repo
from src.domains.users.schemas import (
    MAX_BULK_TRAINEES,
    BulkTraineeCreate,
    BulkTraineeResult,
    ErrorResponse,
    InviteResendResponse,
    MeRead,
    OrgUserRead,
    OrgUserUpdate,
    ProfileUpdate,
    TraineeCreate,
    TraineeInvite,
    UserInvite,
)
from src.infrastructure.storage.r2 import R2Storage, StorageError

# Session factory used by the background invite task (swapped out in tests).
_session_factory = AsyncSessionLocal

_MAX_UPLOAD_BYTES = 2_000_000  # 2 MB is far more than 500 rows of email,name
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

router = APIRouter(prefix="/api/v1/users", tags=["Users & Trainees"])

logger = logging.getLogger("usus.users")

_OrgStaff = Annotated[
    AuthContext,
    Depends(
        require_roles(UserRole.COMPANY_ADMIN, UserRole.MANAGER, UserRole.PLATFORM_ADMIN)
    ),
]


def _error(description: str, example: str) -> dict:
    return {
        "model": ErrorResponse,
        "description": description,
        "content": {"application/json": {"example": {"detail": example}}},
    }


# Errors shared by every endpoint restricted to company admins / managers.
_STAFF_ERRORS: dict[int | str, dict] = {
    401: _error(
        "Missing or invalid token, or the token has no organization",
        "Could not validate credentials",
    ),
    403: _error(
        "Not a company admin or manager, or the password must be changed first",
        "Role 'trainee' is not authorised for this action. "
        "Required: ['company_admin', 'manager', 'platform_admin']",
    ),
}


def _tenant_of(ctx: AuthContext) -> UUID:
    if ctx.tenant_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tenant context required",
        )
    return ctx.tenant_id


async def _check_teams(db: AsyncSession, tenant_id: UUID, team_ids) -> list[UUID]:
    try:
        return await teams_service.check_team_ids(db, tenant_id, team_ids)
    except teams_service.UnknownIdsError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


def _schedule_invites(background_tasks: BackgroundTasks, user_ids: list[UUID]) -> None:
    if user_ids:
        background_tasks.add_task(service.send_invites, user_ids, _session_factory)


def _can_manage(ctx: AuthContext, target_role: str) -> bool:
    """Company (and platform) admins manage every organization role; managers
    only manage trainees. Platform admins are never managed here."""
    if target_role == UserRole.PLATFORM_ADMIN.value:
        return False
    if ctx.role in (UserRole.COMPANY_ADMIN, UserRole.PLATFORM_ADMIN):
        return True
    return target_role == UserRole.TRAINEE.value


async def _managed_user(db: AsyncSession, ctx: AuthContext, user_id: UUID):
    """A user in the caller's organization that the caller may manage (or 404)."""
    user = await user_repo.get(db, id=user_id)
    if (
        user is None
        or user.tenant_id != _tenant_of(ctx)
        or not _can_manage(ctx, user.role)
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        )
    return user


@router.get(
    "/me",
    response_model=MeRead,
    summary="Get your profile",
    description=(
        "Returns the signed-in user's basic profile, with their organization's "
        "name and logo (`organization_logo_url`, null for the Usus logo) so "
        "every role can show the company's branding.\n\n"
        "Works even while `must_change_password` is true, so the frontend can "
        "show the user who they are on the change-password screen."
    ),
    responses={401: _STAFF_ERRORS[401]},
)
async def get_me(
    ctx: Annotated[AuthContext, Depends(get_auth_context_allow_password_change)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user = await user_repo.get(db, id=ctx.user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        )
    tenant = await db.get(Tenant, user.tenant_id) if user.tenant_id else None
    return MeRead(
        **OrgUserRead.model_validate(user).model_dump(),
        avatar_key=user.avatar_key,
        organization_name=tenant.name if tenant else None,
        organization_logo_key=tenant.logo_key if tenant else None,
    )


# Profile pictures: what we accept, by the file's first bytes.
_MAX_AVATAR_BYTES = 2 * 1024 * 1024
_AVATAR_TYPES = {
    b"\xff\xd8\xff": ("image/jpeg", "jpg"),
    b"\x89PNG": ("image/png", "png"),
}

# Swapped out in tests.
_storage = R2Storage()


def _image_type(data: bytes) -> tuple[str, str] | None:
    """(content type, extension) of a JPEG, PNG or WebP image, else None."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    for magic, kind in _AVATAR_TYPES.items():
        if data.startswith(magic):
            return kind
    return None


@router.put(
    "/me/avatar",
    response_model=OrgUserRead,
    summary="Upload your profile picture",
    description=(
        "Send the image as multipart form field `file`: JPEG, PNG or WebP, up to "
        "2 MB. Returns your profile with `avatar_url`."
    ),
    responses={
        400: {"description": "Not a JPEG, PNG or WebP image, or too large"},
        401: _STAFF_ERRORS[401],
        503: {"description": "File storage is not configured"},
    },
)
async def upload_avatar(
    file: UploadFile,
    ctx: Annotated[AuthContext, Depends(get_auth_context_allow_password_change)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    if not _storage.configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Profile pictures are not available yet",
        )
    data = await file.read(_MAX_AVATAR_BYTES + 1)
    if len(data) > _MAX_AVATAR_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The image must be 2 MB or smaller",
        )
    kind = _image_type(data)
    if kind is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Upload a JPEG, PNG or WebP image",
        )
    content_type, extension = kind

    user = await user_repo.get(db, id=ctx.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")

    key = f"avatars/{user.id}/{uuid.uuid4().hex}.{extension}"
    try:
        await _storage.put(key, data, content_type)
    except StorageError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not save the image. Please try again.",
        )

    old_key = user.avatar_key
    user.avatar_key = key
    await db.commit()
    await db.refresh(user)
    if old_key:
        await _delete_quietly(old_key)
    return user


@router.delete(
    "/me/avatar",
    response_model=OrgUserRead,
    summary="Remove your profile picture",
    description="Goes back to the default picture.",
    responses={401: _STAFF_ERRORS[401]},
)
async def remove_avatar(
    ctx: Annotated[AuthContext, Depends(get_auth_context_allow_password_change)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user = await user_repo.get(db, id=ctx.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    old_key = user.avatar_key
    user.avatar_key = None
    await db.commit()
    await db.refresh(user)
    if old_key:
        await _delete_quietly(old_key)
    return user


async def _delete_quietly(key: str) -> None:
    """A leftover old picture costs almost nothing; never fail over it."""
    try:
        await _storage.delete(key)
    except StorageError:
        logger.warning("Could not delete old profile picture %s", key)


@router.get(
    "/",
    response_model=list[OrgUserRead],
    summary="List your organization's users",
    description=(
        "**Company admin / manager only.** Newest first.\n\n"
        "Use `must_change_password` to see who has not signed in yet, and "
        "`invite_sent_at` (null) to see whose invite email failed — resend it "
        "with `POST /users/{user_id}/resend-invite`."
    ),
    responses=_STAFF_ERRORS,
)
async def list_users(
    ctx: _OrgStaff,
    db: Annotated[AsyncSession, Depends(get_db)],
    role: Annotated[
        UserRole | None, Query(description="Only return users with this role")
    ] = None,
):
    return await service.list_tenant_users(db, _tenant_of(ctx), role)


@router.patch(
    "/me",
    response_model=OrgUserRead,
    summary="Update your profile",
    description="Change your own display name.",
    responses={401: _STAFF_ERRORS[401]},
)
async def update_me(
    body: ProfileUpdate,
    ctx: Annotated[AuthContext, Depends(get_auth_context_allow_password_change)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user = await user_repo.get(db, id=ctx.user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        )
    user.full_name = body.full_name.strip()
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@router.post(
    "/",
    response_model=OrgUserRead,
    status_code=status.HTTP_201_CREATED,
    summary="Invite a user (trainee, manager or company admin)",
    description=(
        "Creates a user in your organization with the given role and emails them "
        "a temporary password; they must change it on first sign-in.\n\n"
        "- **Company admins** can invite trainees, managers and other company "
        "admins.\n"
        "- **Managers** can only invite trainees.\n\n"
        "For many trainees at once use `/users/trainees/bulk` or "
        "`/users/trainees/import`."
    ),
    responses={
        **_STAFF_ERRORS,
        409: _error("The email is already registered", "Email already registered"),
    },
)
async def invite_user(
    body: UserInvite,
    ctx: _OrgStaff,
    db: Annotated[AsyncSession, Depends(get_db)],
    background_tasks: BackgroundTasks,
):
    tenant_id = _tenant_of(ctx)
    if not _can_manage(ctx, body.role.value):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Managers can only invite trainees",
        )
    team_ids = await _check_teams(db, tenant_id, body.team_ids)

    created, skipped = await service.add_users(
        db,
        tenant_id,
        [TraineeCreate(email=body.email, full_name=body.full_name)],
        UserRole(body.role.value),
    )
    if not created:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=skipped[0].reason
        )

    await teams_service.add_members(db, tenant_id, team_ids, [created[0].id])
    _schedule_invites(background_tasks, [created[0].id])
    await billing.sync_seats(db, tenant_id)
    return created[0]


@router.post(
    "/trainees",
    response_model=OrgUserRead,
    status_code=status.HTTP_201_CREATED,
    summary="Add one trainee",
    description=(
        "**Company admin / manager only.** Creates a trainee in your organization "
        "and emails them a temporary password in the background. The email is "
        "stored lower-case.\n\n"
        "The trainee must change the password on first sign-in."
    ),
    responses={
        **_STAFF_ERRORS,
        409: _error("The email is already registered", "Email already registered"),
    },
)
async def add_trainee(
    body: TraineeInvite,
    ctx: _OrgStaff,
    db: Annotated[AsyncSession, Depends(get_db)],
    background_tasks: BackgroundTasks,
):
    tenant_id = _tenant_of(ctx)
    team_ids = await _check_teams(db, tenant_id, body.team_ids)
    created, skipped = await service.add_trainees(db, tenant_id, [body])
    if not created:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=skipped[0].reason
        )

    await teams_service.add_members(db, tenant_id, team_ids, [created[0].id])
    _schedule_invites(background_tasks, [created[0].id])
    await billing.sync_seats(db, tenant_id)
    return created[0]


@router.post(
    "/trainees/bulk",
    response_model=BulkTraineeResult,
    status_code=status.HTTP_201_CREATED,
    summary="Add many trainees (JSON)",
    description=(
        f"**Company admin / manager only.** Up to {MAX_BULK_TRAINEES} trainees per "
        "request. Every new trainee is emailed an invite.\n\n"
        "Emails that are already registered, or repeated in the same request, are "
        "returned in `skipped` with a reason; the rest are created."
    ),
    responses=_STAFF_ERRORS,
)
async def add_trainees_bulk(
    body: BulkTraineeCreate,
    ctx: _OrgStaff,
    db: Annotated[AsyncSession, Depends(get_db)],
    background_tasks: BackgroundTasks,
):
    tenant_id = _tenant_of(ctx)
    team_ids = await _check_teams(db, tenant_id, body.team_ids)
    created, skipped = await service.add_trainees(db, tenant_id, body.trainees)
    await teams_service.add_members(db, tenant_id, team_ids, [u.id for u in created])
    _schedule_invites(background_tasks, [u.id for u in created])
    await billing.sync_seats(db, tenant_id)
    return BulkTraineeResult(created=created, skipped=skipped)


@router.get(
    "/trainees/import-template",
    summary="Download the Excel import template",
    description=(
        "**Company admin / manager only.** An `.xlsx` file with the columns "
        "`email` and `full_name` and one example row. Fill it in and upload it "
        "to `POST /users/trainees/import`."
    ),
    response_class=Response,
    responses={
        200: {
            "description": "Excel template",
            "content": {_XLSX_MEDIA_TYPE: {}},
        },
        **_STAFF_ERRORS,
    },
)
async def download_import_template(ctx: _OrgStaff):
    return Response(
        content=service.build_import_template(),
        media_type=_XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": 'attachment; filename="usus-trainees-template.xlsx"'
        },
    )


@router.post(
    "/trainees/import",
    response_model=BulkTraineeResult,
    status_code=status.HTTP_201_CREATED,
    summary="Add many trainees from an Excel or CSV file",
    description=(
        "**Company admin / manager only.** Upload an **Excel (.xlsx)** file "
        "(first sheet is read) or a **CSV**, max 2 MB and "
        f"{MAX_BULK_TRAINEES} trainees.\n\n"
        "The first row must be headers:\n"
        "- `email` — required (also accepted: `Email Address`, `E-mail`)\n"
        "- `full_name` — optional (also accepted: `Full Name`, `Name`)\n\n"
        "Blank rows are ignored. Invalid emails, duplicates and already-registered "
        "emails are returned in `skipped`; everyone else is created and emailed "
        "an invite. Get a ready-made file from `GET /users/trainees/import-template`."
    ),
    responses={
        **_STAFF_ERRORS,
        400: _error(
            "Unsupported or unreadable file, missing email column, or too many rows",
            "The first row must contain an 'email' column header",
        ),
        413: _error("File is larger than 2 MB", "File is larger than 2 MB"),
    },
)
async def import_trainees(
    ctx: _OrgStaff,
    db: Annotated[AsyncSession, Depends(get_db)],
    background_tasks: BackgroundTasks,
    file: Annotated[UploadFile, File(description="The trainee list (.xlsx or .csv)")],
    team_id: Annotated[
        list[UUID], Query(description="Teams to add every trainee to")
    ] = [],
):
    tenant_id = _tenant_of(ctx)
    team_ids = await _check_teams(db, tenant_id, team_id)
    content = await file.read(_MAX_UPLOAD_BYTES + 1)
    if len(content) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="File is larger than 2 MB",
        )

    try:
        entries, invalid = service.parse_trainee_file(file.filename or "", content)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    created, skipped = await service.add_trainees(db, tenant_id, entries)
    await teams_service.add_members(db, tenant_id, team_ids, [u.id for u in created])
    _schedule_invites(background_tasks, [u.id for u in created])
    await billing.sync_seats(db, tenant_id)
    return BulkTraineeResult(created=created, skipped=invalid + skipped)


@router.post(
    "/{user_id}/resend-invite",
    response_model=InviteResendResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Resend a user's invite (or reset their password)",
    description=(
        "**Company admin / manager only.** Generates a new temporary password, "
        "emails it, and requires the user to change it at next sign-in. Any "
        "previous password stops working.\n\n"
        "Use it when an invite email failed (`invite_sent_at` is null) or someone "
        "forgot their password. Managers can do this for trainees; company "
        "admins for anyone in the organization."
    ),
    responses={
        **_STAFF_ERRORS,
        404: _error("No such user that you can manage", "User not found"),
    },
)
async def resend_invite(
    user_id: UUID,
    ctx: _OrgStaff,
    db: Annotated[AsyncSession, Depends(get_db)],
    background_tasks: BackgroundTasks,
):
    user = await _managed_user(db, ctx, user_id)

    _schedule_invites(background_tasks, [user.id])
    return InviteResendResponse(status="sending", email=user.email)


@router.patch(
    "/{user_id}",
    response_model=OrgUserRead,
    summary="Edit, deactivate or change the role of a user",
    description=(
        "Send only the fields you want to change.\n\n"
        "- **Company admins** can edit anyone in their organization, including "
        "changing roles.\n"
        "- **Managers** can edit and deactivate trainees, but cannot change "
        "roles.\n\n"
        "Deactivating takes effect immediately and keeps all of the user's "
        "training history. You cannot deactivate yourself, change your own role, "
        "or remove an organization's last active company admin."
    ),
    responses={
        **_STAFF_ERRORS,
        400: _error(
            "Trying to deactivate yourself or change your own role",
            "You cannot deactivate yourself",
        ),
        404: _error("No such user that you can manage", "User not found"),
        409: _error(
            "Would leave the organization without an active company admin",
            "An organization needs at least one active company admin",
        ),
    },
)
async def update_user(
    user_id: UUID,
    body: OrgUserUpdate,
    ctx: _OrgStaff,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user = await _managed_user(db, ctx, user_id)
    changes = body.model_dump(exclude_unset=True)
    new_role = changes.get("role")
    deactivating = changes.get("is_active") is False

    if user.id == ctx.user_id:
        if deactivating:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You cannot deactivate yourself",
            )
        if new_role is not None and new_role.value != user.role:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You cannot change your own role",
            )

    if new_role is not None and new_role.value != user.role:
        if ctx.role == UserRole.MANAGER:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Managers cannot change roles",
            )

    losing_admin = user.role == UserRole.COMPANY_ADMIN.value and (
        deactivating
        or (new_role is not None and new_role.value != UserRole.COMPANY_ADMIN.value)
    )
    if losing_admin and not await service.has_other_active_admin(db, user):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An organization needs at least one active company admin",
        )

    if "full_name" in changes:
        user.full_name = (changes["full_name"] or "").strip() or None
    if new_role is not None:
        user.role = new_role.value
    if changes.get("is_active") is not None:
        user.is_active = changes["is_active"]

    db.add(user)
    await db.commit()
    await db.refresh(user)
    if new_role is not None or "is_active" in changes:
        await billing.sync_seats(db, user.tenant_id)
    return user

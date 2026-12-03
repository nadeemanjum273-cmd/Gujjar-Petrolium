"""
Admin Staff & Fueler Account Management Endpoints.
Allows Manager / Admin to list and create Fueler / Staff login accounts.
"""

from typing import List
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.core.constants import UserRole
from app.core.security import require_manager
from app.schemas.common import APIResponse
from app.services.auth_service import auth_service

router = APIRouter(prefix="/admin/staff", tags=["Admin Staff"])
public_router = APIRouter(prefix="/api/admin/staff", tags=["Admin Staff"])


class StaffAccountResponse(BaseModel):
    user_id: str
    username: str
    name: str
    role: str
    is_active: bool = True


class CreateStaffAccountRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=40)
    name: str = Field(..., min_length=2, max_length=80)
    password: str = Field(..., min_length=6, max_length=100)
    role: UserRole = Field(default=UserRole.FUELER)


def _list_staff_handler() -> APIResponse[List[StaffAccountResponse]]:
    users = [StaffAccountResponse(**u) for u in auth_service.list_users()]
    return APIResponse(data=users)


def _create_staff_handler(
    payload: CreateStaffAccountRequest,
    manager: dict,
) -> APIResponse[StaffAccountResponse]:
    try:
        created = auth_service.create_staff_user(
            username=payload.username,
            name=payload.name,
            password=payload.password,
            role=payload.role,
            actor_name=manager.get("name", "Muhammad Asad"),
        )
        return APIResponse(
            message=f"{payload.role.value} account '{created['username']}' created",
            message_ur=f"نیا اکاؤنٹ '{created['username']}' ({payload.role.value}) کامیابی سے بن گیا",
            data=StaffAccountResponse(**created),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("", response_model=APIResponse[List[StaffAccountResponse]])
def list_staff_v1(manager: dict = Depends(require_manager)) -> APIResponse[List[StaffAccountResponse]]:
    """List staff & fueler accounts (/api/v1/admin/staff)."""
    return _list_staff_handler()


@router.post("", response_model=APIResponse[StaffAccountResponse], status_code=status.HTTP_201_CREATED)
def create_staff_v1(
    payload: CreateStaffAccountRequest,
    manager: dict = Depends(require_manager),
) -> APIResponse[StaffAccountResponse]:
    """Create a new Fueler or Staff account (/api/v1/admin/staff)."""
    return _create_staff_handler(payload, manager)


@public_router.get("", response_model=APIResponse[List[StaffAccountResponse]])
def list_staff_public(manager: dict = Depends(require_manager)) -> APIResponse[List[StaffAccountResponse]]:
    """List staff & fueler accounts (/api/admin/staff)."""
    return _list_staff_handler()


@public_router.post("", response_model=APIResponse[StaffAccountResponse], status_code=status.HTTP_201_CREATED)
def create_staff_public(
    payload: CreateStaffAccountRequest,
    manager: dict = Depends(require_manager),
) -> APIResponse[StaffAccountResponse]:
    """Create a new Fueler or Staff account (/api/admin/staff)."""
    return _create_staff_handler(payload, manager)

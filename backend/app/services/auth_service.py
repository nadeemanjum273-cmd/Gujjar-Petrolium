"""
Authentication Service for Gujjar Petrolium Kot Gujjran.
Handles password verification with PBKDF2, brute-force lockout, JWT tokens,
user directory, and security audit events.
"""

from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List
from fastapi import HTTPException, status

from app.core.config import settings
from app.core.constants import UserRole, AuditAction
from app.core.security import (
    hash_password,
    verify_password,
    create_access_token,
    decode_access_token,
    check_brute_force_lockout,
    record_failed_login_attempt,
    reset_failed_login_attempts,
)
from app.services.audit_service import audit_service


class AuthService:
    def __init__(self):
        # Initial user directory with hashed passwords (PBKDF2-HMAC-SHA256)
        self._users: Dict[str, dict] = {
            settings.MANAGER_USERNAME.lower(): {
                "user_id": "USR-001",
                "username": settings.MANAGER_USERNAME,
                "name": settings.MANAGER_NAME,
                "role": UserRole.MANAGER,
                "password_hash": hash_password(settings.MANAGER_PASSWORD),
                "is_active": True,
            },
            settings.STAFF_USERNAME.lower(): {
                "user_id": "USR-002",
                "username": settings.STAFF_USERNAME,
                "name": "Kot Gujjran Operator",
                "role": UserRole.STAFF,
                "password_hash": hash_password(settings.STAFF_PASSWORD),
                "is_active": True,
            },
            settings.FUELER_USERNAME.lower(): {
                "user_id": "USR-004",
                "username": settings.FUELER_USERNAME,
                "name": "Pump Fueler Boy",
                "role": UserRole.FUELER,
                "password_hash": hash_password(settings.FUELER_PASSWORD),
                "is_active": True,
            },
            settings.VIEWER_USERNAME.lower(): {
                "user_id": "USR-003",
                "username": settings.VIEWER_USERNAME,
                "name": "Audit Observer",
                "role": UserRole.READ_ONLY,
                "password_hash": hash_password(settings.VIEWER_PASSWORD),
                "is_active": True,
            },
        }
        self._sheet_users_loaded = False

    def _sync_sheet_users(self) -> None:
        if self._sheet_users_loaded:
            return
        try:
            from app.services.sheets import sheets_service
            if sheets_service._spreadsheet is None and not sheets_service.is_mock:
                return
            for row in sheets_service.read_staff_users():
                uname_key = row["username"].strip().lower()
                if not uname_key or not row.get("password_hash"):
                    continue
                try:
                    role_enum = UserRole(row["role"])
                except Exception:
                    role_enum = UserRole.FUELER
                self._users[uname_key] = {
                    "user_id": row["user_id"] or f"USR-{len(self._users) + 1:03d}",
                    "username": row["username"],
                    "name": row["name"] or row["username"],
                    "role": role_enum,
                    "password_hash": row["password_hash"],
                    "is_active": row["is_active"],
                }
            self._sheet_users_loaded = True
        except Exception:
            pass

    def list_users(self) -> List[dict]:
        """List all configured staff, fueler, and manager accounts (without password hashes)."""
        self._sync_sheet_users()
        return [
            {
                "user_id": u["user_id"],
                "username": u["username"],
                "name": u["name"],
                "role": u["role"].value if hasattr(u["role"], "value") else str(u["role"]),
                "is_active": bool(u.get("is_active", True)),
            }
            for u in self._users.values()
        ]

    def create_staff_user(
        self,
        username: str,
        name: str,
        password: str,
        role: UserRole = UserRole.FUELER,
        actor_name: str = "Muhammad Asad",
    ) -> dict:
        """Create a new Fueler/Staff user account and persist to Staff_Users sheet."""
        self._sync_sheet_users()
        clean_username = (username or "").strip().lower()
        if not clean_username or len(clean_username) < 3:
            raise ValueError("Username must be at least 3 characters.")
        if clean_username in self._users:
            raise ValueError(f"Username '{clean_username}' already exists.")

        user_id = f"USR-{len(self._users) + 1:03d}"
        password_hash = hash_password(password)
        now_iso = datetime.now(timezone.utc).isoformat()
        new_user = {
            "user_id": user_id,
            "username": clean_username,
            "name": name.strip(),
            "role": role,
            "password_hash": password_hash,
            "is_active": True,
            "created_at": now_iso,
        }
        self._users[clean_username] = new_user

        try:
            from app.services.sheets import sheets_service
            sheets_service.append_staff_user({
                **new_user,
                "role": role.value,
            })
        except Exception as exc:
            # Keep in-memory account if sheet write skipped in isolated unit tests
            pass

        audit_service.log_event(
            action=AuditAction.CREATE,
            entity_type="STAFF_USER",
            entity_id=user_id,
            actor_name=actor_name,
            actor_role="MANAGER",
            details=f"Created {role.value} account '{clean_username}' ({name.strip()})",
            details_ur=f"نیا {role.value} اکاؤنٹ '{clean_username}' ({name.strip()}) بنایا گیا",
        )
        return {
            "user_id": user_id,
            "username": clean_username,
            "name": name.strip(),
            "role": role.value,
            "is_active": True,
        }

    def authenticate_user(
        self,
        username: str,
        password: str,
        ip_address: Optional[str] = None,
    ) -> dict:
        """
        Authenticates credentials against the user store.
        Applies brute-force lockout checks and logs security audit events.
        """
        self._sync_sheet_users()
        clean_user = (username or "").strip().lower()
        brute_key = f"{clean_user}:{ip_address or '0.0.0.0'}"

        # 1. Check brute force lockout
        check_brute_force_lockout(brute_key)

        user = self._users.get(clean_user)
        if not user or not user.get("is_active"):
            record_failed_login_attempt(brute_key)
            audit_service.log_auth_event(
                action=AuditAction.LOGIN_FAILED,
                username=username,
                role="UNKNOWN",
                success=False,
                ip_address=ip_address,
                reason="User not found or inactive",
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # 2. Verify password
        if not verify_password(password, user["password_hash"]):
            record_failed_login_attempt(brute_key)
            audit_service.log_auth_event(
                action=AuditAction.LOGIN_FAILED,
                username=user["username"],
                role=user["role"].value,
                success=False,
                ip_address=ip_address,
                reason="Incorrect password",
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # 3. Successful login - clear lockout tracker
        reset_failed_login_attempts(brute_key)

        # 4. Generate JWT token
        token_data = {
            "sub": user["user_id"],
            "username": user["username"],
            "name": user["name"],
            "role": user["role"].value,
        }
        token = create_access_token(token_data)

        # 5. Record audit event
        audit_service.log_auth_event(
            action=AuditAction.LOGIN,
            username=user["username"],
            role=user["role"].value,
            success=True,
            ip_address=ip_address,
            reason="Successful authentication",
        )

        return {
            "access_token": token,
            "token_type": "bearer",
            "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            "user": {
                "id": user["user_id"],
                "username": user["username"],
                "name": user["name"],
                "role": user["role"].value,
            },
        }

    def logout_user(self, username: str, role: str, ip_address: Optional[str] = None):
        audit_service.log_auth_event(
            action=AuditAction.LOGOUT,
            username=username,
            role=role,
            success=True,
            ip_address=ip_address,
            reason="User initiated logout",
        )

    def get_user_by_username(self, username: str) -> Optional[dict]:
        self._sync_sheet_users()
        return self._users.get((username or "").strip().lower())


auth_service = AuthService()

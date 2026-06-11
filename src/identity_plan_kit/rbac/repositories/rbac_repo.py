"""RBAC repository for data access."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from identity_plan_kit.rbac.domain.entities import Permission, PermissionType, Role
from identity_plan_kit.rbac.models.permission import PermissionModel
from identity_plan_kit.rbac.models.role import RoleModel
from identity_plan_kit.rbac.models.role_permission import RolePermissionModel
from identity_plan_kit.shared.exceptions import ConflictError
from identity_plan_kit.shared.logging import get_logger
from identity_plan_kit.shared.repository import BaseRepository

logger = get_logger(__name__)


class RBACRepository(BaseRepository[RoleModel, Role]):
    """Repository for RBAC data access (roles, permissions, role_permissions)."""

    _model_class: type[RoleModel] = RoleModel
    _entity_class: type[Role] = Role

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def get_role_by_id(self, role_id: UUID) -> Role | None:
        """Get role by ID with permissions, or None if not found."""
        stmt = (
            select(RoleModel)
            .options(
                selectinload(RoleModel.permissions).selectinload(RolePermissionModel.permission)
            )
            .where(RoleModel.id == role_id)
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()

        if model is None:
            return None

        return self._role_to_entity(model)

    async def get_role_by_code(self, code: str) -> Role | None:
        """Get role by code with permissions, or None if not found."""
        stmt = (
            select(RoleModel)
            .options(
                selectinload(RoleModel.permissions).selectinload(RolePermissionModel.permission)
            )
            .where(RoleModel.code == code)
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()

        if model is None:
            return None

        return self._role_to_entity(model)

    async def get_role_permissions(self, role_id: UUID) -> set[str]:
        """
        Get all role-type permission codes for a role.

        Filters by `PermissionType.ROLE` so plan-type permissions accidentally
        linked to a role are never returned via the role grant path.
        """
        stmt = (
            select(PermissionModel.code)
            .join(RolePermissionModel, RolePermissionModel.permission_id == PermissionModel.id)
            .where(
                RolePermissionModel.role_id == role_id,
                PermissionModel.type == PermissionType.ROLE.value,
            )
        )
        result = await self._session.execute(stmt)
        return {row[0] for row in result.fetchall()}

    async def get_permission_by_code(self, code: str) -> Permission | None:
        """Get permission by code, or None if not found."""
        stmt = select(PermissionModel).where(PermissionModel.code == code)
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()

        if model is None:
            return None

        return self._permission_to_entity(model)

    async def get_all_roles(self) -> list[Role]:
        """Get all roles with permissions."""
        stmt = (
            select(RoleModel)
            .options(
                selectinload(RoleModel.permissions).selectinload(RolePermissionModel.permission)
            )
            .order_by(RoleModel.id)
        )
        result = await self._session.execute(stmt)
        models = result.scalars().all()

        return [self._role_to_entity(m) for m in models]

    async def ensure_role_exists(self, code: str, name: str) -> None:
        """
        Idempotently seed a role (atomic get-or-create, insert-only).

        Uses ``INSERT ... ON CONFLICT (code) DO NOTHING`` so it is safe to call
        on every startup and against databases that already contain the row
        (whether from a prior boot, an Alembic migration, or manual setup).
        Column defaults (UUID7 id, timestamps) are applied by the ORM.
        """
        stmt = (
            pg_insert(RoleModel)
            .values(code=code, name=name)
            .on_conflict_do_nothing(index_elements=["code"])
        )
        await self._session.execute(stmt)

    async def create_role(self, code: str, name: str) -> Role:
        """Create a new role. Raises ConflictError on duplicate code."""
        model = RoleModel(code=code, name=name)
        self._session.add(model)
        try:
            await self._session.flush()
        except IntegrityError as e:
            raise ConflictError(
                message="Role with this code already exists",
                details={"code": code},
            ) from e

        logger.info("role_created", role_id=str(model.id), code=code)

        return Role(id=model.id, code=model.code, name=model.name)

    async def create_permission(self, code: str, type: PermissionType) -> Permission:
        """Create a new permission. Raises ConflictError on duplicate code."""
        model = PermissionModel(code=code, type=type.value)
        self._session.add(model)
        try:
            await self._session.flush()
        except IntegrityError as e:
            raise ConflictError(
                message="Permission with this code already exists",
                details={"code": code},
            ) from e

        logger.info("permission_created", permission_id=str(model.id), code=code)

        return Permission(id=model.id, code=model.code, type=type)

    async def assign_permission_to_role(
        self,
        role_id: UUID,
        permission_id: UUID,
    ) -> None:
        """Assign a permission to a role. Raises ConflictError if already assigned."""
        model = RolePermissionModel(role_id=role_id, permission_id=permission_id)
        self._session.add(model)
        try:
            await self._session.flush()
        except IntegrityError as e:
            raise ConflictError(
                message="Permission already assigned to role",
                details={"role_id": str(role_id), "permission_id": str(permission_id)},
            ) from e

        logger.info(
            "permission_assigned",
            role_id=str(role_id),
            permission_id=str(permission_id),
        )

    def _role_to_entity(self, model: RoleModel) -> Role:
        """Convert role model to entity."""
        permissions = {rp.permission.code for rp in model.permissions if rp.permission is not None}
        return Role(
            id=model.id,
            code=model.code,
            name=model.name,
            permissions=permissions,
        )

    def _permission_to_entity(self, model: PermissionModel) -> Permission:
        """Convert permission model to entity."""
        return Permission(
            id=model.id,
            code=model.code,
            type=PermissionType(model.type),
        )

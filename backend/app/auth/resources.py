"""Authoritative resource access resolution for account-owned data."""

from __future__ import annotations

from enum import StrEnum

from .admin_scopes_repository import AdminScopeRepository
from .models import (
    UNSCOPED_ADMIN,
    AccountRole,
    AccountType,
    AdminScope,
    ResourceRecord,
    ResourceType,
    UserRecord,
    is_at_least_admin,
)
from .resource_repository import ResourceRepository
from .policy import is_vendor_account

_RESOURCE_NOT_FOUND = "Resource not found"


class ResourceAccess(StrEnum):
    READ = "read"
    EDIT_KNOWLEDGE = "edit_knowledge"
    EDIT_SETTINGS = "edit_settings"
    MUTATE = "mutate"


class ResourceNotFoundError(LookupError):
    """Hide whether a resource is missing or belongs to another account."""

    def __init__(self) -> None:
        super().__init__(_RESOURCE_NOT_FOUND)


def is_unrestricted_admin(account: UserRecord) -> bool:
    """Whether an account bypasses grant checks entirely."""
    return (
        getattr(account, "account_type", AccountType.FORMAL) is AccountType.FORMAL
        and is_at_least_admin(account.role)
    )



def resolve_admin_scope(
    account: UserRecord,
    admin_scopes: AdminScopeRepository | None = None,
) -> AdminScope:
    """Load an administrator's ceiling; ROOT is never scoped.

    The repository is resolved from the shared runtime when the caller does
    not pass one. Defaulting to *enforcing* rather than to unscoped matters:
    a call site that forgets to thread the repository through must not
    silently regain unrestricted access. Runtime and repository failures
    propagate to abort access; test doubles must inject their repository.
    """
    if account.role is AccountRole.ROOT:
        return UNSCOPED_ADMIN
    if admin_scopes is None:
        # 函式內 import：runtime 會 import repositories，這裡在模組層 import
        # runtime 會讓 import 順序變脆弱。
        from .runtime import get_auth_runtime

        admin_scopes = get_auth_runtime().admin_scopes
    return admin_scopes.get(account.id)


def require_upload_project(
    account: UserRecord,
    project_id: str | None,
    admin_scopes: AdminScopeRepository | None = None,
) -> None:
    """A scoped administrator must place what it uploads in a project.

    沒指定專案的素材會變成全域素材，受限管理員之後也改不了、刪不掉。
    """
    if not project_id and resolve_admin_scope(account, admin_scopes).scoped:
        raise PermissionError("scoped administrators must upload into a project")


def ensure_admin_may_change(
    account: UserRecord,
    resources: ResourceRepository,
    resource_type: ResourceType,
    resource_id: str,
    admin_scopes: AdminScopeRepository | None = None,
) -> None:
    """Refuse a scoped administrator's change to an asset no project of it owns.

    Raises ResourceNotFoundError so a refused asset reads as missing. ROOT and
    unscoped administrators pass without a resource row, so files on disk that
    were never registered stay manageable.
    """
    scope = resolve_admin_scope(account, admin_scopes)
    if not scope.scoped:
        return
    # 上限給的是「能用」；改名、刪除會波及所有用到它的專案，所以要看素材
    # 屬於哪個專案。全域素材與別的專案的素材，受限管理員只能用、不能動。
    record = resources.get(resource_type, resource_id)
    owner_project = record.owner_project_id if record else None
    if not owner_project or not scope.allows(ResourceType.PROJECT, owner_project):
        raise ResourceNotFoundError


def resolve_resource(
    resources: ResourceRepository,
    account: UserRecord,
    resource_type: ResourceType,
    resource_id: str,
    *,
    access: ResourceAccess = ResourceAccess.READ,
    admin_scopes: AdminScopeRepository | None = None,
) -> ResourceRecord:
    """Resolve one accessible resource without disclosing foreign IDs."""
    record = resources.get(resource_type, resource_id)
    if record is None:
        raise ResourceNotFoundError

    if is_unrestricted_admin(account):
        scope = resolve_admin_scope(account, admin_scopes)
        if scope.allows(resource_type, resource_id):
            return record
        # 超出 ROOT 指派範圍的資源，對這個 admin 而言等同不存在——與其他
        # 越權情境回報一致，不洩漏「存在但不給你」這件事。
        raise ResourceNotFoundError
    vendor_project = resource_type is ResourceType.PROJECT and is_vendor_account(account)
    if vendor_project and record.vendor_name != account.vendor_name:
        raise ResourceNotFoundError
    if not vendor_project and record.owner_user_id == account.id:
        return record
    if access is ResourceAccess.READ and resources.has_grant(
        account.id, resource_type, resource_id,
    ):
        return record
    if resource_type is ResourceType.PROJECT:
        if access is ResourceAccess.EDIT_KNOWLEDGE and resources.has_grant(
            account.id, resource_type, resource_id, project_write="edit_knowledge",
        ):
            return record
        if access is ResourceAccess.EDIT_SETTINGS and not vendor_project and resources.has_grant(
            account.id, resource_type, resource_id, project_write="edit_settings",
        ):
            return record
    raise ResourceNotFoundError


def list_accessible_resources(
    resources: ResourceRepository,
    account: UserRecord,
    resource_type: ResourceType,
    *,
    admin_scopes: AdminScopeRepository | None = None,
) -> list[ResourceRecord]:
    """List resources visible to an account using the same resolver rules."""
    if is_unrestricted_admin(account):
        records = resources.list_by_type(resource_type)
        scope = resolve_admin_scope(account, admin_scopes)
        if scope.scoped:
            allowed = scope.resource_ids(resource_type)
            return [record for record in records if record.resource_id in allowed]
        return records
    if resource_type is ResourceType.PROJECT and is_vendor_account(account):
        return resources.list_accessible(
            account.id, resource_type=resource_type, vendor_name=account.vendor_name,
        )
    return resources.list_accessible(account.id, resource_type=resource_type)

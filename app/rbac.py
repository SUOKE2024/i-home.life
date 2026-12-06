from fastapi import Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.database import get_db
from app.models.user import User
from app.models.project import Project
from app.models.permission import RolePermission
from app.models.project_member import MEMBER_ROLES, ProjectMember
from app.auth import get_current_user


class RoleChecker:
    """基于角色的访问检查（兼容旧接口）"""

    def __init__(self, allowed_roles: list[str]):
        self.allowed_roles = allowed_roles

    async def __call__(self, current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in self.allowed_roles:
            if current_user.role == "contractor" and "contractor" in self.allowed_roles:
                return current_user
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"角色 {current_user.role} 无权执行此操作。需要: {', '.join(self.allowed_roles)}",
            )
        return current_user


# 预置角色检查器（兼容旧代码）
allow_homeowner = RoleChecker(["homeowner", "designer", "admin"])
allow_designer = RoleChecker(["designer", "admin"])
allow_admin = RoleChecker(["admin"])
allow_any = RoleChecker(["homeowner", "designer", "contractor", "supplier", "admin"])

# 别名（兼容 harness_api 的导入命名）
require_admin = allow_admin


class PermissionChecker:
    """基于权限码的细粒度访问检查（默认映射兜底 + DB 角色权限表可增删）。

    判定顺序：admin 直通 → DB `RolePermission` 行命中 → `DEFAULT_ROLE_PERMISSIONS`
    默认映射命中（平台基线，无需 seed 即可用）→ 403。

    Usage::
        require_manage_users = PermissionChecker("user:manage")
        @router.get("/users", dependencies=[Depends(require_manage_users)])
    """

    def __init__(self, permission_code: str):
        self.permission_code = permission_code

    async def __call__(
        self,
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> User:
        # admin 角色拥有所有权限
        if current_user.role == "admin":
            return current_user

        # 1) 角色权限表（管理员可经 /admin/roles/{role}/permissions 动态调整）
        result = await db.execute(
            select(RolePermission).where(
                RolePermission.role == current_user.role,
                RolePermission.permission_code == self.permission_code,
            )
        )
        if result.scalar_one_or_none() is not None:
            return current_user

        # 2) 平台默认权限映射兜底（无需 seed；DB 行优先级更高可覆盖）
        if self.permission_code in DEFAULT_ROLE_PERMISSIONS.get(current_user.role, []):
            return current_user

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"角色 {current_user.role} 无权限执行此操作（需要: {self.permission_code}）",
        )


async def verify_project_access(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Project:
    """验证项目访问权限：admin 或项目 owner"""
    result = await db.execute(select(Project).where(Project.id == project_id))
    project: Project | None = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在")

    if current_user.role == "admin":
        return project

    if project.owner_id == current_user.id:
        return project

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="无权访问此项目",
    )


async def authorize_project_socket(
    db: AsyncSession, user_id: str, project_id: str,
) -> tuple[str | None, int, str]:
    """WebSocket 项目鉴权：admin 或项目 owner（与 verify_project_access 同语义）。

    角色与账户状态取库内当前值——不读令牌 role claim（改角色不撤销在途令牌），
    也不读 get_current_user 的 30s 进程内用户缓存。
    返回 (库内角色, 0, "")；拒绝时返回 (None, 关闭码, 原因)。
    """
    user: User | None = (
        await db.execute(select(User).where(User.id == user_id))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        return None, 4001, "用户不存在或已禁用"

    project: Project | None = (
        await db.execute(select(Project).where(Project.id == project_id))
    ).scalar_one_or_none()
    if project is None:
        return None, 4004, "项目不存在"

    if user.role != "admin" and project.owner_id != user.id:
        return None, 4003, "无权访问此项目"
    return user.role, 0, ""


async def verify_project_chat_access(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Project:
    """验证项目聊天访问权限：admin / owner / 该项目成员（F40 三方协作）

    语义与 verify_project_collaborator_access 完全一致（直接委托），
    保留本别名仅为兼容既有 chat 端点调用点。
    """
    return await verify_project_collaborator_access(project_id, current_user, db)


async def is_project_member(db: AsyncSession, project_id: str, user_id: str) -> bool:
    """判定用户是否为该项目的显式成员（project_members 表）。

    协作类访问的唯一授权依据（见 verify_project_collaborator_access 的说明）。
    """
    result = await db.execute(
        select(ProjectMember.id)
        .where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == user_id,
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def verify_project_collaborator_access(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Project:
    """验证项目协作访问权限：admin / owner / **该项目成员**

    chat、文件共享、设计查看等协作场景使用此函数。

    安全修复（2026-09-24 生产交叉验证 C-01，Critical）：
      此前判定为「角色 ∈ {designer, contractor, supplier} 即放行」，**完全不校验该用户
      与该项目是否存在成员关系**，而全库并无任何「用户 ↔ 项目」关系实体 → 等价于
      「任何协作角色可访问全平台任意项目」。生产实测：供应商令牌（与目标项目无任何关联）
      读 ``/api/feed/{project_id}`` 返回 200，泄漏预算逐项材料单价与结算金额
      （total/paid/balance）；同根因波及 9 个 API 模块。

      现改为**必须存在 ``project_members`` 显式成员记录**。空表时非 owner / 非 admin
      一律 403 —— 这是有意的安全收严：协作前需先经成员管理端点授权
      （``POST /api/projects/{project_id}/members``）。

    与 ``verify_project_access`` 的区别：
      - ``verify_project_access``：仅 admin + owner（财务/采购/结算等敏感端点用）
      - 本函数：在 admin + owner 之上，额外放行**已授权的项目成员**（协作类端点用）
    """
    result = await db.execute(select(Project).where(Project.id == project_id))
    project: Project | None = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在")

    if current_user.role == "admin":
        return project

    if project.owner_id == current_user.id:
        return project

    # F40 三方协作：要求「协作角色」且「存在显式成员关系」，两者缺一不可。
    # 角色集合与 app/models/project_member.MEMBER_ROLES 及 chk_project_member_role
    # 约束逐字一致，改任一处须三处同步。
    if current_user.role in MEMBER_ROLES and await is_project_member(db, project_id, current_user.id):
        return project

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="无权访问此项目（非项目所有者或已授权成员）",
    )


# ── 预设权限检查器（按资源 + 操作命名） ──

# 用户管理
require_user_read = PermissionChecker("user:read")
require_user_write = PermissionChecker("user:write")
require_user_manage = PermissionChecker("user:manage")

# 项目管理
require_project_manage = PermissionChecker("project:manage")

# 材料管理
require_material_read = PermissionChecker("material:read")
require_material_write = PermissionChecker("material:write")

# 平台管理
require_platform_manage = PermissionChecker("platform:manage")


# ── 默认权限定义 ──

DEFAULT_PERMISSIONS = [
    # 用户管理
    {"code": "user:read", "name": "查看用户", "resource": "user", "action": "read", "description": "查看用户列表和基本信息"},
    {"code": "user:write", "name": "修改用户", "resource": "user", "action": "write", "description": "修改用户角色和状态"},
    {"code": "user:manage", "name": "管理用户", "resource": "user", "action": "manage", "description": "完全管理用户（含删除）"},

    # 项目管理
    {"code": "project:read", "name": "查看项目", "resource": "project", "action": "read", "description": "查看所有项目"},
    {"code": "project:write", "name": "编辑项目", "resource": "project", "action": "write", "description": "编辑项目信息"},
    {"code": "project:manage", "name": "管理项目", "resource": "project", "action": "manage", "description": "完全管理项目（含删除）"},

    # 材料管理
    {"code": "material:read", "name": "查看材料", "resource": "material", "action": "read", "description": "查看材料库"},
    {"code": "material:write", "name": "编辑材料", "resource": "material", "action": "write", "description": "添加/编辑材料信息"},
    {"code": "material:manage", "name": "管理材料", "resource": "material", "action": "manage", "description": "完全管理材料库"},

    # 预算管理
    {"code": "budget:read", "name": "查看预算", "resource": "budget", "action": "read", "description": "查看项目预算"},
    {"code": "budget:write", "name": "编辑预算", "resource": "budget", "action": "write", "description": "创建/修改预算"},

    # 平台管理
    {"code": "platform:manage", "name": "平台管理", "resource": "platform",
     "action": "manage", "description": "平台统计、配置管理"},
    {"code": "platform:identity_review", "name": "身份认证审核", "resource": "platform",
     "action": "write", "description": "审核用户实名认证"},
    {"code": "platform:points_manage", "name": "积分管理", "resource": "platform",
     "action": "manage", "description": "管理积分规则和手动发放"},
]


# ── 默认角色-权限映射 ──

DEFAULT_ROLE_PERMISSIONS = {
    "admin": [
        # admin 实际不走权限表检查（hard-coded bypass），
        # 但保留映射以便权限列表查询时展示完整信息
        "user:read", "user:write", "user:manage",
        "project:read", "project:write", "project:manage",
        "material:read", "material:write", "material:manage",
        "budget:read", "budget:write",
        "platform:manage", "platform:identity_review", "platform:points_manage",
    ],
    "designer": [
        "project:read", "project:write",
        "material:read",
        "budget:read",
    ],
    "homeowner": [
        "project:read",
        "material:read",
        "budget:read",
    ],
    "contractor": [
        "project:read",
        "material:read",
        "budget:read",
    ],
    "supplier": [
        "project:read",
        "material:read", "material:write",
        "product:write",
        "order:read", "quote:write", "fulfillment:update", "settlement:read",
    ],
}


def get_default_permission_codes(role: str) -> list[str]:
    """角色默认权限码（平台基线，未含 DB 动态调整）"""
    return DEFAULT_ROLE_PERMISSIONS.get(role, [])


def get_all_permission_codes() -> list[str]:
    """全部已知权限码（admin 直通语义的展示全集）"""
    codes: list[str] = []
    for role_codes in DEFAULT_ROLE_PERMISSIONS.values():
        for code in role_codes:
            if code not in codes:
                codes.append(code)
    return codes


async def get_effective_permission_codes(db: AsyncSession, role: str) -> list[str]:
    """角色生效权限码 = 平台默认映射 ∪ DB 角色权限表（admin 返回全集）。

    供 /auth/me/permissions 菜单出口与前端导航过滤使用；DB 行可增删、
    默认映射恒为基线（无 seed 也可用）。
    """
    if role == "admin":
        return get_all_permission_codes()

    result = await db.execute(select(RolePermission).where(RolePermission.role == role))
    codes = [row.permission_code for row in result.scalars()]
    for code in DEFAULT_ROLE_PERMISSIONS.get(role, []):
        if code not in codes:
            codes.append(code)
    return sorted(codes)

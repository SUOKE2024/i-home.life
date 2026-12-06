"""管理后台 API — RBAC 用户管理、角色权限、平台统计"""

import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.config import get_settings
from app.database import get_db
from app.models.user import User
from app.models.permission import Permission
from app.models.audit_log import AuditLog
from app.rbac import (
    allow_admin,
    require_user_read,
    require_user_write,
    require_platform_manage,
    require_user_manage,
)

from app.schemas.user import UserResponse
from app.schemas.permission import (
    PermissionResponse,
    RolePermissionsFull,
    UpdateUserRoleRequest,
    UpdateUserStatusRequest,
    UpdateRolePermissionsRequest,
    PlatformStatsResponse,
)
from app.services.admin_service import (
    get_users,
    get_user_by_id,
    update_user_role as _svc_update_user_role,
    update_user_status as _svc_update_user_status,
    get_permissions,
    get_role_permissions as _svc_get_role_permissions,
    update_role_permissions as _svc_update_role_permissions,
    get_platform_stats as _svc_get_platform_stats,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["管理后台"])


# ── 用户管理 ──


@router.get("/users", response_model=list[UserResponse])
async def list_users(
    role: str | None = Query(None, description="按角色筛选"),
    is_active: bool | None = Query(None, description="按激活状态筛选"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(require_user_read),
    db: AsyncSession = Depends(get_db),
):
    """管理员查看用户列表（支持角色/状态筛选 + 分页）"""
    users = await get_users(db, role=role, is_active=is_active, skip=offset, limit=limit)
    return [UserResponse.model_validate(u) for u in users]


@router.get("/users/{user_id}", response_model=UserResponse)
async def get_user(
    user_id: str,
    current_user: User = Depends(require_user_read),
    db: AsyncSession = Depends(get_db),
):
    """管理员查看单个用户详情"""
    user = await get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    return UserResponse.model_validate(user)


@router.put("/users/{user_id}/role", response_model=UserResponse)
async def update_user_role(
    user_id: str,
    data: UpdateUserRoleRequest,
    current_user: User = Depends(require_user_write),
    db: AsyncSession = Depends(get_db),
):
    """管理员修改用户角色"""
    valid_roles = {"homeowner", "designer", "contractor", "supplier", "admin"}
    if data.role not in valid_roles:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"无效角色。有效角色: {', '.join(valid_roles)}",
        )

    # 防止权限提升：只有 admin 可以将用户提升为 admin 角色
    if data.role == "admin" and current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权将用户提升为管理员角色",
        )

    # 防止修改自己的角色
    if user_id == current_user.id and data.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="不能修改自己的角色",
        )

    user = await _svc_update_user_role(db, user_id, data.role, data.sub_role)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    # 改角色后清除用户缓存，否则 get_current_user 在 TTL 内仍返回旧角色
    from app.auth import invalidate_user_cache
    invalidate_user_cache(user.id)
    return UserResponse.model_validate(user)


@router.put("/users/{user_id}/status", response_model=UserResponse)
async def update_user_status(
    user_id: str,
    data: UpdateUserStatusRequest,
    current_user: User = Depends(require_user_manage),
    db: AsyncSession = Depends(get_db),
):
    """管理员启用/禁用用户"""
    if user_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="不能禁用自己的账户",
        )

    user = await _svc_update_user_status(db, user_id, data.is_active)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    # 性能优化（v1.1.12）：禁用/启用用户后清除用户缓存
    from app.auth import invalidate_user_cache
    invalidate_user_cache(user.id)
    return UserResponse.model_validate(user)


# ── 权限管理 ──


@router.get("/permissions", response_model=list[PermissionResponse])
async def list_permissions(
    resource: str | None = Query(None, description="按资源类型筛选"),
    current_user: User = Depends(allow_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员查看所有权限定义"""
    permissions = await get_permissions(db)
    if resource:
        permissions = [p for p in permissions if p.resource == resource]
    return [PermissionResponse.model_validate(p) for p in permissions]


@router.get("/roles/{role}/permissions", response_model=RolePermissionsFull)
async def get_role_permissions(
    role: str,
    current_user: User = Depends(allow_admin),
    db: AsyncSession = Depends(get_db),
):
    """查看某个角色的权限列表"""
    mappings = await _svc_get_role_permissions(db, role)
    return RolePermissionsFull(
        role=role,
        permissions=[m.permission_code for m in mappings],
    )


@router.put("/roles/{role}/permissions", response_model=RolePermissionsFull)
async def update_role_permissions(
    role: str,
    data: UpdateRolePermissionsRequest,
    current_user: User = Depends(allow_admin),
    db: AsyncSession = Depends(get_db),
):
    """管理员修改某个角色的权限（全量替换）"""
    valid_roles = {"homeowner", "designer", "contractor", "supplier", "admin"}
    if role not in valid_roles:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"无效角色。有效角色: {', '.join(valid_roles)}",
        )

    # 验证所有 permission_code 存在
    if data.permission_codes:
        result = await db.execute(
            select(Permission).where(Permission.code.in_(data.permission_codes))
        )
        existing_codes = {p.code for p in result.scalars().all()}
        invalid_codes = set(data.permission_codes) - existing_codes
        if invalid_codes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"无效权限码: {', '.join(invalid_codes)}",
            )

    await _svc_update_role_permissions(db, role, data.permission_codes)

    return RolePermissionsFull(role=role, permissions=data.permission_codes)


# ── 平台统计 ──


@router.get("/stats", response_model=PlatformStatsResponse)
async def get_platform_stats(
    current_user: User = Depends(require_platform_manage),
    db: AsyncSession = Depends(get_db),
):
    """管理员查看平台统计数据"""
    stats = await _svc_get_platform_stats(db)
    return PlatformStatsResponse(**stats)


# ── 审计日志 ──


@router.get("/audit-logs")
async def list_audit_logs(
    user_id: str | None = Query(None, description="按操作者 user_id 筛选"),
    action: str | None = Query(None, description="按操作类型筛选（CREATE/UPDATE/DELETE/LOGIN 等）"),
    resource_type: str | None = Query(None, description="按资源类型筛选"),
    start_date: datetime | None = Query(None, description="起始时间（ISO 8601，含）"),
    end_date: datetime | None = Query(None, description="结束时间（ISO 8601，含）"),
    skip: int = Query(default=0, ge=0, description="分页偏移量"),
    limit: int = Query(default=50, ge=1, le=200, description="每页数量，最大 200"),
    current_user: User = Depends(allow_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """管理员查询审计日志（支持过滤 + 分页）。

    需 admin 角色。返回 `{"items": [...], "total": N, "skip": ..., "limit": ...}`。
    """
    stmt = select(AuditLog)
    count_stmt = select(AuditLog.id)

    if user_id:
        stmt = stmt.where(AuditLog.user_id == user_id)
        count_stmt = count_stmt.where(AuditLog.user_id == user_id)
    if action:
        stmt = stmt.where(AuditLog.action == action)
        count_stmt = count_stmt.where(AuditLog.action == action)
    if resource_type:
        stmt = stmt.where(AuditLog.resource_type == resource_type)
        count_stmt = count_stmt.where(AuditLog.resource_type == resource_type)
    if start_date:
        stmt = stmt.where(AuditLog.created_at >= start_date)
        count_stmt = count_stmt.where(AuditLog.created_at >= start_date)
    if end_date:
        stmt = stmt.where(AuditLog.created_at <= end_date)
        count_stmt = count_stmt.where(AuditLog.created_at <= end_date)

    # 总数
    from sqlalchemy import func as sa_func
    total_result = await db.execute(select(sa_func.count()).select_from(count_stmt.subquery()))
    total = total_result.scalar() or 0

    # 分页查询
    stmt = stmt.order_by(AuditLog.created_at.desc()).offset(skip).limit(limit)
    result = await db.execute(stmt)
    items = result.scalars().all()

    return {
        "items": [
            {
                "id": item.id,
                "user_id": item.user_id,
                "action": item.action,
                "resource_type": item.resource_type,
                "resource_id": item.resource_id,
                "details": item.details,
                "request_ip": item.request_ip,
                "user_agent": item.user_agent,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
            for item in items
        ],
        "total": total,
        "skip": skip,
        "limit": limit,
    }


# ── P2: 每日运营简报（主动 Orchestrator，FC 定时触发器调用）──


@router.get("/daily-briefing")
async def get_daily_briefing(
    current_user: User = Depends(require_platform_manage),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """每日运营简报（受 business_ops_orchestrator_enabled 控制）

    聚合 GrowthAgent 功能使用率周报 + FinanceRecon 平台财务对账。
    阿里云 FC 定时触发器每日调用本端点生成简报（部署侧配置触发器 + invoker 鉴权，
    无 K8s/Cron）。子报告受各自 feature flag 控制
    （growth_agent_enabled / finance_recon_agent_enabled）。
    """
    from app.agents.orchestrator import OrchestratorAgent
    orch = OrchestratorAgent()
    try:
        briefing = await orch.generate_daily_briefing(db)
    finally:
        await orch.close()
    return briefing


@router.get("/supplier-daily-briefing")
async def get_supplier_daily_briefing(
    current_user: User = Depends(require_platform_manage),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """供应商每日经营简报（v1.15.6，受 supplier_daily_briefing_enabled 控制）

    聚合交付单状态分布 + 供应商生态（用户/供应商/产品）+ 托管资金统计
    + ProcurementAgent AI 经营建议（economy 档，best-effort 降级标注）。

    阿里云 FC 定时触发器复用 daily-briefing 的触发模式（部署侧配置触发器 +
    invoker 鉴权，无 K8s/Cron；目标 URL 为域名 443）。
    """
    from app.agents.orchestrator import OrchestratorAgent
    orch = OrchestratorAgent()
    try:
        briefing = await orch.generate_supplier_daily_briefing(db)
    finally:
        await orch.close()
    return briefing


@router.get("/projects/weekly-briefings")
async def batch_project_weekly_briefings(
    limit: int = Query(20, ge=1, le=100, description="单批最大项目数（成本控制）"),
    include_ai: bool = Query(False, description="是否生成 AI 周度建议（默认 False 省 LLM 成本）"),
    current_user: User = Depends(require_platform_manage),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """批量项目周报（v1.15.8，P2-3：Long-Horizon 周报 FC 批量主动推送）。

    遍历 active 项目，复用单项目周报的确定性聚合（六段数据逐段标注数据源）；
    默认 include_ai=False 只产出确定性数据段（零 LLM 成本），AI 建议走单项目
    端点按需生成。

    阿里云 FC 定时触发器复用 daily-briefing 的触发模式调用本端点（部署侧配置
    触发器 + invoker 鉴权，无 K8s/Cron；目标 URL 为域名 443）。
    """
    from app.agents.orchestrator import OrchestratorAgent
    from app.models.project import Project

    settings_local = get_settings()
    if not settings_local.project_weekly_briefing_enabled:
        return {
            "enabled": False,
            "note": "project_weekly_briefing_enabled=False",
            "projects": [],
            "total": 0,
            "succeeded": 0,
            "failed": 0,
        }

    result = await db.execute(
        select(Project)
        .where(Project.status == "active")
        .order_by(Project.updated_at.desc())
        .limit(limit)
    )
    projects = list(result.scalars().all())

    orch = OrchestratorAgent()
    items: list[dict] = []
    succeeded = failed = 0
    try:
        for project in projects:
            try:
                briefing = await orch.generate_project_weekly_briefing(
                    db, project.id, include_ai=include_ai,
                )
                briefing["owner_id"] = project.owner_id
                items.append(briefing)
                succeeded += 1
            except Exception as e:
                failed += 1
                logger.warning(
                    "admin.batch_weekly_briefing: project=%s failed: %s", project.id, e,
                )
                items.append({
                    "enabled": True,
                    "project_id": project.id,
                    "owner_id": project.owner_id,
                    "error": str(e),
                })
    finally:
        await orch.close()

    return {
        "enabled": True,
        "briefing_type": "project_weekly_batch",
        "include_ai": include_ai,
        "total": len(projects),
        "succeeded": succeeded,
        "failed": failed,
        "projects": items,
    }


@router.get("/agent-governance-audit")
async def get_agent_governance_audit(
    current_user: User = Depends(require_platform_manage),
) -> dict:
    """Agent 运行时治理安全审计（v1.12.x，OWASP Agentic Skills Top 10 对照）。

    只读确定性检查：将 2026 OWASP Agentic Skills Top 10 风险类别逐项映射到
    平台既有控制（posture/审批/Model Spec/PII 掩码/会话加密/工具防投毒等），
    输出 pass/warn/fail + 证据 + 整改建议。详见 app/services/agent_governance_audit.py。
    """
    from app.services.agent_governance_audit import run_governance_audit
    return run_governance_audit()


@router.get("/ai-service-provider-profile")
async def get_ai_service_provider_profile(
    current_user: User = Depends(require_platform_manage),
) -> dict:
    """AI 应用服务商能力档案（v1.17.4，工信厅科函〔2026〕414号 资源池材料底座）。

    只读确定性：按政策五类服务（咨询规划/交付实施/运营管理/安全治理/配套服务）
    组织平台确有代码证据的能力条目，证据由文件存在性确定性核验；治理证据复用
    run_governance_audit()（OWASP 10 项 + ATH 5 项），不重复实现。

    诚实红线：maturity_level 恒为 not_assessed（等级判定须第三方评估机构），
    disclaimer 恒带「非第三方认证结论，不构成资源池入库证明」。
    详见 app/services/ai_service_provider_profile.py。
    """
    if not get_settings().ai_service_provider_profile_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI 应用服务商能力档案未启用（ai_service_provider_profile_enabled=False）",
        )
    from app.services.ai_service_provider_profile import build_service_provider_profile
    return build_service_provider_profile()


@router.get("/skill-evolution")
async def run_skill_evolution(
    dry_run: bool = Query(
        False,
        description="true=只读诊断（簇计数/候选簇 shortfall），不蒸馏不评估（零 LLM 成本）",
    ),
    current_user: User = Depends(require_platform_manage),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """自进化周期触发（v1.14.1，2026-08-16 全景评估 P0 修复）。

    编排 Skill 蒸馏（Case 簇→DRAFT Skill）+ 三维质控（DRAFT→ACTIVE 晋升 /
    低质 archive）。此前 distill/evaluate 在生产代码零调用方（孤岛函数），
    蒸馏出的 Skill 永远无法进入注入链——本端点为其生产触发方。

    阿里云 FC 定时触发器可复用 daily-briefing 的触发模式调用本端点
    （周期建议每日/每周一次）。子阶段受各自 feature flag 控制
    （agent_skill_distillation_enabled / agent_skill_evolution_enabled），
    关闭时报告 skipped_reasons 诚实标注。

    2026-10-22：``dry_run=true`` 供控制台页面加载时只读诊断（确定性查询，
    不蒸馏、不评估、零 LLM 成本），页面按钮才触发完整周期。
    """
    from app.services.agent_skill_evolution_service import run_skill_evolution_cycle

    report = await run_skill_evolution_cycle(db, dry_run=dry_run)
    if not dry_run:
        await db.commit()
    return report

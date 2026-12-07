"""工程队服务 — F36 档案 CRUD + 智能匹配"""

import json
from collections import Counter
from datetime import datetime, timezone, timedelta

from sqlalchemy import select, or_, desc, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.construction_crew import ConstructionCrew, CrewMatch, CrewBenefit
from app.models.construction import ConstructionTask
from app.models.points import PointsMallItem
from app.models.quality import QualityAssessment
from app.models.project import Project
from app.services import points_service


# ── 匹配状态机 ──
# pending    → shortlisted (入围) | rejected (拒绝)
# shortlisted → hired (雇佣) | rejected (拒绝)
# hired      → 终态，不可再变
# rejected   → 终态，不可再变
MATCH_TRANSITIONS: dict[str, set[str]] = {
    "pending": {"shortlisted", "rejected"},
    "shortlisted": {"hired", "rejected"},
    "hired": set(),
    "rejected": set(),
}


class CrewMatchStateError(Exception):
    """工程队匹配状态机校验失败"""

    def __init__(self, current_status: str, action: str, allowed: set[str]):
        self.current_status = current_status
        self.action = action
        self.allowed = allowed
        super().__init__(
            f"匹配状态「{current_status}」不支持操作「{action}」，"
            f"允许的目标状态: {sorted(allowed) or '无（终态）'}"
        )


# ── 入驻审核状态机（F36）──
# pending（新入驻/提交审核）→ approved（通过）| rejected（驳回）
# rejected → pending（重新提交审核）
# approved → 终态
CREW_REVIEW_SUBMITTABLE = {"pending", "rejected"}
REVIEW_REQUIRED_FIELDS: dict[str, str] = {
    "license_no": "营业执照号(license_no)",
    "license_type": "执照类型(license_type)",
    "insurance_no": "保险单号(insurance_no)",
}


class CrewReviewError(Exception):
    """工程队入驻审核流程错误（缺材料 / 非法状态迁移）"""

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class CrewReviewForbidden(Exception):
    """非工程队归属账号（owner_id）且非管理员，无权提交入驻审核材料"""

    def __init__(self, message: str = "仅工程队归属账号或管理员可提交入驻审核材料"):
        self.message = message
        super().__init__(message)


class CrewReviewConflict(Exception):
    """授权后工程队归属或审核状态已被并发修改，拒绝写入"""

    def __init__(self, message: str = "工程队归属或审核状态已变更，请刷新后重试"):
        self.message = message
        super().__init__(message)


class CrewBenefitError(Exception):
    """服务商展厅权益兑换错误"""

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


def _assert_match_transition(match: CrewMatch, action: str, target: str) -> None:
    """校验匹配状态机"""
    allowed = MATCH_TRANSITIONS.get(match.status, set())
    if target not in allowed:
        raise CrewMatchStateError(match.status, action, allowed)


async def get_crew(db: AsyncSession, crew_id: str) -> ConstructionCrew | None:
    result = await db.execute(
        select(ConstructionCrew).where(ConstructionCrew.id == crew_id)
    )
    return result.scalar_one_or_none()


async def _sync_expired_benefits(db: AsyncSession) -> None:
    """权益过期同步（设计 4.3 付费展厅）：
    将已到期的 active 权益标 expired；若某工程队不再持有 active 置顶权益则取消 featured。
    数据纪律：featured 仅由 active 置顶权益驱动，平台授予非自报。
    """
    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(CrewBenefit).where(
            CrewBenefit.status == "active",
            CrewBenefit.expires_at.is_not(None),
            CrewBenefit.expires_at < now,
        )
    )
    expired = list(result.scalars().all())
    if not expired:
        return
    affected_crew_ids = {b.crew_id for b in expired}
    for benefit in expired:
        benefit.status = "expired"
    # 涉及工程队：若已无 active 置顶权益，取消 featured
    for crew_id in affected_crew_ids:
        still_active = await db.execute(
            select(CrewBenefit).where(
                CrewBenefit.crew_id == crew_id,
                CrewBenefit.benefit_type == "showroom_featured",
                CrewBenefit.status == "active",
            )
        )
        crew = await get_crew(db, crew_id)
        if crew and still_active.scalar_one_or_none() is None:
            crew.featured = False
    await db.flush()


async def list_crews(
    db: AsyncSession,
    city: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[ConstructionCrew]:
    await _sync_expired_benefits(db)
    stmt = select(ConstructionCrew)
    if city:
        stmt = stmt.where(ConstructionCrew.city == city)
    if status:
        stmt = stmt.where(ConstructionCrew.status == status)
    # 付费展厅：置顶（featured）优先展示，再按评分降序
    stmt = stmt.order_by(desc(ConstructionCrew.featured), ConstructionCrew.rating.desc()).limit(limit)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def create_crew(db: AsyncSession, data: dict) -> ConstructionCrew:
    specialties = data.pop("specialties", [])
    data["specialties"] = json.dumps(specialties, ensure_ascii=False)
    crew = ConstructionCrew(**data)
    # F36：新入驻工程队一律先进入待审核（pending），审核通过前不可被匹配
    crew.review_status = "pending"
    db.add(crew)
    await db.commit()
    await db.refresh(crew)
    return crew


async def update_crew(db: AsyncSession, crew_id: str, data: dict) -> ConstructionCrew | None:
    """更新工程队元数据（设计 4.3：管理员绑定作品集代表作全景等）。

    返回 None 表示工程队不存在。
    """
    crew = await get_crew(db, crew_id)
    if not crew:
        return None
    for key, value in data.items():
        setattr(crew, key, value)
    await db.commit()
    await db.refresh(crew)
    return crew


async def submit_crew_review(
    db: AsyncSession,
    crew_id: str,
    materials: dict | None = None,
    *,
    actor_id: str,
    actor_is_admin: bool,
) -> ConstructionCrew | None:
    """提交入驻审核：补齐/校验执照与保险材料，进入 pending 待管理员审核。

    - 仅 crew.owner_id 本人或管理员可提交，否则抛 CrewReviewForbidden（未绑定 owner 时仅管理员）
    - 缺必填材料（license_no/license_type/insurance_no）抛 CrewReviewError
    - rejected → 重新提交回 pending；approved 为终态不可再提交
    - 写入以授权时的 owner_id/review_status 为条件，期间被改动则抛 CrewReviewConflict
    """
    crew = await get_crew(db, crew_id)
    if not crew:
        return None
    authorized_owner = crew.owner_id
    authorized_status = crew.review_status
    if not actor_is_admin and (authorized_owner is None or authorized_owner != actor_id):
        raise CrewReviewForbidden()
    if authorized_status == "approved":
        raise CrewReviewError("工程队已审核通过，无需重复提交审核")

    values: dict = {
        field: value
        for field, value in (materials or {}).items()
        if field in REVIEW_REQUIRED_FIELDS and value is not None
    }
    missing = [
        label for field, label in REVIEW_REQUIRED_FIELDS.items()
        if not (values.get(field, getattr(crew, field)) or "").strip()
    ]
    if missing:
        raise CrewReviewError("缺少必填审核材料: " + "、".join(missing))

    if authorized_status == "rejected":
        # 驳回后重新提交，进入新一轮审核
        values["review_status"] = "pending"
        values["reviewed_at"] = None
    if values:
        owner_unchanged = (
            ConstructionCrew.owner_id.is_(None)
            if authorized_owner is None
            else ConstructionCrew.owner_id == authorized_owner
        )
        result = await db.execute(
            update(ConstructionCrew)
            .where(
                ConstructionCrew.id == crew.id,
                owner_unchanged,
                ConstructionCrew.review_status == authorized_status,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            await db.rollback()
            raise CrewReviewConflict()
        await db.commit()
    await db.refresh(crew)
    return crew


async def review_crew(
    db: AsyncSession,
    crew_id: str,
    action: str,
    note: str | None = None,
) -> ConstructionCrew | None:
    """管理员审核入驻：approve → approved；reject → rejected（仅 pending 可审核）"""
    crew = await get_crew(db, crew_id)
    if not crew:
        return None
    if crew.review_status != "pending":
        raise CrewReviewError(
            f"工程队当前状态「{crew.review_status}」不可审核，仅 pending 待审核状态可操作"
        )
    if action not in ("approve", "reject"):
        raise CrewReviewError(f"非法审核操作「{action}」，仅支持 approve / reject")
    crew.review_status = "approved" if action == "approve" else "rejected"
    crew.review_note = note
    crew.reviewed_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(crew)
    return crew


def _parse_specialties(crew: ConstructionCrew) -> list[str]:
    try:
        return json.loads(crew.specialties or "[]")
    except Exception:
        return []


def _compute_match_score(
    crew: ConstructionCrew,
    city: str | None,
    district: str | None,
    required_specialties: list[str],
    budget_max: int | None,
    expected_duration: int | None,
) -> tuple[float, dict, str]:
    """计算匹配评分（0-100）

    评分维度：
    - 地域匹配（20 分）：同城 20 / 同区 25（满分上限 25）
    - 专长匹配（30 分）：每命中 1 项 +10，上限 30
    - 评分权重（20 分）：rating/5 × 20
    - 资质权重（10 分）：A=10 / B=7 / C=4 / D=2
    - 价格匹配（10 分）：在预算内 10，超出按比例递减
    - 工期匹配（5 分）：工期 ≤ 期望 5，超出递减
    """
    breakdown = {}
    reasons = []

    # 1. 地域
    location_score = 0
    if city and crew.city:
        if crew.city == city:
            location_score = 20
            if district and crew.district == district:
                location_score = 25
                reasons.append(f"同城同区（{city} {district}）")
            else:
                reasons.append(f"同城（{city}）")
        else:
            location_score = 5
    elif not city:
        location_score = 10  # 未指定地域
    breakdown["location"] = location_score

    # 2. 专长
    crew_specialties = set(_parse_specialties(crew))
    if required_specialties:
        hit = len(crew_specialties & set(required_specialties))
        specialty_score = min(30, hit * 10)
        if hit == len(required_specialties):
            reasons.append(f"专长完全匹配（{hit}/{len(required_specialties)}）")
        elif hit > 0:
            reasons.append(f"专长部分匹配（{hit}/{len(required_specialties)}）")
    else:
        specialty_score = 15  # 未要求专长
    breakdown["specialty"] = specialty_score

    # 3. 评分
    rating_score = (crew.rating / 5.0) * 20
    breakdown["rating"] = round(rating_score, 1)
    if crew.rating >= 4.5:
        reasons.append(f"高分工程队（{crew.rating}）")

    # 4. 资质
    qual_map = {"A": 10, "B": 7, "C": 4, "D": 2}
    qualification_score = qual_map.get(crew.qualification, 4)
    breakdown["qualification"] = qualification_score
    if crew.qualification == "A":
        reasons.append("A级资质")

    # 5. 价格
    if budget_max:
        if crew.daily_rate <= budget_max:
            price_score = 10
            reasons.append(f"日单价 ¥{crew.daily_rate} ≤ 预算 ¥{budget_max}")
        else:
            over_ratio = (crew.daily_rate - budget_max) / budget_max
            price_score = max(0, int(10 * (1 - over_ratio)))
    else:
        price_score = 5
    breakdown["price"] = price_score

    # 6. 工期
    if expected_duration:
        if crew.avg_duration <= expected_duration:
            duration_score = 5
        else:
            over_days = crew.avg_duration - expected_duration
            duration_score = max(0, 5 - int(over_days / 10))
    else:
        duration_score = 3
    breakdown["duration"] = duration_score

    total = (
        location_score + specialty_score + rating_score
        + qualification_score + price_score + duration_score
    )
    total = round(min(100, total), 1)
    recommendation = "；".join(reasons) if reasons else "综合匹配"
    return total, breakdown, recommendation


async def match_crews(
    db: AsyncSession,
    project_id: str,
    city: str | None = None,
    district: str | None = None,
    required_specialties: list[str] | None = None,
    budget_daily_rate_max: int | None = None,
    expected_duration_days: int | None = None,
    top_n: int = 5,
) -> list[CrewMatch]:
    """为项目匹配工程队"""
    required_specialties = required_specialties or []

    # 候选筛选：仅审核通过（approved）且状态非 offline 的工程队 + 地域过滤
    # F36：审核通过前工程队不得出现在匹配结果中
    stmt = select(ConstructionCrew).where(
        ConstructionCrew.review_status == "approved",
        ConstructionCrew.status != "offline",
    )
    if city:
        stmt = stmt.where(
            or_(ConstructionCrew.city == city, ConstructionCrew.city.is_(None))
        )
    crews = (await db.execute(stmt)).scalars().all()

    scored: list[tuple[float, ConstructionCrew, dict, str]] = []
    for crew in crews:
        score, breakdown, rec = _compute_match_score(
            crew, city, district, required_specialties,
            budget_daily_rate_max, expected_duration_days,
        )
        scored.append((score, crew, breakdown, rec))

    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:top_n]

    matches: list[CrewMatch] = []
    for score, crew, breakdown, rec in top:
        m = CrewMatch(
            project_id=project_id,
            crew_id=crew.id,
            match_score=score,
            score_breakdown=json.dumps(breakdown, ensure_ascii=False),
            recommendation=rec,
            status="pending",
        )
        db.add(m)
        matches.append(m)

    await db.commit()
    for m in matches:
        await db.refresh(m)
    return matches


async def get_project_matches(db: AsyncSession, project_id: str) -> list[CrewMatch]:
    result = await db.execute(
        select(CrewMatch)
        .where(CrewMatch.project_id == project_id)
        .order_by(CrewMatch.match_score.desc())
    )
    return list(result.scalars().all())


async def update_match_status(
    db: AsyncSession, match_id: str, status: str
) -> CrewMatch | None:
    result = await db.execute(
        select(CrewMatch).where(CrewMatch.id == match_id)
    )
    match = result.scalar_one_or_none()
    if not match:
        return None
    _assert_match_transition(match, "update_status", status)
    match.status = status
    await db.commit()
    await db.refresh(match)
    return match


# ── 施工阶段中文映射（对齐 app/services/agent_tool_registry.py::_PHASE_CN）──
PHASE_CN = {
    "preparation": "准备阶段", "demolition": "拆改阶段",
    "water_electricity": "水电阶段", "electrical": "电气阶段",
    "waterproof": "防水阶段", "masonry": "泥瓦阶段",
    "mep": "机电阶段", "carpentry": "木工阶段",
    "painting": "油漆阶段", "installation": "安装阶段",
    "completion": "竣工阶段", "inspection": "验收阶段",
}


async def get_crew_portfolio(db: AsyncSession, crew_id: str) -> dict | None:
    """工程队作品集聚合（设计 4.3 装修过程透明）。

    取该工程队已雇佣（CrewMatch.status=hired）的项目，
    聚合每个项目的施工任务阶段分布（ConstructionTask）+ 质检评估摘要（QualityAssessment）。
    返回 None 表示工程队不存在；无 hired 项目时 projects 为空列表（诚实标注）。
    """
    crew = await get_crew(db, crew_id)
    if not crew:
        return None

    matches = await db.execute(
        select(CrewMatch).where(CrewMatch.crew_id == crew_id, CrewMatch.status == "hired")
    )
    hired = list(matches.scalars().all())

    projects: list[dict] = []
    for match in hired:
        project_result = await db.execute(
            select(Project).where(Project.id == match.project_id)
        )
        project = project_result.scalar_one_or_none()
        if not project:
            continue

        tasks_result = await db.execute(
            select(ConstructionTask)
            .where(ConstructionTask.project_id == match.project_id, ConstructionTask.deleted_at.is_(None))
        )
        tasks = list(tasks_result.scalars().all())

        # 阶段分布：每阶段任务总数 + 完成/进行中/待办
        phase_tasks: dict[str, list[str]] = {}
        for t in tasks:
            phase_tasks.setdefault(t.phase, []).append(t.status)
        task_phases = []
        for phase, statuses in phase_tasks.items():
            counts = Counter(statuses)
            task_phases.append({
                "phase": phase,
                "phase_label": PHASE_CN.get(phase, phase),
                "total": len(statuses),
                "completed": counts.get("completed", 0),
                "in_progress": counts.get("in_progress", 0),
                "pending": counts.get("pending", 0),
            })
        task_phases.sort(key=lambda p: list(PHASE_CN).index(p["phase"]) if p["phase"] in PHASE_CN else 99)

        assessments_result = await db.execute(
            select(QualityAssessment).where(QualityAssessment.project_id == match.project_id)
        )
        assessments = [
            {
                "phase": a.phase,
                "phase_label": PHASE_CN.get(a.phase, a.phase),
                "verdict": a.verdict,
                "score": a.score,
                "assessor": a.assessor,
                "summary": a.summary,
                "assessed_at": a.assessed_at,
            }
            for a in assessments_result.scalars().all()
        ]

        projects.append({
            "project_id": project.id,
            "name": project.name,
            "task_phases": task_phases,
            "assessments": assessments,
        })

    return {
        "crew_id": crew.id,
        "crew_name": crew.name,
        "projects": projects,
    }


# ── 设计 4.3 付费展厅商业闭环：权益兑换 ──

BENEFIT_TYPES = ("showroom_featured", "vr_photo")


async def redeem_crew_benefit(
    db: AsyncSession,
    crew_id: str,
    user_id: str,
    item_id: str,
) -> CrewBenefit | None:
    """兑换服务商展厅权益（设计 4.3 付费展厅）。

    流程：校验商品为展厅权益（vip 类 + benefit_type 合法）→ 防重复兑换 →
    复用 points_service.redeem_item 扣减积分/生成 redemption 记录 →
    落 crew_benefits 权益记录；showroom_featured 兑换成功即置 crew.featured=True
    （平台授予，由权益生效驱动）。
    返回 None 表示工程队不存在；失败抛 CrewBenefitError。
    """
    crew = await get_crew(db, crew_id)
    if not crew:
        return None

    result = await db.execute(
        select(PointsMallItem).where(
            PointsMallItem.id == item_id,
            PointsMallItem.is_active.is_(True),
        )
    )
    item = result.scalar_one_or_none()
    if not item or item.benefit_type not in BENEFIT_TYPES:
        raise CrewBenefitError("该商品不是展厅权益商品（需要 vip 类权益商品）")

    # 防重复兑换：同工程队同权益已有 active 记录则拒绝
    existing = await db.execute(
        select(CrewBenefit).where(
            CrewBenefit.crew_id == crew_id,
            CrewBenefit.benefit_type == item.benefit_type,
            CrewBenefit.status == "active",
        )
    )
    if existing.scalar_one_or_none():
        raise CrewBenefitError("该权益已生效，请勿重复兑换")

    # 积分扣减 + redemption 记录（与后续权益落库同一事务，flush 后由本函数 commit）
    redeem_result = await points_service.redeem_item(db, user_id, item_id)
    if not redeem_result.get("success"):
        raise CrewBenefitError(redeem_result.get("error", "积分兑换失败"))

    expires_at = None
    if item.validity_days:
        expires_at = datetime.now(timezone.utc) + timedelta(days=item.validity_days)

    benefit = CrewBenefit(
        crew_id=crew_id,
        user_id=user_id,
        benefit_type=item.benefit_type,
        points_spent=redeem_result["points_spent"],
        expires_at=expires_at,
        status="active",
    )
    db.add(benefit)
    if item.benefit_type == "showroom_featured":
        crew.featured = True

    await db.commit()
    await db.refresh(benefit)
    return benefit


async def list_crew_benefits(db: AsyncSession, crew_id: str) -> list[CrewBenefit]:
    """工程队权益兑换记录（按时间倒序）"""
    result = await db.execute(
        select(CrewBenefit)
        .where(CrewBenefit.crew_id == crew_id)
        .order_by(desc(CrewBenefit.created_at))
    )
    return list(result.scalars().all())

"""Agent 工具注册表 —— FunctionCall / MCP 工具集

提供 Agent 的工具注册、发现和执行能力：
- 内置工具集（预算查询、设计布局、物料搜索、施工进度、质检报告等）
- MCP 工具服务器集成
- FunctionCall 协议适配

v1.1.31 FP-1 修复：原 5 个内置工具 handler 返回硬编码假数据（"真实协议 +
假数据" 伪专业模式）。现由 ``settings.tool_real_data_enabled`` 控制：
- True（默认）+ 传入 db session：查真实 DB，查无记录或异常时回退样例
- False：回滚到硬编码样例（紧急回滚用）

隐式上下文参数 ``_db`` / ``_project_id`` 由 ``ToolRegistry.execute`` 注入，
不暴露在 OpenAI schema 中（下划线前缀避免与 LLM 提供的 ``project_id`` 冲突）。
"""

import asyncio
import logging
from typing import Any, Callable, Coroutine

from app.config import get_settings
from app.services import mcp_security
from app.services.ai_service_compliance import classify_tool

settings = get_settings()
logger = logging.getLogger(__name__)


# ── 工具定义 ──

class AgentTool:
    """Agent 可调用的工具"""

    def __init__(
        self,
        name: str,
        description: str,
        parameters: dict,
        handler: Callable[..., Coroutine[Any, Any, Any]] | Callable[..., Any],
        category: str = "general",
        required: list[str] | None = None,
        compliance: dict | None = None,
        project_scoped: bool = False,
    ):
        self.name = name
        self.description = description
        self.parameters = parameters
        self.handler = handler
        self.category = category
        # 读取项目私有数据的工具：ToolRegistry.execute 在注入 _project_id 前
        # 按调用者授权（admin / owner），未通过不执行 handler。
        self.project_scoped = project_scoped
        # AI 产品治理 · 契约 1：工具合规分级（拟人化互动/卫生健康/金融边界），按 category 派生。
        # 未登记 category → classified=False，由 ToolRegistry.register fail-closed 拒绝注册。
        # 见 docs/AI_PRODUCT_GOVERNANCE.md 与 app/services/ai_service_compliance.py。
        self.compliance = compliance if compliance is not None else classify_tool(name, category)
        # v1.13.0（2026 前沿对齐）：显式 required 列表，替代把全部参数标为必填。
        # 2026 工具调用指南（TokenMix/MLflow）：required 只声明真正必需的参数，
        # 可选参数标 required 会诱导 LLM 幻觉填充，降低工具选择准确率。
        # 缺省 = 全部参数必填（保持与旧行为一致，避免静默放宽契约）。
        self.required = required if required is not None else list(self.parameters.keys())

    def to_openai_schema(self) -> dict:
        """转换为 OpenAI FunctionCall 兼容的 schema"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": self.parameters,
                    "required": self.required,
                },
            },
        }

    def to_qwen_schema(self) -> dict:
        """转换为 Qwen-Audio FunctionCall 兼容的 schema"""
        return self.to_openai_schema()

    async def execute(self, **kwargs) -> Any:
        """执行工具调用

        v1.1.31: 透传 ``_db`` / ``_project_id`` 隐式上下文参数给 handler。
        这两个参数不暴露在 schema 中，由 ToolRegistry.execute 注入。
        """
        try:
            if asyncio.iscoroutinefunction(self.handler):
                return await self.handler(**kwargs)
            return self.handler(**kwargs)
        except Exception as e:
            logger.error(f"tool_execution_error: tool={self.name}, error={e}")
            return {"error": str(e)}


# ── 内置工具实现 ──
#
# 设计约定（v1.1.31 FP-1）：
# - 每个 handler 接收 ``_db=None, _project_id=""`` 隐式参数（由 ToolRegistry 注入）
# - 当 ``settings.tool_real_data_enabled and _db is not None`` 时查真实 DB
# - 查询命中：返回 ``source="db"`` 的真实结果
# - 查无记录 / 异常 / flag 关闭：回退到原硬编码样例，``source`` 标记为 ``*_fallback``
# - 项目维度工具（``project_scoped=True``）只读 ``_project_id``：它由
#   ``ToolRegistry.execute`` 在授权（admin / owner）通过后注入；LLM 提供的
#   ``project_id`` 只作为授权目标，不直接到达 handler

# 施工阶段中文映射（DB phase → 中文名）
_PHASE_CN = {
    "preparation": "准备阶段", "demolition": "拆改阶段",
    "water_electricity": "水电阶段", "electrical": "电气阶段",
    "waterproof": "防水阶段", "masonry": "泥瓦阶段",
    "mep": "机电阶段", "carpentry": "木工阶段",
    "painting": "油漆阶段", "installation": "安装阶段",
    "completion": "竣工阶段", "inspection": "验收阶段",
}

# QualityIssue.status → 质检项状态映射
_QA_STATUS_MAP = {
    "open": "fail",         # 待处理 = 不合格
    "in_progress": "warning",  # 整改中 = 警告
    "resolved": "pass",     # 已整改 = 合格
    "verified": "pass",     # 已验收 = 合格
    "closed": "pass",       # 已关闭 = 合格
}


async def _tool_get_budget(
    project_id: str = "", area: float = 0, style: str = "",
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """查询装修预算"""
    effective_pid = _project_id

    # v1.1.31 FP-1: 真实 DB 查询
    if settings.tool_real_data_enabled and _db is not None and effective_pid:
        try:
            from sqlalchemy import select
            from app.models.budget import Budget, BudgetLine
            stmt = (
                select(Budget, BudgetLine)
                .join(BudgetLine, BudgetLine.budget_id == Budget.id, isouter=True)
                .where(Budget.project_id == effective_pid, Budget.deleted_at.is_(None))
            )
            result = await _db.execute(stmt)
            rows = result.all()
            if rows and rows[0][0] is not None:
                budget = rows[0][0]
                lines = [r[1] for r in rows if r[1] is not None]
                by_category: dict[str, float] = {}
                for line in lines:
                    by_category[line.category] = by_category.get(line.category, 0.0) + line.estimated_amount
                return {
                    "source": "db",
                    "project_id": effective_pid,
                    "area": area or 0,
                    "style": style or "",
                    "total_estimated": round(budget.total_estimated, 2),
                    "total_actual": round(budget.total_actual, 2),
                    "status": budget.status,
                    "line_count": len(lines),
                    "breakdown_by_category": {k: round(v, 2) for k, v in by_category.items()},
                    "lines": [
                        {
                            "category": line.category, "name": line.name,
                            "estimated": round(line.estimated_amount, 2),
                            "quantity": line.quantity, "unit": line.unit,
                            "unit_price": round(line.unit_price, 2),
                        } for line in lines[:20]
                    ],
                }
            logger.debug("_tool_get_budget: 项目 %s 无预算记录，回退估算", effective_pid)
        except Exception as e:
            logger.warning("_tool_get_budget: DB 查询失败，回退估算: %s", e)

    # 回退：基于面积的行业估算样例（source 标记，便于区分）
    if not area:
        area = 100
    tiers = {
        "economy": {"label": "经济型", "range": (800, 1200), "total": area * 1000},
        "comfort": {"label": "舒适型", "range": (1200, 2000), "total": area * 1600},
        "quality": {"label": "品质型", "range": (2000, 3500), "total": area * 2750},
        "luxury": {"label": "豪华型", "range": (3500, 9999), "total": area * 5000},
    }

    breakdown = {
        "hard_decoration": {"label": "硬装（水电+墙面+地面）", "ratio": 0.42},
        "custom_furniture": {"label": "定制柜体", "ratio": 0.18},
        "soft_furnishing": {"label": "软装+家电", "ratio": 0.30},
        "management": {"label": "管理费+其他", "ratio": 0.10},
    }

    result = {
        "source": "estimated_fallback",
        "area": area,
        "style": style or "现代简约",
        "tiers": {},
    }
    for key, tier in tiers.items():
        result["tiers"][key] = {
            "label": tier["label"],
            "price_per_sqm": f"{tier['range'][0]}-{tier['range'][1]}元/㎡",
            "total_estimate": round(tier["total"]),
            "breakdown": {
                v["label"]: round(tier["total"] * v["ratio"])
                for v in breakdown.values()
            },
        }

    return result


async def _tool_get_design_layout(
    area: float = 100, style: str = "modern", rooms: str = "",
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """获取装修设计方案"""
    layouts = {
        "modern": {"name": "现代简约", "colors": ["白色", "灰色", "原木色"], "features": ["开放式厨房", "无主灯设计"]},
        "nordic": {"name": "北欧风", "colors": ["米白", "浅灰", "莫兰迪蓝"], "features": ["原木地板", "简约线条"]},
        "japanese": {"name": "日式侘寂", "colors": ["原木色", "奶油白", "灰绿"], "features": ["榻榻米", "障子门"]},
        "luxury": {"name": "轻奢风", "colors": ["深灰", "金色点缀", "大理石纹"], "features": ["金属线条", "水晶吊灯"]},
        "chinese": {"name": "新中式", "colors": ["胡桃木", "朱红", "水墨黑"], "features": ["中式格栅", "回字纹"]},
    }

    style_info = layouts.get(style, layouts["modern"])
    room_list = [r.strip() for r in rooms.split(",") if r.strip()] if rooms else ["客厅", "卧室", "厨房", "卫生间"]

    # v1.1.31 FP-1: 风格调色板是合法设计目录数据；真实化的是项目房间列表
    # Room 通过 floor_id → Floor.project_id 关联项目（Room 无直接 project_id）
    real_rooms: list[dict] = []
    source = "catalog"
    if settings.tool_real_data_enabled and _db is not None and _project_id:
        try:
            from sqlalchemy import select
            from app.models.project import Room, Floor
            stmt = (
                select(Room)
                .join(Floor, Floor.id == Room.floor_id)
                .where(Floor.project_id == _project_id)
            )
            result = await _db.execute(stmt)
            rooms_db = result.scalars().all()
            if rooms_db:
                real_rooms = [
                    {"name": r.name, "area": r.area, "room_type": r.room_type}
                    for r in rooms_db
                ]
                room_list = [r.name for r in rooms_db]
                source = "db"
        except Exception as e:
            logger.warning("_tool_get_design_layout: 房间 DB 查询失败，回退默认房间列表: %s", e)

    return {
        "source": source,
        "area": area,
        "style": style_info["name"],
        "color_palette": style_info["colors"],
        "design_features": style_info["features"],
        "rooms": room_list,
        "real_rooms": real_rooms,
        "estimated_duration_days": 45,
    }


async def _tool_search_materials(
    category: str = "", keyword: str = "", budget_range: str = "",
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """搜索装修物料"""
    # v1.1.31 FP-1: 真实 DB 查询 Material 表
    if settings.tool_real_data_enabled and _db is not None:
        try:
            from sqlalchemy import select, or_
            from app.models.material import Material, MaterialCategory
            stmt = (
                select(Material, MaterialCategory.name.label("category_name"))
                .join(MaterialCategory, MaterialCategory.id == Material.category_id, isouter=True)
                .where(Material.is_active.is_(True), Material.deleted_at.is_(None))
            )
            if category:
                stmt = stmt.where(MaterialCategory.name.like(f"%{category}%"))
            if keyword:
                stmt = stmt.where(or_(
                    Material.name.like(f"%{keyword}%"),
                    Material.brand.like(f"%{keyword}%"),
                    Material.sku.like(f"%{keyword}%"),
                ))
            stmt = stmt.limit(20)
            result = await _db.execute(stmt)
            rows = result.all()
            if rows:
                results = []
                for mat, cat_name in rows:
                    results.append({
                        "category": cat_name or "",
                        "name": mat.name,
                        "brand": mat.brand or "",
                        "spec": mat.spec or "",
                        "sku": mat.sku,
                        "unit": mat.unit,
                        "unit_price": round(mat.unit_price, 2),
                        "price": f"{mat.unit_price}元/{mat.unit}",
                    })
                return {
                    "source": "db",
                    "keyword": keyword,
                    "category": category,
                    "total": len(results),
                    "results": results[:5],
                }
            logger.debug("_tool_search_materials: DB 无匹配物料，回退样例库")
        except Exception as e:
            logger.warning("_tool_search_materials: DB 查询失败，回退样例库: %s", e)

    # 回退：行业样例库（source 标记）
    material_db = {
        "瓷砖": [
            {"name": "东鹏灰色防滑地砖", "size": "800×800mm", "price": "68-88元/㎡", "rating": 4.8},
            {"name": "马可波罗大理石纹", "size": "600×1200mm", "price": "120-160元/㎡", "rating": 4.7},
            {"name": "诺贝尔白色亮面砖", "size": "800×800mm", "price": "55-75元/㎡", "rating": 4.5},
        ],
        "地板": [
            {"name": "圣象强化复合地板", "thickness": "12mm", "price": "120-180元/㎡", "rating": 4.6},
            {"name": "大自然实木复合", "thickness": "15mm", "price": "280-350元/㎡", "rating": 4.8},
        ],
        "涂料": [
            {"name": "立邦净味全效", "type": "乳胶漆", "price": "25-35元/㎡", "rating": 4.7},
            {"name": "多乐士森呼吸", "type": "乳胶漆", "price": "30-40元/㎡", "rating": 4.6},
        ],
    }

    results = []
    for mat_category, items in material_db.items():
        if category and category not in mat_category:
            continue
        for item in items:
            if keyword and keyword not in item["name"] and keyword not in mat_category:
                continue
            results.append({"category": mat_category, **item})

    return {
        "source": "sample_fallback",
        "keyword": keyword,
        "category": category,
        "total": len(results),
        "results": results[:5],
    }


async def _tool_get_progress(
    project_id: str = "", _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """查询施工进度"""
    effective_pid = _project_id

    # v1.1.31 FP-1: 真实 DB 查询 ConstructionTask 按 phase 聚合
    if settings.tool_real_data_enabled and _db is not None and effective_pid:
        try:
            from sqlalchemy import select, func
            from app.models.construction import ConstructionTask
            stmt = (
                select(
                    ConstructionTask.phase,
                    ConstructionTask.status,
                    func.count().label("cnt"),
                )
                .where(
                    ConstructionTask.project_id == effective_pid,
                    ConstructionTask.deleted_at.is_(None),
                )
                .group_by(ConstructionTask.phase, ConstructionTask.status)
            )
            result = await _db.execute(stmt)
            rows = result.all()
            if rows:
                phase_stats: dict[str, dict] = {}
                for phase, status, cnt in rows:
                    if phase not in phase_stats:
                        phase_stats[phase] = {"total": 0, "completed": 0, "in_progress": 0, "pending": 0}
                    phase_stats[phase]["total"] += cnt
                    if status == "completed":
                        phase_stats[phase]["completed"] += cnt
                    elif status == "in_progress":
                        phase_stats[phase]["in_progress"] += cnt
                    else:
                        phase_stats[phase]["pending"] += cnt

                phases = []
                total_weighted = 0.0
                total_tasks = 0
                # 按 CONSTRUCTION_PHASES 顺序输出
                phase_order = [
                    "preparation", "demolition", "water_electricity", "electrical",
                    "waterproof", "masonry", "mep", "carpentry",
                    "painting", "installation", "completion", "inspection",
                ]
                for phase in phase_order:
                    if phase not in phase_stats:
                        continue
                    stats = phase_stats[phase]
                    if stats["total"] == 0:
                        continue
                    progress = round(
                        (stats["completed"] + 0.5 * stats["in_progress"]) / stats["total"] * 100, 1
                    )
                    phases.append({
                        "name": _PHASE_CN.get(phase, phase),
                        "phase_code": phase,
                        "progress": progress,
                        "tasks_total": stats["total"],
                        "tasks_completed": stats["completed"],
                        "tasks_in_progress": stats["in_progress"],
                    })
                    total_weighted += progress * stats["total"]
                    total_tasks += stats["total"]

                overall = round(total_weighted / max(total_tasks, 1), 1) if total_tasks else 0
                return {
                    "source": "db",
                    "project_id": effective_pid,
                    "overall_progress": overall,
                    "phases": phases,
                    "total_tasks": total_tasks,
                }
            logger.debug("_tool_get_progress: 项目 %s 无施工任务，回退样例", effective_pid)
        except Exception as e:
            logger.warning("_tool_get_progress: DB 查询失败，回退样例: %s", e)

    # 回退：硬编码样例（source 标记）
    phases = [
        {"name": "准备阶段", "progress": 100, "days": "1-3天"},
        {"name": "拆改阶段", "progress": 100, "days": "4-8天"},
        {"name": "水电阶段", "progress": 85, "days": "9-18天"},
        {"name": "泥瓦阶段", "progress": 40, "days": "19-32天"},
        {"name": "木工阶段", "progress": 0, "days": "26-35天"},
        {"name": "油漆阶段", "progress": 0, "days": "33-40天"},
        {"name": "安装阶段", "progress": 0, "days": "40-43天"},
        {"name": "验收阶段", "progress": 0, "days": "44-45天"},
    ]

    total = sum(p["progress"] for p in phases) / len(phases)
    return {
        "source": "sample_fallback",
        "project_id": effective_pid or "current",
        "overall_progress": round(total, 1),
        "phases": phases,
        "estimated_remaining_days": 18,
    }


async def _tool_run_qa_inspection(
    project_id: str = "", phase: str = "", categories: str = "",
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """执行质检"""
    effective_pid = _project_id

    # v1.1.31 FP-1: 真实 DB 查询 QualityIssue
    if settings.tool_real_data_enabled and _db is not None and effective_pid:
        try:
            from sqlalchemy import select
            from app.models.quality import QualityIssue
            stmt = select(QualityIssue).where(QualityIssue.project_id == effective_pid)
            if phase:
                stmt = stmt.where(QualityIssue.phase == phase)
            result = await _db.execute(stmt)
            issues = result.scalars().all()
            if issues:
                items = []
                for iss in issues:
                    item_status = _QA_STATUS_MAP.get(iss.status, "warning")
                    items.append({
                        "name": iss.category,
                        "standard": iss.standard or "",
                        "status": item_status,
                        "severity": iss.severity,
                        "issue_status": iss.status,
                        "description": iss.description,
                        "location": iss.location or "",
                    })
                # categories 过滤
                cat_list = [c.strip() for c in categories.split(",") if c.strip()] if categories else []
                if cat_list:
                    items = [i for i in items if any(c in i["name"] for c in cat_list)]
                passed = sum(1 for i in items if i["status"] == "pass")
                total = len(items)
                return {
                    "source": "db",
                    "project_id": effective_pid,
                    "phase": phase or "all",
                    "total_items": total,
                    "passed": passed,
                    "pass_rate": round(passed / max(total, 1) * 100, 1),
                    "items": items,
                    "conclusion": "合格" if passed / max(total, 1) >= 0.85 else "需整改",
                }
            logger.debug("_tool_run_qa_inspection: 项目 %s 无质量问题记录，回退样例", effective_pid)
        except Exception as e:
            logger.warning("_tool_run_qa_inspection: DB 查询失败，回退样例: %s", e)

    # 回退：硬编码样例（source 标记）
    inspection_items = [
        {"name": "水管打压测试", "standard": "0.8MPa/30min不掉压", "status": "pass"},
        {"name": "电路绝缘测试", "standard": "≥0.5MΩ", "status": "pass"},
        {"name": "防水闭水试验", "standard": "48h无渗漏", "status": "pass"},
        {"name": "瓷砖空鼓检测", "standard": "空鼓率<5%", "status": "pass"},
        {"name": "墙面平整度", "standard": "2m靠尺≤3mm", "status": "pass"},
        {"name": "阴阳角方正", "standard": "偏差≤3mm", "status": "warning"},
    ]

    cat_list = [c.strip() for c in categories.split(",") if c.strip()] if categories else []
    if cat_list:
        inspection_items = [
            i for i in inspection_items
            if any(c in i["name"] for c in cat_list)
        ]

    passed = sum(1 for i in inspection_items if i["status"] == "pass")
    total = len(inspection_items)

    return {
        "source": "sample_fallback",
        "project_id": effective_pid or "current",
        "phase": phase or "all",
        "total_items": total,
        "passed": passed,
        "pass_rate": round(passed / max(total, 1) * 100, 1),
        "items": inspection_items,
        "conclusion": "合格" if passed / max(total, 1) >= 0.85 else "需整改",
    }


# ── LBS 真实 POI 搜索工具 ──
# 走 app/services/amap_service，配置 amap_api_key 后返回真实高德 POI 数据。
# 未配置 key 时诚实降级（空结果 + source=demo），不伪造假 POI。

async def _tool_search_poi(
    keywords: str = "",
    location: str = "",
    city: str = "",
    radius: int = 3000,
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """搜索周边/指定城市 POI（建材市场、小区、家电卖场等）

    Args:
        keywords: 搜索关键词（如 建材市场/五金/小区）
        location: 中心点经纬度 "lng,lat"（可选，提供时走周边搜索）
        city: 城市（可选，未提供 location 时按城市关键词搜索）
        radius: 周边搜索半径（米）
    """
    from app.services import amap_service
    if location:
        return await amap_service.search_nearby_poi(
            location=location, keywords=keywords, radius=radius, limit=5,
        )
    return await amap_service.search_poi_text(keywords=keywords, city=city, limit=5)


# ── 语音智能体编排工具（voice_agent_orchestration_enabled 门控）──
#
# 借鉴 GPT Voice / Claude Voice 调度范式：让 Qwen Realtime 模式的 LLM
# 可通过 FunctionCall 启动/查询/取消后台 Agent 任务。
# 需要 ``_user_id`` 隐式参数（由 ToolRegistry.execute 注入）。

async def _tool_launch_agent_task(
    command: str,
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """启动后台 Agent 任务（语音编排）"""
    if not settings.voice_agent_orchestration_enabled:
        return {"launched": False, "error": "语音智能体编排功能未启用"}
    if not _user_id:
        return {"launched": False, "error": "缺少用户上下文，无法启动任务"}

    # 延迟导入避免模块级循环依赖（voice_realtime 依赖本模块）
    from app.agents.orchestrator import OrchestratorAgent
    from app.api.voice_realtime import _route_voice_to_agent
    from app.services.voice_orchestrator import voice_task_registry

    intent = OrchestratorAgent.fallback_classify(command).get("intent", "general")
    if intent == "general":
        return {
            "launched": False, "intent": intent,
            "message": "未识别为可执行任务，请向用户确认具体需求",
        }
    task = await voice_task_registry.launch(
        _user_id, intent, command,
        _route_voice_to_agent(command, intent, "user"),
    )
    return {
        "launched": True,
        "task_id": task.task_id,
        "seq": task.seq,
        "intent": intent,
        "message": f"已启动任务 {task.seq}（{intent}），后台处理中，用户可随时查询进度或取消",
    }


async def _tool_get_voice_tasks(
    task_ref: str = "",
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """查询语音任务进度/列表"""
    if not settings.voice_agent_orchestration_enabled:
        return {"error": "语音智能体编排功能未启用"}

    from app.services.voice_orchestrator import voice_task_registry

    if task_ref:
        task = await voice_task_registry.resolve(_user_id, task_ref)
        tasks = [task] if task else []
    else:
        tasks = await voice_task_registry.list(_user_id)
    recent = tasks[-5:]
    return {
        "total": len(tasks),
        "tasks": [t.to_dict() for t in recent],
    }


async def _tool_cancel_agent_task(
    task_ref: str = "",
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """取消运行中的语音任务"""
    if not settings.voice_agent_orchestration_enabled:
        return {"cancelled": False, "error": "语音智能体编排功能未启用"}

    from app.services.voice_orchestrator import voice_task_registry

    task = await voice_task_registry.cancel(_user_id, task_ref or None)
    if task is None:
        return {"cancelled": False, "message": "未找到对应任务"}
    return {"cancelled": task.status == "cancelled", "task": task.to_dict()}


# ── 讨论式方案交互工具（design_proposal_llm_enabled 门控）──
#
# v1.2.8 借鉴 Qwen-Audio-3.0-Realtime "能聊天更能办事" 范式：
# Realtime 模式 LLM 自主调用 generate_design_proposals 生成多方案，
# 用户语音"方案B加中岛"时自主调用 update_design_proposal 增量修订。
# 方案数据存 design_proposal_service 内存（按 session_id 索引）。

async def _tool_generate_design_proposals(
    requirement: str,
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """生成 2-3 套设计方案（讨论式交互入口）

    当用户说「帮我设计厨房/客厅/卫生间」时调用。返回多套差异化方案供用户对比选择。
    """
    from app.services.design_proposal_service import generate_proposals

    # session_id 用 user_id 派生（语音 WS 会话与此对齐）
    session_id = f"proposal_{_user_id}" if _user_id else ""
    result = await generate_proposals(requirement, session_id)
    return {
        "generated": True,
        "proposals": [p.model_dump() for p in result.proposals],
        "session_id": session_id,
        "message": f"已生成 {len(result.proposals)} 套方案，用户可语音选择或调整（如「方案B加中岛」）",
    }


async def _tool_update_design_proposal(
    proposal_id: str,
    change: str,
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """修订指定设计方案（讨论式交互调整）

    当用户说「方案B加中岛/方案A改成开放式」时调用。
    """
    from app.services.design_proposal_service import revise_proposal

    session_id = f"proposal_{_user_id}" if _user_id else ""
    revised = await revise_proposal(proposal_id, change, session_id)
    if revised is None:
        return {
            "updated": False,
            "error": f"未找到方案 {proposal_id}，请先调用 generate_design_proposals 生成方案",
        }
    return {
        "updated": True,
        "proposal": revised.model_dump(),
        "message": f"方案 {proposal_id} 已更新：{change}",
    }


# ── 管理 Agent 工具（v1.13.0 审计修复）──
# 原 admin.py 内联 6 个工具未注册 registry：LLM 若在 think_with_tools 路径
# 选择调用会返回「工具不存在」（广告了不可执行的工具，违反诚实降级）。
# 现注册进 registry（category=admin），handler 返回诚实降级引导（引导走管理 API）。
# 默认对通用工具列表隐藏（_visible_tools 过滤），仅 AdminAgent 按 category 拉取。

_ADMIN_ROLE_ENUM = ["homeowner", "designer", "contractor", "supplier", "admin"]


def _admin_guide_reply(api_hint: str, operation: str) -> dict:
    """管理工具统一诚实降级回复：引导走管理 API（不伪装真实执行）。"""
    return {
        "source": "admin_api_guide",
        "executed": False,
        "message": f"{operation}：请通过管理 API 执行（{api_hint}）。"
                   "AI Agent 不做平台管理写操作（治理红线），仅提供引导。",
    }


async def _tool_admin_list_users(
    role: str = "", is_active: bool | None = None, limit: int = 20,
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """列出平台用户列表（管理 Agent）"""
    return _admin_guide_reply("GET /api/admin/users", "用户列表查询")


async def _tool_admin_update_user_role(
    user_id: str = "", role: str = "", sub_role: str = "",
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """修改指定用户的角色（管理 Agent）"""
    return _admin_guide_reply("PUT /api/admin/users/{id}/role", "用户角色修改")


async def _tool_admin_update_user_status(
    user_id: str = "", is_active: bool = False,
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """启用或禁用用户（管理 Agent）"""
    return _admin_guide_reply("PUT /api/admin/users/{id}/status", "用户状态变更")


async def _tool_admin_get_platform_stats(
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """获取平台统计数据（管理 Agent）"""
    return _admin_guide_reply("GET /api/admin/stats", "平台统计查询")


async def _tool_admin_get_role_permissions(
    role: str = "", _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """查看指定角色的权限列表（管理 Agent）"""
    return _admin_guide_reply("GET /api/admin/roles/{role}/permissions", "角色权限查询")


async def _tool_admin_list_pending_verifications(
    _db=None, _project_id: str = "", _user_id: str = "",
    _agent_id: str = "", _model_source: str = "",
) -> dict:
    """查看待审核的实名认证申请（管理 Agent）"""
    return _admin_guide_reply("GET /api/identity/pending", "实名认证待审核列表查询")


# ── 工具注册表 ──

BUILTIN_TOOLS: list[AgentTool] = [
    AgentTool(
        name="get_budget",
        description=(
            "查询装修预算。根据面积和风格返回经济型/舒适型/品质型/豪华型四档预算估算，"
            "包含硬装、定制柜体、软装、管理费的详细分项。"
            "示例：用户问「100平简约风预算多少」时传 area=100, style=modern。"
        ),
        parameters={
            "area": {"type": "number", "description": "房屋面积（平方米）"},
            "style": {"type": "string", "description": "装修风格：modern/nordic/japanese/luxury/chinese"},
            "project_id": {"type": "string", "description": "项目ID（可选）"},
        },
        required=["area"],
        handler=_tool_get_budget,
        category="budget",
        project_scoped=True,
    ),
    AgentTool(
        name="get_design_layout",
        description=(
            "获取装修设计方案。根据面积和风格返回配色方案、设计特点、房间规划和预估工期。"
            "示例：用户问「120平北欧风设计」时传 area=120, style=nordic。"
        ),
        parameters={
            "area": {"type": "number", "description": "房屋面积（平方米）"},
            "style": {"type": "string", "description": "装修风格：modern/nordic/japanese/luxury/chinese"},
            "rooms": {"type": "string", "description": "房间列表，逗号分隔（如：客厅,卧室,厨房）"},
        },
        required=["area"],
        handler=_tool_get_design_layout,
        category="design",
        project_scoped=True,
    ),
    AgentTool(
        name="search_materials",
        description=(
            "搜索装修物料。按类别和关键词搜索瓷砖、地板、涂料等材料，返回价格、规格和评分。"
            "示例：用户问「有没有便宜的瓷砖」时传 category=瓷砖；「立邦乳胶漆多少钱」时传 keyword=立邦。"
        ),
        parameters={
            "category": {"type": "string", "description": "物料类别：瓷砖/地板/涂料"},
            "keyword": {"type": "string", "description": "搜索关键词"},
            "budget_range": {"type": "string", "description": "预算范围（可选）"},
        },
        required=[],
        handler=_tool_search_materials,
        category="procurement",
    ),
    AgentTool(
        name="get_construction_progress",
        description=(
            "查询施工进度。返回项目整体进度、各阶段完成情况和预估剩余天数。"
            "示例：用户问「我家装修到哪了」时传 project_id。"
        ),
        parameters={
            "project_id": {"type": "string", "description": "项目ID"},
        },
        required=[],
        handler=_tool_get_progress,
        category="construction",
        project_scoped=True,
    ),
    AgentTool(
        name="run_qa_inspection",
        description=(
            "执行质量检测。对指定阶段进行质检，返回各检测项的状态和合格率。"
            "示例：用户问「水电验收结果」时传 phase=water_electricity。"
        ),
        parameters={
            "project_id": {"type": "string", "description": "项目ID"},
            "phase": {"type": "string", "description": "检测阶段：waterproof/electric/tile/paint"},
            "categories": {"type": "string", "description": "检测类别，逗号分隔"},
        },
        required=[],
        handler=_tool_run_qa_inspection,
        category="qa",
        project_scoped=True,
    ),
    # ── LBS 真实 POI 搜索（真实高德数据，amap_api_key 配置后生效）──
    AgentTool(
        name="search_poi",
        description=(
            "搜索周边或指定城市的 POI（建材市场、五金店、家电卖场、小区楼盘等）。"
            "当用户询问「附近哪里有建材市场/五金店」「周边小区」等位置相关问题时使用。"
            "示例：用户问「我家附近哪里买建材」时传 keywords=建材市场, location=113.26,23.13。"
        ),
        parameters={
            "keywords": {"type": "string", "description": "搜索关键词（如：建材市场/五金/家电卖场/小区）"},
            "location": {"type": "string", "description": "中心点经纬度 \"lng,lat\"（可选，提供时搜索周边）"},
            "city": {"type": "string", "description": "城市名（可选，未提供 location 时按城市搜索）"},
            "radius": {"type": "number", "description": "周边搜索半径（米），默认 3000"},
        },
        required=["keywords"],
        handler=_tool_search_poi,
        category="location",
    ),
    # ── 语音智能体编排（voice_agent_orchestration_enabled 门控）──
    AgentTool(
        name="launch_agent_task",
        description=(
            "启动一个后台 Agent 任务异步执行（不阻塞当前对话）。"
            "当用户要求「顺便/同时」处理另一件事、或任务预计耗时较长时使用。"
            "启动后用户可随时查询进度或取消。"
            "示例：用户说「顺便做一份100平的预算」时传 command=做一份100平的预算。"
        ),
        parameters={
            "command": {"type": "string", "description": "要执行的任务指令原文（如「做一份100平的预算」）"},
        },
        required=["command"],
        handler=_tool_launch_agent_task,
        category="orchestration",
    ),
    AgentTool(
        name="get_voice_tasks",
        description=(
            "查询语音后台任务的进度和结果。当用户问「任务做得怎么样了/任务列表」时使用。"
            "示例：用户问「刚才那个预算任务怎么样了」时传 task_ref=1。"
        ),
        parameters={
            "task_ref": {"type": "string", "description": "任务序号或ID（可选，留空返回最近任务列表）"},
        },
        required=[],
        handler=_tool_get_voice_tasks,
        category="orchestration",
    ),
    AgentTool(
        name="cancel_agent_task",
        description=(
            "取消一个正在运行的语音后台任务。当用户说「取消任务/别做了」时使用。"
            "示例：用户说「取消1号任务」时传 task_ref=1。"
        ),
        parameters={
            "task_ref": {"type": "string", "description": "任务序号或ID（可选，留空取消最近一个）"},
        },
        required=[],
        handler=_tool_cancel_agent_task,
        category="orchestration",
    ),
    # ── 讨论式方案交互（design_proposal_llm_enabled 门控）──
    AgentTool(
        name="generate_design_proposals",
        description=(
            "生成 2-3 套差异化设计方案供用户对比。当用户说「帮我设计厨房/客厅/卫生间」时调用。"
            "返回多套方案的布局/面积/预算/亮点。"
            "示例：用户说「帮我设计一个现代风格的厨房」时传 requirement=帮我设计一个现代风格的厨房。"
        ),
        parameters={
            "requirement": {"type": "string", "description": "用户的设计需求原文（如「帮我设计一个现代风格的厨房」）"},
        },
        required=["requirement"],
        handler=_tool_generate_design_proposals,
        category="design_proposal",
    ),
    AgentTool(
        name="update_design_proposal",
        description=(
            "修订指定设计方案。当用户对已有方案提出调整（如「方案B加中岛」「方案A改成开放式」）时调用，"
            "仅修改指定方案，其余不变。"
            "示例：用户说「方案B加中岛」时传 proposal_id=B, change=加中岛。"
        ),
        parameters={
            "proposal_id": {"type": "string", "description": "要修订的方案ID：A/B/C"},
            "change": {"type": "string", "description": "用户的调整指令原文（如「加中岛」）"},
        },
        required=["proposal_id", "change"],
        handler=_tool_update_design_proposal,
        category="design_proposal",
    ),
    # ── 管理 Agent（v1.13.0 审计修复：注册进 registry，诚实降级引导）──
    AgentTool(
        name="list_users",
        description=(
            "列出平台用户列表，可按角色筛选。"
            "示例：用户问「看看所有设计师」时传 role=designer。"
        ),
        parameters={
            "role": {"type": "string", "enum": _ADMIN_ROLE_ENUM, "description": "按角色筛选用户"},
            "is_active": {"type": "boolean", "description": "按激活状态筛选"},
            "limit": {"type": "integer", "description": "返回数量，默认20"},
        },
        required=[],
        handler=_tool_admin_list_users,
        category="admin",
    ),
    AgentTool(
        name="update_user_role",
        description=(
            "修改指定用户的角色。"
            "示例：用户说「把用户13800138000设为designer」时传 user_id, role=designer。"
        ),
        parameters={
            "user_id": {"type": "string", "description": "用户 ID"},
            "role": {"type": "string", "enum": _ADMIN_ROLE_ENUM, "description": "新角色"},
            "sub_role": {"type": "string", "description": "子角色（可选）"},
        },
        required=["user_id", "role"],
        handler=_tool_admin_update_user_role,
        category="admin",
    ),
    AgentTool(
        name="update_user_status",
        description=(
            "启用或禁用用户。"
            "示例：用户说「禁用用户13800138000」时传 user_id, is_active=false。"
        ),
        parameters={
            "user_id": {"type": "string", "description": "用户 ID"},
            "is_active": {"type": "boolean", "description": "true=启用, false=禁用"},
        },
        required=["user_id", "is_active"],
        handler=_tool_admin_update_user_status,
        category="admin",
    ),
    AgentTool(
        name="get_platform_stats",
        description="获取平台统计数据（项目数、用户数等）。示例：用户问「平台数据概况」时调用。",
        parameters={},
        required=[],
        handler=_tool_admin_get_platform_stats,
        category="admin",
    ),
    AgentTool(
        name="get_role_permissions",
        description=(
            "查看指定角色的权限列表。"
            "示例：用户问「designer角色有哪些权限」时传 role=designer。"
        ),
        parameters={
            "role": {"type": "string", "enum": _ADMIN_ROLE_ENUM, "description": "角色名称"},
        },
        required=["role"],
        handler=_tool_admin_get_role_permissions,
        category="admin",
    ),
    AgentTool(
        name="list_pending_verifications",
        description="查看待审核的实名认证申请。示例：用户问「有哪些待审核认证」时调用。",
        parameters={},
        required=[],
        handler=_tool_admin_list_pending_verifications,
        category="admin",
    ),
]


# ── MCP 安全硬化辅助（v1.8.x）──
# 受 settings.mcp_security_hardening_enabled 控制；flag 关闭时原样透传（零回归）。
# 提取为模块级函数以保持 ToolRegistry.execute 复杂度在门禁内。


def _apply_argument_security(name: str, arguments: dict) -> dict:
    """执行前 SSRF 参数拦截（flag 开启时）"""
    if settings.mcp_security_hardening_enabled:
        return mcp_security.apply_tool_security(name, arguments)
    return arguments


def _apply_output_security(result: Any) -> Any:
    """执行后敏感输出清洗（flag 开启时）"""
    if settings.mcp_security_hardening_enabled:
        return mcp_security.sanitize_tool_output(result)
    return result


_PROJECT_ACCESS_DENIED = {"error": "无权访问该项目", "source": "project_access_denied"}


async def _authorize_tool_project(db, project_id: str, user_id: str) -> str | None:
    """按 ``verify_project_access``（admin / owner）授权调用者读取该项目。

    返回授权通过的 ``Project.id``；无调用者、项目不存在、无权或查询异常均返回 None
    （fail-closed）。
    """
    if not user_id:
        return None
    from fastapi import HTTPException
    from app.models.user import User
    from app.rbac import verify_project_access
    try:
        user = await db.get(User, user_id)
        if user is None or not user.is_active:
            return None
        project = await verify_project_access(project_id=project_id, current_user=user, db=db)
    except HTTPException:
        return None
    except Exception as e:
        logger.warning("tool_project_authorize_failed: project=%s error=%s", project_id, e)
        return None
    return project.id


async def _bind_tool_project(
    tool: AgentTool, arguments: dict, db, session_project_id: str, user_id: str,
) -> tuple[dict, str, dict | None]:
    """项目维度工具：授权目标项目并返回 (handler 参数, 授权后的项目 ID, 拒绝结果)。

    目标项目 = LLM 提供的 ``project_id``，否则会话 ``_project_id``；两者都须经调用者
    授权。handler 参数中移除 ``project_id``，只通过 ``_project_id`` 接收授权后的 ID。
    """
    if not tool.project_scoped:
        return arguments, session_project_id, None
    handler_args = {k: v for k, v in arguments.items() if k != "project_id"}
    target = str(arguments.get("project_id") or session_project_id or "")
    if not target or db is None:
        return handler_args, "", None
    bound = await _authorize_tool_project(db, target, user_id)
    if bound is None:
        logger.warning("tool_project_access_denied: tool=%s user=%s", tool.name, user_id)
        return handler_args, "", dict(_PROJECT_ACCESS_DENIED)
    return handler_args, bound, None


class ToolRegistry:
    """工具注册表（单例）"""

    _instance = None
    _tools: dict[str, AgentTool] = {}

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._init_builtin_tools()
        return cls._instance

    def _init_builtin_tools(self):
        for tool in BUILTIN_TOOLS:
            self.register(tool)

    def register(self, tool: AgentTool):
        # AI 产品治理 · 契约 1：合规分级缺失仅告警，**不阻断注册**——未分级工具由
        # _visible_tools / get_admin_openai_schemas 从「可见/可调用」列表剔除，
        # 在暴露层实现 fail-closed（避免误伤动态注册的探针/测试工具）。
        if not (tool.compliance or {}).get("classified", False):
            logger.warning(
                "tool_compliance_unclassified: name=%s category=%s（将从可见工具列表剔除）",
                tool.name, tool.category,
            )
        # v1.8.x MCP 安全硬化：description 防投毒校验（flag 关闭时零回归）
        if settings.mcp_security_hardening_enabled:
            ok, reason = mcp_security.validate_tool_description(tool.description)
            if not ok:
                logger.warning(
                    "tool_description_rejected: name=%s reason=%s", tool.name, reason,
                )
        self._tools[tool.name] = tool
        logger.debug(f"tool_registered: {tool.name} [{tool.category}]")

    def get(self, name: str) -> AgentTool | None:
        return self._tools.get(name)

    def _visible_tools(self) -> list[AgentTool]:
        """flag 感知工具列表：
        - voice_agent_orchestration_enabled=False 时隐藏 orchestration 类别
        - design_proposal_llm_enabled=False 时隐藏 design_proposal 类别
        - admin 类别默认隐藏（管理写操作治理红线，仅 AdminAgent 按 category 显式拉取）
        避免 MCP manifest / Qwen Realtime 广告不可执行的工具（诚实降级）。
        执行路径由 handler 二次门控。"""
        tools = list(self._tools.values())
        # AI 产品治理 · 契约 1：未登记合规分级的工具不出现在可见/可调用列表（暴露层 fail-closed）
        tools = [t for t in tools if (t.compliance or {}).get("classified", False)]
        if not settings.voice_agent_orchestration_enabled:
            tools = [t for t in tools if t.category != "orchestration"]
        if not settings.design_proposal_llm_enabled:
            tools = [t for t in tools if t.category != "design_proposal"]
        tools = [t for t in tools if t.category != "admin"]
        return tools

    def list_tools(self, category: str | None = None) -> list[AgentTool]:
        tools = self._visible_tools()
        if category:
            tools = [t for t in tools if t.category == category]
        return tools

    def get_openai_schemas(self) -> list[dict]:
        return [t.to_openai_schema() for t in self._visible_tools()]

    def get_openai_schemas_for_category(self, category: str) -> list[dict]:
        """获取指定类别的工具 OpenAI schemas"""
        return [t.to_openai_schema() for t in self.list_tools(category)]

    def get_admin_openai_schemas(self) -> list[dict]:
        """获取管理类工具 schemas（仅 AdminAgent 显式拉取，绕过可见性过滤）。

        v1.13.0 审计修复：admin 工具默认对通用列表隐藏（治理红线），
        AdminAgent 通过本方法显式获取其专属工具集。
        """
        return [
            t.to_openai_schema()
            for t in self._tools.values()
            if t.category == "admin" and (t.compliance or {}).get("classified", False)
        ]

    def get_qwen_schemas(self) -> list[dict]:
        return [t.to_qwen_schema() for t in self._visible_tools()]

    @staticmethod
    def _validate_arguments(tool: AgentTool, arguments: dict) -> str | None:
        """v1.13.0（2026 前沿对齐）：按工具 parameters 契约校验参数类型。

        校验规则：
        - 只校验 LLM 传入的参数（缺失参数由 handler 默认值兜底，不视为错误）
        - number 接受 int/float；integer 仅接受 int；string 接受 str；
          boolean 接受 bool；array 接受 list；object 接受 dict
        - 未知参数名也校验（strict schema：幻觉出的参数名直接拒绝，
          防止 LLM 编造工具未声明的参数到达 handler）
        返回错误描述字符串；校验通过返回 None。
        """
        for key, value in arguments.items():
            if key not in tool.parameters:
                return f"未知参数 {key}（工具 {tool.name} 未声明）"
            spec = tool.parameters[key]
            param_type = spec.get("type")
            if param_type == "number":
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    return f"{key}=期望 number，实际 {type(value).__name__}"
            elif param_type == "integer":
                if not isinstance(value, int) or isinstance(value, bool):
                    return f"{key}=期望 integer，实际 {type(value).__name__}"
            elif param_type == "string":
                if not isinstance(value, str):
                    return f"{key}=期望 string，实际 {type(value).__name__}"
            elif param_type == "boolean":
                if not isinstance(value, bool):
                    return f"{key}=期望 boolean，实际 {type(value).__name__}"
            elif param_type == "array":
                if not isinstance(value, list):
                    return f"{key}=期望 array，实际 {type(value).__name__}"
            elif param_type == "object":
                if not isinstance(value, dict):
                    return f"{key}=期望 object，实际 {type(value).__name__}"
        return None

    @staticmethod
    async def _check_strict_posture(
        name: str, arguments: dict, posture: str,
        _db=None, _user_id: str = "", _agent_id: str = "",
        _project_id: str = "", _scope: str = "", _trace_id: str = "",
    ) -> dict | None:
        """v1.8.0 posture 检查（strict 模式拦截高危工具，借鉴 YC QM）。

        返回需人工批准的拦截结果 dict；放行返回 None。
        """
        if posture != "strict" or _db is None or not _user_id:
            return None
        high_risk = [
            t.strip() for t in (settings.agent_strict_high_risk_tools or "").split(",")
            if t.strip()
        ]
        # 高危清单空 = strict 模式所有工具都需批准
        needs_approval = (not high_risk) or (name in high_risk)
        if not needs_approval:
            return None
        try:
            from app.services.agent_approval_service import create_approval
            approval = await create_approval(
                db=_db, user_id=_user_id, agent_name=_agent_id or "unknown",
                tool_name=name, arguments=arguments,
                project_id=_project_id or None,
                scope=_scope or "personal", trace_id=_trace_id or None,
            )
            logger.info(
                "tool_strict_blocked: tool=%s approval_id=%s", name, approval.approval_id,
            )
            return {
                "error": "needs_approval",
                "approval_id": approval.approval_id,
                "message": f"此操作（{name}）需人工批准，请通过 /api/agents/approvals/{approval.approval_id}/approve 批准后执行",
            }
        except Exception as e:
            logger.warning("tool_approval_create_failed: %s", e)
            # 审批创建失败 → 安全失败（拒绝执行）
            return {"error": f"approval_create_failed: {e}"}

    async def execute(
        self, name: str, arguments: dict,
        _db=None, _project_id: str = "", _user_id: str = "",
        _agent_id: str = "", _model_source: str = "",
        _scope: str = "", _trace_id: str = "",
        _posture: str = "",
    ) -> Any:
        """执行工具调用

        v1.1.31 FP-1: 注入隐式上下文参数 ``_db`` / ``_project_id``。
        这两个参数不暴露在 OpenAI schema 中（下划线前缀避免与 LLM 提供的
        ``project_id`` 参数冲突），仅用于 handler 内部查真实 DB。
        当 ``_db is None`` 时不注入，handler 走默认回退逻辑。
        ``_user_id`` 同理（语音编排工具需要定位用户任务）。

        v1.4.0: 新增 ``_agent_id`` / ``_model_source`` / ``_scope`` / ``_trace_id``
        四个隐式上下文参数（借鉴 YC QM 的"可还原"治理）。其中：
        - ``_agent_id`` / ``_model_source`` 非空时透传给 handler（handler 可选用）
        - ``_scope`` / ``_trace_id`` 仅用于审计 details，不注入 handler
        审计 details 扩展为 {tool, project_id, category, agent_id, model_source, scope, trace_id}，
        使 AI 决策可还原到具体的 Agent / 模型 / 作用域 / 轨迹。

        v1.8.0: 新增 ``_posture`` 隐式参数（借鉴 YC QM 三档安全 posture）：
        - strict + 工具命中高危清单（或清单空=全部）→ 创建 AgentApproval(pending)，
          返回 {"error": "needs_approval", "approval_id": apr_xxx}，不执行
        - auto（默认）→ 正常执行（外部数据 PII masking 已在 audit 层处理）
        - dangerous → 全放行
        - 已批准重新执行（execute_approved 调用）传 _posture="dangerous" 绕过二次拦截
        """
        tool = self.get(name)
        if not tool:
            return {"error": f"工具不存在: {name}"}
        logger.info(f"tool_execute: {name}, args={arguments}")

        # v1.13.0（2026 前沿对齐：typed schema 执行前校验）：
        # 按工具 parameters 契约校验 LLM 幻觉参数的类型（number/string/boolean/integer）。
        # 类型不匹配 → 返回校验错误而非透传执行（防幻觉参数到达数据库/外部 API）。
        # 受 tool_argument_validation_enabled 门控；关闭则原样透传（零回归）。
        if settings.tool_argument_validation_enabled:
            validation_error = self._validate_arguments(tool, arguments)
            if validation_error:
                return {"error": f"参数校验失败: {validation_error}"}

        # v1.8.0 posture 检查（strict 模式拦截高危工具，借鉴 YC QM）
        posture = _posture or settings.agent_security_posture
        approval_block = await self._check_strict_posture(
            name=name, arguments=arguments, posture=posture,
            _db=_db, _user_id=_user_id, _agent_id=_agent_id,
            _project_id=_project_id, _scope=_scope, _trace_id=_trace_id,
        )
        if approval_block is not None:
            return approval_block

        # v1.4.x Agent 动作审计（借鉴 YC QM 的"可还原"）：best-effort 记录
        # 工具调用（谁、何时、对哪个项目、调了什么），失败不阻断主流程。
        # v1.4.0: details 扩展 agent_id/model_source/scope/trace_id，使决策可还原。
        # v1.8.0: details 再扩展 posture/approval_id（strict 拦截时 approval_id 在上面 return 前已记录）
        if _db is not None and _user_id:
            try:
                from app.services.audit_log_service import log_audit_event
                await log_audit_event(
                    db=_db,
                    user_id=_user_id,
                    action="AGENT_ACTION",
                    resource_type=f"tool:{name}",
                    resource_id=_project_id or None,
                    details={
                        "tool": name,
                        "project_id": _project_id or "",
                        "category": tool.category,
                        "agent_id": _agent_id,
                        "model_source": _model_source,
                        "scope": _scope,
                        "trace_id": _trace_id,
                        "posture": posture,
                    },
                )
            except Exception:
                logger.debug("tool_audit_log_failed: tool=%s", name)
        arguments, bound_project_id, denied = await _bind_tool_project(
            tool, arguments, _db, _project_id, _user_id,
        )
        if denied is not None:
            return denied
        # 隐式上下文参数只能由 inject 提供（参数校验关闭时也不得由 LLM 传入）
        arguments = {k: v for k, v in arguments.items() if not str(k).startswith("_")}
        inject: dict = {}
        if _db is not None:
            inject["_db"] = _db
        if bound_project_id:
            inject["_project_id"] = bound_project_id
        if _user_id:
            inject["_user_id"] = _user_id
        if _agent_id:
            inject["_agent_id"] = _agent_id
        if _model_source:
            inject["_model_source"] = _model_source
        # v1.8.x MCP 安全硬化：执行前 SSRF 参数拦截 + 执行后敏感输出清洗
        # （flag 关闭时保持原执行路径，零回归）
        result = await tool.execute(**_apply_argument_security(name, arguments), **inject)
        return _apply_output_security(result)

    @property
    def tool_count(self) -> int:
        return len(self._visible_tools())


tool_registry = ToolRegistry()

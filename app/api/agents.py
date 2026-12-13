"""
AI Agent API v1.1.21 — Expanded Agents

Agent 端点:
  budget, design, construction, procurement, quality (qa-inspector),
  settlement, support (concierge), kitchen, bathroom, mep, appliance,
  furniture, door-window, files, products, identity, notifications,
  takeoff, ifc-export
"""

import asyncio
import json
import logging
import re

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.models.project import Project
from app.auth import get_current_user
from app.database import get_db
from app.rbac import verify_project_access
from app.agents.orchestrator import OrchestratorAgent
from app.agents.designer import DesignerAgent
from app.agents.budget import BudgetAgent
from app.agents.procurement import ProcurementAgent
from app.agents.construction import ConstructionAgent
from app.agents.settlement import SettlementAgent
from app.agents.qa_inspector import QAInspectorAgent
from app.agents.concierge import ConciergeAgent
from app.agents.content_publisher import ContentPublisherAgent
from app.agents.admin import AdminAgent
from app.agents.kitchen_agent import KitchenAgent
from app.agents.bathroom_agent import BathroomAgent
from app.agents.mep_agent import MepAgent
from app.agents.appliance_agent import ApplianceAgent
from app.agents.furniture_agent import FurnitureAgent
from app.agents.door_window_agent import DoorWindowAgent
from app.agents.files_agent import FilesAgent
from app.agents.products_agent import ProductsAgent
from app.agents.identity_agent import IdentityAgent
from app.agents.notifications_agent import NotificationsAgent
from app.agents.takeoff_agent import TakeoffAgent
from app.agents.ifc_export_agent import IfcExportAgent
from app.agents.base import _looks_like_reasoning_leak  # v1.13.7 下沉自 base.py
from app.config import get_settings
from app.models.agent_session import AgentSession
from app.ws import ws_manager
from app.services import agent_session_service
from app.services.cache_service import cache
from app.services.a2ui_generator import agent_output_to_card, AGENT_CONVERTER_MAP
from app.schemas.agent_session import (
    AgentSessionResponse,
    AgentSessionListItem,
)

router = APIRouter(prefix="/agents", tags=["AI Agent"])


class AgentMessage(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    agent_type: str = Field(default="orchestrator")
    project_id: str | None = None
    session_id: str | None = Field(
        default=None,
        description="会话 ID。传入已有 session_id 将继续对话并自动保存消息；"
                    "不传则自动创建新会话。"
    )
    history: list[dict] = Field(
        default_factory=list, max_length=20,
        description="最近 N 轮对话历史，每项含 role/content/agent_type",
    )
    # v1.8.x LBS 闭环：客户端实时 GPS 经纬度（格式 "lng,lat"），
    # 注入空间感知（逆地理编码城市落库长期记忆 + 周边真实 POI）
    location: str | None = Field(
        default=None,
        description="实时位置经纬度 \"lng,lat\"（如 116.481028,39.989643），由客户端 GPS 提供",
    )

    @field_validator("location")
    @classmethod
    def _validate_location(cls, v: str | None) -> str | None:
        """校验并归一化 location 格式（lng,lat，经纬度合法范围）"""
        if v is None:
            return v
        parts = v.split(",")
        if len(parts) != 2:
            raise ValueError('location 格式应为 "lng,lat"')
        try:
            lng, lat = float(parts[0]), float(parts[1])
        except ValueError:
            raise ValueError("location 经纬度必须为数字")
        if not (-180 <= lng <= 180 and -90 <= lat <= 90):
            raise ValueError("location 经纬度超出合法范围")
        return f"{lng:.6f},{lat:.6f}"


class DesignRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    project_id: str | None = None
    room_info: str | None = Field(None, description="房间信息（户型、面积等）")


class CirculationAnalysisRequest(BaseModel):
    rooms: list[dict] = Field(..., description="房间布局列表，含 name/type/x/y/w/h")


class AgentResponse(BaseModel):
    agent_type: str
    reply: str
    suggestions: list[str] = []
    session_id: str | None = None
    # v1.1.26: 支持卡片类型消息（如 ar_scan_trigger/camera_trigger/voice_input_trigger）
    message_type: str = "text"
    card_payload: dict | None = None
    # v1.2.3: A2UI 卡片列表 — 当 a2ui_enabled 时，Agent 输出转换为 A2UI 卡片供 Flutter 渲染
    a2ui_cards: list[dict] | None = None


class DesignPlanResponse(BaseModel):
    agent_type: str = "designer"
    space_planning: str = ""
    style_suggestion: str = ""
    circulation_analysis: str = ""
    material_plan: str = ""
    full_reply: str = ""


class BudgetAnalysisResponse(BaseModel):
    agent_type: str = "budget"
    summary: str = ""
    category_breakdown: str = ""
    cost_saving_tips: str = ""
    full_reply: str = ""


class ProcurementAnalysisResponse(BaseModel):
    agent_type: str = "procurement"
    purchase_plan: str = ""
    supplier_recommendation: str = ""
    timeline: str = ""
    full_reply: str = ""


class ConstructionPlanResponse(BaseModel):
    agent_type: str = "construction"
    phases: str = ""
    schedule: str = ""
    quality_checklist: str = ""
    full_reply: str = ""


class AcceptanceReportRequest(BaseModel):
    project_id: str = ""
    project_name: str = ""
    inspector: str = ""
    acceptance_date: str = ""
    phases: list[str] = []
    inspection_results: dict = {}
    # 视觉感知增强层（可选）：现场照片（url/type/location/captured_at）→ 真实 CV 缺陷识别
    images: list[dict] = []
    # 诊断数据可视化看图：True 时返回 chart_b64（Pillow 渲染诊断图表）+ chart_analysis（视觉解读）
    include_chart: bool = False


class CompareDesignRequest(BaseModel):
    project_id: str = ""
    phase: str = ""
    images: list[dict] = []
    design_reference: dict = {}
    expected_dimensions: dict = {}


class DefectDetectionRequest(BaseModel):
    project_id: str = ""
    phase: str = ""
    images: list[dict] = []
    check_categories: list[str] = []


class FAQRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class ClassifyInquiryRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


class ConciergeChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    context: str = ""


class OrchestrateRequest(BaseModel):
    """多智能体协作编排请求（v1.12.x，POST /agents/orchestrate）"""
    message: str = Field(min_length=1, max_length=2000)
    project_id: str | None = None
    session_id: str | None = None


class SimpleAgentRequest(BaseModel):
    """通用 Agent 请求模型 — 用于新增的专用 Agent 端点"""
    message: str = Field(min_length=1, max_length=2000)
    project_id: str | None = None
    # v1.9.x LBS 闭环：客户端实时 GPS 经纬度（格式 "lng,lat"），
    # 注入空间感知（逆地理编码城市落库长期记忆 + 周边真实 POI）
    location: str | None = Field(
        default=None,
        description="实时位置经纬度 \"lng,lat\"（如 116.481028,39.989643），由客户端 GPS 提供",
    )

    @field_validator("location")
    @classmethod
    def _validate_location(cls, v: str | None) -> str | None:
        """校验并归一化 location 格式（lng,lat，经纬度合法范围）"""
        if v is None:
            return v
        parts = v.split(",")
        if len(parts) != 2:
            raise ValueError('location 格式应为 "lng,lat"')
        try:
            lng, lat = float(parts[0]), float(parts[1])
        except ValueError:
            raise ValueError("location 经纬度必须为数字")
        if not (-180 <= lng <= 180 and -90 <= lat <= 90):
            raise ValueError("location 经纬度超出合法范围")
        return f"{lng:.6f},{lat:.6f}"


class SimpleAgentResponse(BaseModel):
    """通用 Agent 响应模型"""
    agent_type: str
    reply: str
    suggestions: list[str] = []


async def _extract_and_inject_agent_context(
    db: AsyncSession,
    current_user: User,
    message: str,
    base_ctx: str,
    project_id: str | None = None,
    location: str | None = None,
) -> str:
    """专用 Agent 端点统一：长期记忆提取 + 时间/空间感知上下文注入。

    全链路记忆闭环（与 /chat、/chat/stream 行为一致，2026-08-08 全景评估补齐）：
    - 写侧：提取用户消息中的偏好/城市入长期记忆（agent_memory_extract_enabled）
    - 读侧：注入时间感知（北京时间）+ 空间感知（记忆城市/GPS）+ 长期记忆
    - 安全：project_id 非空时校验项目归属（对齐 /chat，防越权写 project scope 记忆）

    全部 best-effort，失败优雅降级，不阻断主流程。
    """
    import structlog
    agent_logger = structlog.get_logger("agent")
    agent_logger.info(
        "agent_ctx_start",
        message=message[:80], project_id=project_id or "", location=location or "",
    )

    if project_id:
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在")
        if current_user.role != "admin" and project.owner_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该项目")
        agent_logger.info(
            "agent_ctx_project_verified",
            project_id=project_id, owner_id=project.owner_id, user_id=current_user.id,
        )

    _settings = get_settings()
    if _settings.agent_memory_extract_enabled:
        try:
            from app.services.agent_memory_service import extract_and_store_memories
            mem_scope = "project" if project_id else "personal"
            saved = await extract_and_store_memories(
                db, current_user.id, message, source="chat",
                scope=mem_scope, project_id=project_id,
            )
            agent_logger.info(
                "agent_memory_extracted",
                user_id=current_user.id, saved=saved, scope=mem_scope,
                project_id=project_id or "",
            )
        except Exception:
            agent_logger.warning("agent_memory_extract_failed", exc_info=True)

    try:
        from app.services.agent_context_service import build_agent_context
        agent_ctx = await build_agent_context(
            db, current_user.id, project_id=project_id, location=location,
        )
        if agent_ctx:
            agent_logger.info(
                "agent_ctx_injected",
                ctx_len=len(agent_ctx), preview=agent_ctx[:150],
            )
            return f"{agent_ctx}\n{base_ctx}"
        agent_logger.info("agent_ctx_empty", base_ctx_len=len(base_ctx))
    except Exception:
        agent_logger.warning("agent_context_build_failed", exc_info=True)
    return base_ctx


settings = get_settings()

logger = logging.getLogger(__name__)

# 显式 agent_type → intent 映射，用于跳过 OrchestratorAgent.classify_intent
# 当客户端明确指定 agent_type（非 "orchestrator"）时，直接路由到对应 Agent，
# 避免 ~10s 的 LLM 分类调用，提升响应速度并尊重客户端选择。
# 同时支持别名（如 Web 前端发送 "design" 而非 "designer"）以保持兼容性。
AGENT_TYPE_TO_INTENT: dict[str, str] = {
    "designer": "design",
    "design": "design",  # Web 前端兼容别名
    "budget": "budget",
    "procurement": "procurement",
    "construction": "construction",
    "qa_inspector": "qa_inspector",
    "quality": "qa_inspector",   # 前端展示 key 别名（对齐 Flutter/workbench）
    "settlement": "settlement",
    "concierge": "concierge",
    "support": "concierge",      # 前端展示 key 别名（对齐 Flutter/workbench）
    "content_publisher": "content_publish",
    "admin": "admin",
    # v1.1.21 新增
    "kitchen": "kitchen", "bathroom": "bathroom", "mep": "mep",
    "appliance": "appliance", "furniture": "furniture",
    "door_window": "door_window", "files": "files",
    "products": "products", "identity": "identity",
    "notifications": "notifications", "takeoff": "takeoff",
    "ifc_export": "ifc_export", "soft_furnishing": "soft_furnishing",
    "hard_decoration": "hard_decoration", "points": "points",
    "cad_import": "cad_import",
    # v1.1.22: Web 前端命名别名（与 agent-router.js 对齐）
    "furniture_catalog": "furniture",        # Web 前端用 furniture_catalog
    "door_window_waterproof": "door_window",  # Web 前端用 door_window_waterproof
    "voice": "voice",                         # voice agent（语音输入）
    # v1.15.x 走查修复：商业运营 Agent 注册路由（管理员专用，见 _BUSINESS_OPS_INTENTS）。
    # 此前 marketing/competitor_research 显式 agent_type 被静默路由到
    # orchestrator/budget 答非所问。
    "marketing": "marketing",
    "competitor_research": "competitor_research",
    "growth": "growth",
    "finance_recon": "finance_recon",
    # "orchestrator" 不在此表中 → 触发自动分类
}

# v1.15.x: 平台运营专用意图（数据含用户反馈/平台财务，仅管理员可用）。
# 显式指定与 LLM 分类得到的 intent 都必须经 _business_ops_forbidden 校验后才能路由。
_BUSINESS_OPS_INTENTS = frozenset({"marketing", "competitor_research", "growth", "finance_recon"})
_BUSINESS_OPS_FORBIDDEN_DETAIL = "该 Agent 为平台运营专用（仅管理员可用）"


def _business_ops_forbidden(intent: str, user: User) -> bool:
    return intent in _BUSINESS_OPS_INTENTS and user.role != "admin"


# v1.13.3（全链路闭环补齐）：intent → agent_name 映射（L4 偏好注入用，
# 与 chat_with_agent 各路由分支一致；提取为模块级常量供 /chat 与 /chat/stream 共用）
INTENT_TO_AGENT_NAME: dict[str, str] = {
    "design": "designer", "budget": "budget",
    "procurement": "procurement", "construction": "construction",
    "settlement": "settlement", "qa_inspector": "qa_inspector",
    "concierge": "concierge", "content_publish": "content_publisher",
    "admin": "admin",
    # v1.1.21 新增
    "kitchen": "kitchen", "bathroom": "bathroom", "mep": "mep",
    "appliance": "appliance", "furniture": "furniture",
    "door_window": "door_window", "files": "files",
    "products": "products", "identity": "identity",
    "notifications": "notifications", "takeoff": "takeoff",
    "ifc_export": "ifc_export", "soft_furnishing": "soft_furnishing",
    "hard_decoration": "hard_decoration", "points": "points",
    "cad_import": "cad_import",
    # v1.15.x 商业运营 Agent（管理员专用，见 _BUSINESS_OPS_INTENTS）
    "marketing": "marketing", "competitor_research": "competitor_research",
    "growth": "growth", "finance_recon": "finance_recon",
}


async def _inject_preference_hint(db, user_id: str, intent: str, user_ctx: str) -> str:
    """v1.13.3: L4 偏好注入 helper（/chat 与 /chat/stream 共用）。

    注入用户历史正向反馈（like 正向示例 + dislike 负向提示）作为 few-shot
    提示，按 intent → agent_name 映射检索（agent_learning_enabled 门控，
    关闭则原样返回）。
    """
    if not settings.agent_learning_enabled:
        return user_ctx
    from app.agents.base import get_pref_hint_cached
    agent_name = INTENT_TO_AGENT_NAME.get(intent, "orchestrator")
    hint = await get_pref_hint_cached(
        user_id, agent_name, db,
        max_examples=settings.agent_learning_max_examples,
    )
    return f"{hint}\n{user_ctx}" if hint else user_ctx


async def _build_business_ops_reply(intent: str, message: str, db, user_name: str) -> str:
    """v1.15.x: 商业运营 Agent 聊天回复（/chat 与 /chat/stream 共用，管理员专用）。

    - marketing / competitor_research：真实 LLM 生成（prompt 内置诚实标注）；
    - growth / finance_recon：确定性报表生成器直接产出（不额外烧 LLM），
      并附数据源诚实标注。
    """
    if intent == "growth":
        from app.agents.growth import GrowthAgent
        agent = GrowthAgent()
        try:
            report = await agent.generate_weekly_report(db, days=7)
        finally:
            await agent.close()
        if not report.get("enabled", True):
            return f"增长分析未启用：{report.get('note', 'growth_agent_enabled=False')}"
        lines = [
            f"已为您生成平台增长周报（最近 {report.get('period_days', 7)} 天）：",
        ]
        dist = report.get("feedback_distribution", {}) or {}
        for agent_name, stat in dist.items():
            lines.append(
                f"- {agent_name}：点赞 {stat.get('like', 0)} / 点踩 {stat.get('dislike', 0)}，"
                f"平均评分 {stat.get('avg_rating', 0)}（共 {stat.get('total', 0)} 条反馈）"
            )
        if not dist:
            lines.append("- 本期暂无用户反馈数据")
        note = report.get("note", "")
        if note:
            lines.append(f"数据源说明：{note}")
        return "\n".join(lines)
    if intent == "finance_recon":
        from app.agents.finance_recon import FinanceReconAgent
        agent = FinanceReconAgent()
        try:
            report = await agent.generate_recon_report(db, days=30)
        finally:
            await agent.close()
        if not report.get("enabled", True):
            return f"财务对账未启用：{report.get('note', 'finance_recon_agent_enabled=False')}"
        lines = [
            f"已为您生成平台财务对账简报（最近 {report.get('period_days', 30)} 天）：",
            f"- 支付笔数：{report.get('payment_count', 0)}，总额：{report.get('payment_total', 0)} 元",
            f"- 担保支付笔数：{report.get('escrow_count', 0)}，总额：{report.get('escrow_total', 0)} 元",
        ]
        for key in ("payment_note", "escrow_note"):
            if report.get(key):
                lines.append(f"- {report[key]}")
        lines.append(f"数据源说明：{report.get('note', '基于平台内部 payment/escrow 表统计')}")
        return "\n".join(lines)
    if intent == "marketing":
        from app.agents.marketing import MarketingAgent
        agent = MarketingAgent()
        try:
            reply = await agent.think(message, f"运营: {user_name}")
        finally:
            await agent.close()
        return reply
    # competitor_research
    from app.agents.competitor_research import CompetitorResearchAgent
    agent = CompetitorResearchAgent()
    try:
        reply = await agent.think(message, f"运营: {user_name}")
    finally:
        await agent.close()
    return reply


async def _load_settlement_context(db, project_id: str) -> str:
    """v1.15.x 走查修复：结算 Agent 聊天时注入项目真实台账数据。

    此前 settlement 聊天虽有 project_id 透传但无查询实现，用户被要求手抄
    合同信息。现在读取结算单 + 明细行，注入上下文；无结算单时诚实告知
    （引导先创建结算单），不再让用户手动提供合同台账。
    """
    if not project_id:
        return ""
    try:
        from sqlalchemy import select
        from app.models.settlement import Settlement, SettlementLine

        row = (
            await db.execute(
                select(Settlement).where(Settlement.project_id == project_id)
                .order_by(Settlement.created_at.desc()).limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            return (
                "\n[项目台账] 该项目尚未创建结算单。请引导用户先通过结算管理"
                "（/api/settlements）创建结算单或从预算生成，不要索要合同编号。"
            )
        lines = (
            await db.execute(
                select(SettlementLine).where(SettlementLine.settlement_id == row.id)
            )
        ).scalars().all()
        lines_txt = "；".join(
            f"{ln.category}-{ln.name}: 合同 {ln.contract_amount} 元 / 实际 {ln.actual_amount} 元"
            f"（{ln.status}）"
            for ln in lines[:20]
        ) or "（无明细行）"
        return (
            "\n[项目台账] 结算单：合同金额 "
            f"{row.contract_amount} 元，实际金额 {row.actual_amount} 元，"
            f"应付 {row.payable_amount} 元，状态 {row.status}，"
            f"异常 {row.anomaly_count} 项（严重 {row.critical_anomaly_count}）。"
            f"明细：{lines_txt}"
        )
    except Exception:
        logger.warning("settlement_context_load_failed", exc_info=True)
        return ""


def _split_markdown_sections(text: str) -> dict[str, str]:
    """v1.15.x: 按 markdown 标题切分 LLM 回复为 {标题: 内容}。

    无标题时返回 {"": 全文}。用于 budget/procurement/construction 结构化
    字段提取（此前四个字段全部塞同一全文，前端无法分区渲染）。
    """
    parts = re.split(r"(?m)^(#{1,4}\s+.+)$", text)
    sections: dict[str, str] = {}
    if parts and parts[0].strip():
        sections[""] = parts[0].strip()
    for i in range(1, len(parts), 2):
        title = re.sub(r"^#{1,4}\s+", "", parts[i]).strip()
        body = parts[i + 1].strip() if i + 1 < len(parts) else ""
        sections[title] = body
    return sections


def _pick_section(sections: dict[str, str], keywords: tuple[str, ...]) -> str:
    """从 markdown 分节中按关键词挑出目标小节；未命中回退开头摘要/全文。"""
    for title, body in sections.items():
        if any(k in title or k in body[:80] for k in keywords):
            if body.strip():
                return body.strip()
    if sections.get("", "").strip():
        return sections[""].strip()
    for body in sections.values():
        if body.strip():
            return body.strip()
    return ""


def _extract_reply_from_llm_json(raw: str) -> str:
    """从 LLM 的 JSON 输出中提取用户友好的 reply 字段。

    DesignerAgent 的 system_prompt 要求 LLM 输出 JSON（含 plans/recommendation/
    materials/reply 字段）。若直接把原始 JSON 返回给前端，用户会看到一大段
    结构化数据而非自然语言摘要。本函数剥离 ```json``` 包裹并提取 reply 字段；
    若解析失败或无 reply 字段，则原样返回（保留 LLM 的自然语言输出）。
    """
    if not raw:
        return raw
    text = raw.strip()
    # 剥离 ```json ... ``` 或 ``` ... ``` 包裹
    if text.startswith("```"):
        lines = text.split("\n")
        # 去掉首行（```json 或 ```）和末行（```）
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        # 非 JSON（LLM 返回了自然语言），原样返回
        return raw
    if isinstance(parsed, dict):
        reply = parsed.get("reply")
        if isinstance(reply, str) and reply.strip():
            return reply
        # JSON 有效但无 reply 字段：返回简要摘要
        plans = parsed.get("plans")
        if isinstance(plans, list) and plans:
            rec = parsed.get("recommendation", "")
            return f"已为您生成 {len(plans)} 套设计方案。{rec}".strip()
    return raw


def _generate_a2ui_cards(agent_key: str, reply_text: str) -> list[dict] | None:
    """v1.2.3: 将 Agent 文本回复转换为 A2UI 卡片列表。

    仅在 a2ui_enabled 且 agent_key 有对应转换器时生成卡片。
    尝试将 reply 解析为 JSON 后再转换；若为纯文本则跳过（避免每条回复都变告警卡片）。
    """
    if not settings.a2ui_enabled:
        return None
    # agent_type → converter_key 映射（designer → design, qa_inspector → quality 等）
    agent_to_converter = {
        "designer": "design",
        "budget": "budget",
        "procurement": "procurement",
        "construction": "construction",
        "qa_inspector": "quality",
        "settlement": "settlement",
        "products": "products",
        "materials": "materials",
        "furniture": "furniture",
        "kitchen": "design",       # 厨房设计走设计卡片
        "bathroom": "design",      # 卫生间设计走设计卡片
    }
    converter_key = agent_to_converter.get(agent_key)
    if converter_key is None:
        # 尝试 split("_")[0] 作为 fallback
        converter_key = agent_key.split("_")[0]
    if converter_key not in AGENT_CONVERTER_MAP:
        return None
    # 尝试将 reply 解析为结构化 JSON
    text = reply_text.strip()
    # 剥离 ```json ... ``` 包裹
    if text.startswith("```"):
        lines = text.split("\n")
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None  # 纯文本回复不生成卡片
    # 仅对 dict 输出尝试转换
    if not isinstance(parsed, dict):
        return None
    # 跳过已是卡片格式的输出（由 generator 内部处理）
    card = agent_output_to_card(converter_key, parsed)
    if card is None:
        return None
    return [card]


@router.post("/chat", response_model=AgentResponse)
async def chat_with_agent(  # noqa: C901
    data: AgentMessage,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # 校验项目归属（若指定了 project_id）
    if data.project_id:
        result = await db.execute(select(Project).where(Project.id == data.project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在")
        if current_user.role != "admin" and project.owner_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该项目")

    # ── v1.1.19: Agent 会话持久化 ──
    session = await agent_session_service.get_or_create_session(
        db, current_user.id,
        session_id=data.session_id,
        project_id=data.project_id,
        first_message=data.message,
    )
    session_id = session.id

    # 若客户端提供了 session_id 但未传 history，从 DB 加载
    # v1.1.27 优化：新会话（message_count=0）跳过 history 查询，省 1 次 DB round trip
    db_history = data.history
    if data.session_id and not db_history and session.message_count > 0:
        try:
            db_history = await agent_session_service.get_session_history(
                db, session_id, current_user.id, limit=20,
            )
        except Exception:
            import structlog
            structlog.get_logger("agent").warning(
                "session_history_load_failed", session_id=session_id, exc_info=True
            )
            db_history = data.history  # 降级：使用空 history

    # v1.15.5 语境工程（LangChain Long-Horizon 借鉴）：超长 history 先摘要压缩——
    # 头部超出保留窗口的部分 LLM 摘要为 system 消息，不再整段丢弃（防丢失早期
    # 需求/约束）；摘要失败自动回退纯截断（诚实降级，best-effort）。
    try:
        from app.services.context_compaction_service import compact_history
        db_history = await compact_history(db_history, max_turns=10)
    except Exception:
        pass  # 压缩失败保持旧行为（仅取最近 10 条）

    # 构建 history 上下文（多轮对话支持）
    history_ctx = ""
    if db_history:
        recent = db_history[-11:]  # 最多 1 条摘要 + 最近 10 轮，防止 token 超限
        lines = []
        for h in recent:
            role = h.get("role", "user")
            content = h.get("content", "")[:500]  # 截断超长消息
            agent_t = h.get("agent_type", "")
            prefix = f"[{agent_t}] " if agent_t and role == "assistant" else ""
            if role == "system" and content.startswith("[早前对话摘要]"):
                lines.append(content)  # 摘要消息原样注入（无 role 前缀）
                continue
            lines.append(f"{prefix}{role}: {content}")
        history_ctx = "\n".join(lines)
    user_ctx = f"用户: {current_user.name}"
    if history_ctx:
        user_ctx = f"{history_ctx}\n{user_ctx}"

    # 持久化用户消息
    await agent_session_service.persist_message(
        db, session, "user", data.message,
    )

    # 跨会话长期记忆：自动提取（城市/偏好句式）
    if settings.agent_memory_extract_enabled:
        try:
            from app.services.agent_memory_service import extract_and_store_memories
            # v1.4.x：chat 在项目上下文时，记忆提取归属 project scope（借鉴 YC QM）
            mem_scope = "project" if data.project_id else "personal"
            await extract_and_store_memories(
                db, current_user.id, data.message, source="chat",
                scope=mem_scope, project_id=data.project_id,
            )
        except Exception:
            import structlog
            structlog.get_logger("agent").debug("memory_extract_failed", exc_info=True)

    # 响应包装器：持久化 assistant 消息并附加 session_id
    async def _finalize(
        agent_type_str: str,
        reply_text: str,
        suggestions_list: list[str] | None = None,
        raw_output: str | None = None,
    ):
        await agent_session_service.persist_message(
            db, session, "assistant", reply_text, agent_type=agent_type_str,
        )
        # v1.2.3: 生成 A2UI 卡片 — 优先使用 raw_output（结构化 JSON），fallback 到 reply_text
        a2ui_cards = _generate_a2ui_cards(agent_type_str, raw_output or reply_text)
        return AgentResponse(
            agent_type=agent_type_str, reply=reply_text,
            suggestions=suggestions_list or [], session_id=session_id,
            a2ui_cards=a2ui_cards,
        )
    # Hybrid routing: LLM classify (with API key) or rule-based (mock mode)
    agent = OrchestratorAgent()
    try:
        # 若客户端显式指定了 agent_type（非 orchestrator），直接路由到对应 Agent，
        # 跳过 LLM classify 调用以降低延迟
        explicit_intent = AGENT_TYPE_TO_INTENT.get(data.agent_type)
        if data.agent_type and data.agent_type != "orchestrator" and not explicit_intent:
            # v1.15.x 走查修复：未知 agent_type 此前被静默路由到 orchestrator/budget
            # 并答非所问（如 marketing/competitor_research 未注册期）。现在诚实
            # 报 422，不再静默吞噬客户端错误。
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"未知的 agent_type: {data.agent_type}（可用 Agent 列表见 /api/a2a/agents）",
            )
        if explicit_intent:
            intent = explicit_intent
        else:
            classification = await agent.classify_intent(
                data.message, db=db, user_id=current_user.id,
                project_id=data.project_id,
            )
            intent = classification.get("intent", "general")
        # v1.15.x 商业运营 Agent 角色门控：平台数据（用户反馈/财务）仅管理员
        if _business_ops_forbidden(intent, current_user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=_BUSINESS_OPS_FORBIDDEN_DETAIL,
            )

        # v1.4.x 意图成本路由观测：记录每次意图解析的成本档位（best-effort）
        try:
            from app.metrics import intent_cost_tier_total
            tier = "economy" if intent in settings.economy_intent_list else "standard"
            intent_cost_tier_total.labels(intent=intent, tier=tier).inc()
        except Exception:
            pass

        # L4 自适应学习：注入用户历史正向反馈作为 few-shot 示例提示
        # v1.13.3: 提取为 _inject_preference_hint helper（/chat 与 /chat/stream 共用）
        try:
            user_ctx = await _inject_preference_hint(db, current_user.id, intent, user_ctx)
        except Exception:
            import structlog
            structlog.get_logger("agent").debug("pref_hint_inject_failed", exc_info=True)

        # 时间/空间感知 + 长期记忆注入（跨会话智能）
        try:
            from app.services.agent_context_service import build_agent_context
            # v1.4.x：chat 在项目上下文时，注入 project scope 记忆（借鉴 YC QM）
            # v1.8.x：location（GPS）注入空间感知 + 周边真实 POI（LBS 闭环）
            agent_ctx = await build_agent_context(
                db, current_user.id, project_id=data.project_id, location=data.location,
            )
            if agent_ctx:
                user_ctx = f"{agent_ctx}\n{user_ctx}"
        except Exception:
            import structlog
            structlog.get_logger("agent").debug("agent_context_build_failed", exc_info=True)

        # Route to specialized agent based on intent
        suggestions_map = {
            "designer": ["调整方案", "查看材料清单", "不同风格对比"],
            "budget": ["查看明细", "调整预算", "导出报表"],
            "procurement": ["查看供应商", "发起询价", "生成订单"],
            "construction": ["查看进度", "上传日志", "发起验收"],
            "qa_inspector": ["生成验收报告", "图纸比对", "缺陷检测"],
            "concierge": ["查看常见问题", "转人工客服", "提交报修"],
            "content_publisher": ["生成产品文案", "发布产品", "编辑产品信息"],
            "ar_measurement": ["打开AR扫描", "测量客厅面积", "扫描户型结构"],
            "floorplans": ["查看户型方案", "保存当前户型", "修改户型布局"],
            "structural": ["查看结构分析", "梁柱计算", "承重评估"],
            "lighting": ["灯光方案设计", "照度计算", "色温推荐"],
            "smart_home": ["设备配置", "场景联动", "查看设备列表"],
            "scene_automation": ["编辑场景", "添加触发条件", "测试场景"],
            "custom_furniture": ["设计柜体", "计算板材", "查看报价"],
            "tasks": ["查看任务列表", "分派任务", "更新进度"],
            "change_orders": ["发起变更", "查看变更单", "审批变更"],
            "crews": ["匹配班组", "查看施工队", "调度工人"],
            "vr_panorama": ["打开全景", "切换场景", "播放语音讲解"],
            "ai_render": ["生成效果图", "风格迁移", "调整配色"],
            "sketch_to_3d": ["上传草图", "生成3D模型", "调整精度"],
            "soft_furnishing": ["选择窗帘", "搭配软装", "查看布艺方案"],
            "hard_decoration": ["硬装设计", "选地砖", "选吊顶方案"],
            "takeoff": ["计算工程量", "生成材料清单", "查看辅料用量"],
            "points": ["查看积分", "积分兑换", "会员权益"],
            "cad_import": ["导入CAD", "查看图纸", "转换DXF"],
            # v1.1.21 新增
            "kitchen": ["查看厨房方案", "调整橱柜布局", "推荐厨房电器"],
            "bathroom": ["查看卫生间方案", "调整卫浴布局", "推荐洁具"],
            "mep": ["查看水电方案", "管路设计", "设备选型"],
            "appliance": ["查看家电清单", "推荐家电", "安装方案"],
            "furniture": ["查看家具方案", "调整家具尺寸", "推荐家具品牌"],
            "door_window": ["查看门窗方案", "更换门窗样式", "尺寸定制"],
            "files": ["上传文件", "查看文件列表", "管理文件夹"],
            "products": ["浏览产品", "搜索产品", "查看产品详情"],
            "identity": ["查看身份信息", "实名认证", "更新个人资料"],
            "notifications": ["查看通知", "标记已读", "通知设置"],
            "ifc_export": ["导出IFC", "查看BIM模型", "设置导出选项"],
            "orchestrator": ["开始设计", "查看预算", "浏览材料", "施工进度"],
        }

        if intent in ("content_publish",):
            # 使用专用的 ContentPublisherAgent 处理产品管理/内容发布
            cp_agent = ContentPublisherAgent()
            try:
                product_intent = ContentPublisherAgent.classify_intent(data.message)
                if product_intent != "create_product" or any(
                    kw in data.message for kw in ["修改", "更新", "下架", "库存", "我的产品", "列表"]
                ):
                    # 产品管理操作
                    reply = await cp_agent.think(
                        f"供应商 {current_user.name} 请求管理产品：{data.message}", user_ctx,
                        db=db, user_id=current_user.id, project_id=data.project_id,
                    )
                else:
                    # 内容发布引导
                    reply = await cp_agent.generate_content_publish_reply(
                        data.message, current_user.name,
                        db=db, user_id=current_user.id, project_id=data.project_id,
                    )
                return await _finalize("content_publisher", reply, suggestions_map["content_publisher"])
            finally:
                await cp_agent.close()

        if intent in ("design",):
            des_agent = DesignerAgent()
            try:
                try:
                    raw_reply = await asyncio.wait_for(
                        des_agent.think(
                            data.message, user_ctx,
                            db=db, user_id=current_user.id, project_id=data.project_id,
                        ),
                        timeout=settings.design_llm_timeout_seconds,
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "designer_llm_timeout: timeout=%.1fs falling back to layouts",
                        settings.design_llm_timeout_seconds,
                    )
                    layouts = await des_agent.generate_layouts(data.message)
                    reply = layouts["reply"]
                    raw_reply = None
                    return await _finalize("designer", reply, suggestions_map["designer"], raw_output=raw_reply)
                # DesignerAgent 的 system_prompt 要求 LLM 输出 JSON，
                # 提取其中的 reply 字段作为用户友好回复
                reply = _extract_reply_from_llm_json(raw_reply)
                # DeepSeek-V4-Pro 推理模型在 max_tokens 不足时会 fallback
                # 到 reasoning_content，导致 reply 为思维链文本。检测到
                # 泄漏时降级到预设布局方案。
                # 同时处理 mock 模式（API key 为空时 _chat 返回 [mock] 占位文本）
                if _looks_like_reasoning_leak(reply) or "稍后重试" in reply or raw_reply.startswith("[mock]"):
                    logger.warning(
                        "designer_reply_leak: falling back to layouts; "
                        "raw_head=%r", raw_reply[:200],
                    )
                    layouts = await des_agent.generate_layouts(data.message)
                    reply = layouts["reply"]
                    raw_reply = None  # fallback 时无原始 JSON
                return await _finalize("designer", reply, suggestions_map["designer"], raw_output=raw_reply)
            finally:
                await des_agent.close()

        elif intent in ("budget",):
            bud_agent = BudgetAgent()
            try:
                # FunctionCall: LLM 可调用 get_budget 工具查询结构化预算数据
                result = await bud_agent.think_with_tools(
                    data.message, user_ctx,
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                reply = result["final_reply"]
                return await _finalize("budget", reply, suggestions_map["budget"])
            finally:
                await bud_agent.close()

        elif intent in ("procurement",):
            proc_agent = ProcurementAgent()
            try:
                # FunctionCall: LLM 可调用 search_materials 工具搜索物料
                result = await proc_agent.think_with_tools(
                    data.message, user_ctx,
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                reply = result["final_reply"]
                return await _finalize("procurement", reply, suggestions_map["procurement"])
            finally:
                await proc_agent.close()

        elif intent in ("construction",):
            cons_agent = ConstructionAgent()
            try:
                # FunctionCall: LLM 可调用 get_construction_progress 查询施工进度
                result = await cons_agent.think_with_tools(
                    data.message, user_ctx,
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                reply = result["final_reply"]
                return await _finalize("construction", reply, suggestions_map["construction"])
            finally:
                await cons_agent.close()

        elif intent in ("settlement",):
            sett_agent = SettlementAgent()
            try:
                # v1.15.x 走查修复：project_id 透传实际生效——查询结算单台账
                # 注入上下文，Agent 基于真实数据回答，不再让用户手抄合同信息
                settlement_ctx = await _load_settlement_context(db, data.project_id)
                if settlement_ctx:
                    user_ctx = f"{user_ctx}\n{settlement_ctx}"
                reply = await sett_agent.think(
                    data.message, user_ctx,
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("settlement", reply, ["查看结算明细", "确认结算", "导出报表"])
            finally:
                await sett_agent.close()

        elif intent in ("qa_inspector",):
            qa_agent = QAInspectorAgent()
            try:
                # FunctionCall: LLM 可调用 run_qa_inspection 执行质量检测
                result = await qa_agent.think_with_tools(
                    data.message, user_ctx,
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                reply = result["final_reply"]
                return await _finalize("qa_inspector", reply, suggestions_map["qa_inspector"])
            finally:
                await qa_agent.close()

        elif intent in ("concierge",):
            conc_agent = ConciergeAgent()
            try:
                reply = await conc_agent.generate_response(
                    data.message, f"业主: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("concierge", reply, suggestions_map["concierge"])
            finally:
                await conc_agent.close()

        elif intent in ("admin", "user_manage", "platform_stats", "identity_review"):
            admin_agent = AdminAgent()
            try:
                reply = await admin_agent.think(
                    data.message, user_ctx,
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                suggestions = ["查看用户列表", "修改用户角色", "平台统计", "审核认证"]
                return await _finalize("admin", reply, suggestions)
            finally:
                await admin_agent.close()

        elif intent in ("ar_measurement",):
            # AR 空间测量引导：返回 ar_scan_trigger 卡片 + 使用指南文本
            reply_lines = [
                "AR 空间测量功能可以帮助您快速测量房间尺寸、墙面面积等数据。",
                "",
                "使用方法：",
                "1. 打开索克家居 App（支持 iOS/Android/鸿蒙）",
                "2. 进入项目后点击「AR 扫描」或「量房」功能",
                "3. 按照指引移动设备扫描房间",
                f"4. 扫描完成后，数据将自动同步到项目 {data.project_id or ''} 中",
                "",
                "支持的功能：",
                "- RoomPlan 全屋扫描（iPhone Pro 系列 LiDAR）",
                "- 视觉 SLAM 空间建模（普通摄像头）",
                "- 激光测距仪辅助校准",
                "- 墙面特征自动识别（门窗、管道、电箱）",
                "- 精度报告生成（RMS 误差分析）",
                "",
                "如果您正在使用移动端 App，可以直接打开 AR 扫描功能开始测量。",
            ]
            reply = "\n".join(reply_lines)
            # v1.1.26: 返回 ar_scan_trigger 卡片类型，前端渲染为可点击的 AR 测量卡片
            await agent_session_service.persist_message(
                db, session, "assistant", reply, agent_type="ar_measurement",
            )
            return AgentResponse(
                agent_type="ar_measurement", reply=reply,
                suggestions=suggestions_map["ar_measurement"],
                session_id=session_id,
                message_type="ar_scan_trigger",
                card_payload={
                    "title": "📏 AR空间测量",
                    "project_id": data.project_id,
                    "sensor_type": "LiDAR",
                    "supported_features": [
                        "RoomPlan 全屋扫描", "视觉 SLAM 空间建模",
                        "激光测距仪辅助校准", "墙面特征自动识别", "精度报告生成",
                    ],
                    "prompt": "点击开始 AR 空间测量，扫描房间生成户型图与测量数据",
                },
                a2ui_cards=None,  # AR 测量用专用卡片类型，不走 A2UI
            )

        elif intent in ("floorplans",):
            reply = (
                "户型管理功能可以帮助您查看、保存和修改户型方案。\n\n"
                "您可以在项目中查看已保存的户型平面图，也可以上传新的户型方案。\n"
                "如需帮助，请告诉我具体想对户型做什么操作。"
            )
            return await _finalize("floorplans", reply, suggestions_map["floorplans"])

        elif intent in ("structural",):
            reply = (
                "土建结构模块支持梁、柱、墙、板等结构元素的设计与分析。\n\n"
                "功能包括：结构计算、承重分析、框架设计、剪力墙布置等。\n"
                "请告诉我具体的结构设计需求，我来帮您分析。"
            )
            return await _finalize("structural", reply, suggestions_map["structural"])

        elif intent in ("lighting",):
            reply = (
                "灯光设计模块支持照明方案规划、照度计算和色温推荐。\n\n"
                "功能包括：灯具选型、轨道灯/筒灯/射灯布置、氛围灯光设计。\n"
                "请告诉我您想为哪个房间设计灯光方案。"
            )
            return await _finalize("lighting", reply, suggestions_map["lighting"])

        elif intent in ("smart_home",):
            reply = (
                "智能家居模块支持设备配置、场景联动和 Matter/Zigbee 协议。\n\n"
                "功能包括：智能开关/插座/窗帘电机配置、传感器联动、温控系统。\n"
                "请告诉我您想配置哪种智能设备或场景。"
            )
            return await _finalize("smart_home", reply, suggestions_map["smart_home"])

        elif intent in ("scene_automation",):
            reply = (
                "场景自动化支持创建和编辑智能场景联动规则。\n\n"
                "常用场景：离家模式（关灯关空调）、回家模式（开灯开窗帘）、"
                "睡眠模式（调暗灯光）、会客模式（全屋明亮）。\n"
                "请告诉我您想创建哪种场景。"
            )
            return await _finalize("scene_automation", reply, suggestions_map["scene_automation"])

        elif intent in ("custom_furniture",):
            reply = (
                "定制家具模块支持参数化设计柜体（衣柜、橱柜、书柜等），"
                "自动计算板材用量和价格。\n\n"
                "功能包括：柜体尺寸设计、板材展开面积/投影面积计算、报价生成。\n"
                "请告诉我您想定制什么家具，以及大概尺寸。"
            )
            return await _finalize("custom_furniture", reply, suggestions_map["custom_furniture"])

        elif intent in ("tasks",):
            reply = (
                "任务协调模块支持施工任务的分派、跟踪和管理。\n\n"
                "功能包括：创建施工任务、分派给工人、更新进度、查看任务列表。\n"
                "请告诉我您想创建什么任务，或者查看哪些任务。"
            )
            return await _finalize("tasks", reply, suggestions_map["tasks"])

        elif intent in ("change_orders",):
            reply = (
                "变更管理模块支持工程变更的申请、审批和跟踪。\n\n"
                "功能包括：发起设计变更、提交变更单、审批流程、变更记录查询。\n"
                "请告诉我您想做什么样的变更。"
            )
            return await _finalize("change_orders", reply, suggestions_map["change_orders"])

        elif intent in ("crews",):
            reply = (
                "工程队管理模块支持班组匹配和施工队调度。\n\n"
                "功能包括：查看可选班组、匹配合适施工队、派工调度、施工队评价。\n"
                "请告诉我您的项目阶段和需求，我来帮您匹配合适的施工队。"
            )
            return await _finalize("crews", reply, suggestions_map["crews"])

        elif intent in ("vr_panorama",):
            reply = (
                "VR 全景查看器支持 360° 沉浸式漫游和场景切换。\n\n"
                "功能包括：全屋漫游、热点信息查看、语音讲解播放、VR 头显支持。\n"
                "请打开 VR 全景页面开始体验，或告诉我您想查看哪个场景。"
            )
            return await _finalize("vr_panorama", reply, suggestions_map["vr_panorama"])

        elif intent in ("ai_render",):
            reply = (
                "AI 渲染模块支持 2D/3D 效果图生成和风格迁移。\n\n"
                "功能包括：一键生成效果图、风格切换（现代/北欧/日式/轻奢）、"
                "配色调整、精度设置。\n"
                "请告诉我您想渲染什么内容，以及想要的风格。"
            )
            return await _finalize("ai_render", reply, suggestions_map["ai_render"])

        elif intent in ("sketch_to_3d",):
            reply = (
                "草图转3D 功能可以将手绘草图智能转换为 3D 模型。\n\n"
                "使用方法：\n"
                "1. 上传手绘户型草图或家具设计图\n"
                "2. AI 自动识别轮廓和尺寸比例\n"
                "3. 生成可编辑的 3D 模型\n"
                "请上传您的草图，我来帮您转换成 3D 模型。"
            )
            return await _finalize("sketch_to_3d", reply, suggestions_map["sketch_to_3d"])

        elif intent in ("soft_furnishing",):
            reply = (
                "软装设计模块支持窗帘、布艺、地毯、饰品等软装配饰的选择与搭配。\n\n"
                "功能包括：窗帘款式设计、布艺搭配、装饰画选配、摆件推荐。\n"
                "请告诉我您想为哪个房间搭配软装。"
            )
            return await _finalize("soft_furnishing", reply, suggestions_map["soft_furnishing"])

        elif intent in ("hard_decoration",):
            reply = (
                "硬装设计模块支持吊顶、墙面装饰、地面铺装等硬装方案设计。\n\n"
                "功能包括：吊顶造型设计、背景墙设计、瓷砖/地板/石材选型。\n"
                "请告诉我您想设计哪个区域的硬装。"
            )
            return await _finalize("hard_decoration", reply, suggestions_map["hard_decoration"])

        elif intent in ("takeoff",):
            takeoff_agent = TakeoffAgent()
            try:
                reply = await takeoff_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("takeoff", reply, suggestions_map["takeoff"])
            finally:
                await takeoff_agent.close()

        elif intent in ("points",):
            reply = (
                "积分系统支持积分累计、等级提升和积分兑换。\n\n"
                "功能包括：查看积分余额、积分兑换商品、会员等级权益。\n"
                "您可以通过完成装修任务和参与平台活动获取积分。"
            )
            return await _finalize("points", reply, suggestions_map["points"])

        elif intent in ("cad_import",):
            reply = (
                "CAD 导入模块支持 DXF/DWG 格式的户型图纸导入。\n\n"
                "功能包括：DXF R12/R14 格式支持、LINE/LWPOLYLINE 实体解析、"
                "自动识别墙体结构。\n"
                "请上传您的 CAD 图纸文件，我来帮您导入并解析。"
            )
            return await _finalize("cad_import", reply, suggestions_map["cad_import"])

        elif intent in ("kitchen",):
            kitchen_agent = KitchenAgent()
            try:
                reply = await kitchen_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("kitchen", reply, suggestions_map["kitchen"])
            finally:
                await kitchen_agent.close()

        elif intent in ("bathroom",):
            bathroom_agent = BathroomAgent()
            try:
                reply = await bathroom_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("bathroom", reply, suggestions_map["bathroom"])
            finally:
                await bathroom_agent.close()

        elif intent in ("mep",):
            mep_agent = MepAgent()
            try:
                reply = await mep_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("mep", reply, suggestions_map["mep"])
            finally:
                await mep_agent.close()

        elif intent in ("appliance",):
            appliance_agent = ApplianceAgent()
            try:
                reply = await appliance_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("appliance", reply, suggestions_map["appliance"])
            finally:
                await appliance_agent.close()

        elif intent in ("furniture",):
            furniture_agent = FurnitureAgent()
            try:
                reply = await furniture_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("furniture", reply, suggestions_map["furniture"])
            finally:
                await furniture_agent.close()

        elif intent in ("door_window",):
            door_window_agent = DoorWindowAgent()
            try:
                reply = await door_window_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("door_window", reply, suggestions_map["door_window"])
            finally:
                await door_window_agent.close()

        elif intent in ("files",):
            files_agent = FilesAgent()
            try:
                reply = await files_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("files", reply, suggestions_map["files"])
            finally:
                await files_agent.close()

        elif intent in ("products",):
            products_agent = ProductsAgent()
            try:
                reply = await products_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("products", reply, suggestions_map["products"])
            finally:
                await products_agent.close()

        elif intent in ("identity",):
            identity_agent = IdentityAgent()
            try:
                reply = await identity_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("identity", reply, suggestions_map["identity"])
            finally:
                await identity_agent.close()

        elif intent in ("notifications",):
            notifications_agent = NotificationsAgent()
            try:
                reply = await notifications_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("notifications", reply, suggestions_map["notifications"])
            finally:
                await notifications_agent.close()

        elif intent in ("ifc_export",):
            ifc_export_agent = IfcExportAgent()
            try:
                reply = await ifc_export_agent.think(
                    data.message, f"用户: {current_user.name}",
                    db=db, user_id=current_user.id, project_id=data.project_id,
                )
                return await _finalize("ifc_export", reply, suggestions_map["ifc_export"])
            finally:
                await ifc_export_agent.close()

        elif intent in ("voice",):
            reply = (
                "语音对话已就绪，您可以直接说出装修需求（如「帮我设计客厅，同时算一下预算」）。\n\n"
                "使用方式：\n"
                "1. 点击输入框旁的话筒按钮进入语音模式\n"
                "2. 按住说话，松手后自动识别\n"
                "3. 识别结果将交给对应的 AI Agent 处理并回复\n\n"
                "支持实时对话、多意图并行调度（「同时/另外/再帮我」）与任务进度查询（「任务进度」）。"
            )
            return await _finalize("voice", reply, ["打开语音输入", "测试语音对话", "查看语音任务"])

        elif intent in _BUSINESS_OPS_INTENTS:
            # v1.15.x 走查修复：商业运营 Agent 真实可用（管理员专用，角色门控见路由头）
            reply = await _build_business_ops_reply(intent, data.message, db, current_user.name)
            return await _finalize(intent, reply, ["查看运营简报", "查看周报数据"])

        else:
            # Unknown intent — fallback to orchestrator general reply
            # v1.15.x 走查修复：intent=general（含「整个装修流程」等总览请求）
            # 调用 OrchestratorAgent 真实回答整体流程，不再返回固定引导话术；
            # LLM 失败时回退固定引导（诚实降级）。
            if intent == "general":
                try:
                    reply = await asyncio.wait_for(
                        agent.think(
                            data.message, user_ctx,
                            db=db, user_id=current_user.id, project_id=data.project_id,
                        ),
                        timeout=settings.harness_agent_timeout_seconds,
                    )
                    # v1.15.x：Orchestrator 输出 JSON 信封（intent/reasoning/reply），
                    # 提取 reply 字段避免把 ```json``` 原样展示给用户
                    reply = _extract_reply_from_llm_json(reply or "")
                    if reply.startswith("[mock]") or "稍后重试" in reply or not reply.strip():
                        reply = ""  # mock/降级占位 → 回退固定引导
                    if reply and reply.strip():
                        return await _finalize("orchestrator", reply, suggestions_map["orchestrator"])
                except Exception:
                    logger.warning("chat.general: orchestrator.think 失败，回退固定引导", exc_info=True)
            reply = f"我理解您的问题是关于「{data.message[:40]}...」的。\n\n请告诉我具体需要什么帮助，例如：开始设计、查看预算、浏览材料、施工进度等。"
            suggestions = suggestions_map["orchestrator"]
            return await _finalize("orchestrator", reply, suggestions)
    finally:
        await agent.close()


@router.post("/chat/stream")
async def chat_stream(  # noqa: C901
    data: AgentMessage,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Agent 聊天 SSE 流式响应 — 逐句/逐词推送回复"""
    # 校验项目归属
    if data.project_id:
        result = await db.execute(select(Project).where(Project.id == data.project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在")
        if current_user.role != "admin" and project.owner_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该项目")

    # ── v1.1.19: Agent 会话持久化 ──
    stream_session = await agent_session_service.get_or_create_session(
        db, current_user.id,
        session_id=data.session_id,
        project_id=data.project_id,
        first_message=data.message,
    )
    stream_session_id = stream_session.id

    # 加载历史（session_id 模式下从 DB 加载）
    db_history = data.history
    if data.session_id and not db_history:
        try:
            db_history = await agent_session_service.get_session_history(
                db, stream_session_id, current_user.id, limit=20,
            )
        except Exception:
            import structlog
            structlog.get_logger("agent").warning(
                "stream_history_load_failed", session_id=stream_session_id, exc_info=True
            )
            db_history = data.history

    # v1.15.5 语境工程：流式路径同样先摘要压缩超长 history（与 /chat 一致）
    try:
        from app.services.context_compaction_service import compact_history
        db_history = await compact_history(db_history, max_turns=10)
    except Exception:
        pass  # 压缩失败保持旧行为（仅取最近 10 条）

    # 构建 history 上下文
    history_ctx = ""
    if db_history:
        recent = db_history[-11:]  # 最多 1 条摘要 + 最近 10 轮
        lines = []
        for h in recent:
            role = h.get("role", "user")
            content = h.get("content", "")[:500]
            agent_t = h.get("agent_type", "")
            prefix = f"[{agent_t}] " if agent_t and role == "assistant" else ""
            if role == "system" and content.startswith("[早前对话摘要]"):
                lines.append(content)  # 摘要消息原样注入
                continue
            lines.append(f"{prefix}{role}: {content}")
        history_ctx = "\n".join(lines)
    user_ctx = f"用户: {current_user.name}"
    if history_ctx:
        user_ctx = f"{history_ctx}\n{user_ctx}"

    # 持久化用户消息
    await agent_session_service.persist_message(
        db, stream_session, "user", data.message,
    )

    # 跨会话长期记忆：自动提取（城市/偏好句式）
    if settings.agent_memory_extract_enabled:
        try:
            from app.services.agent_memory_service import extract_and_store_memories
            # v1.4.x：stream chat 在项目上下文时，记忆提取归属 project scope（借鉴 YC QM）
            mem_scope = "project" if data.project_id else "personal"
            await extract_and_store_memories(
                db, current_user.id, data.message, source="chat",
                scope=mem_scope, project_id=data.project_id,
            )
        except Exception:
            import structlog
            structlog.get_logger("agent").debug("memory_extract_failed_stream", exc_info=True)

    # 时间/空间感知 + 长期记忆注入（跨会话智能）
    try:
        from app.services.agent_context_service import build_agent_context
        # v1.4.x：stream 端点项目上下文时注入 project scope 记忆（借鉴 YC QM）
        # v1.8.x：location（GPS）注入空间感知 + 周边真实 POI（LBS 闭环）
        agent_ctx = await build_agent_context(
            db, current_user.id, project_id=data.project_id, location=data.location,
        )
        if agent_ctx:
            user_ctx = f"{agent_ctx}\n{user_ctx}"
    except Exception:
        import structlog
        structlog.get_logger("agent").debug("agent_context_build_failed_stream", exc_info=True)

    # Hybrid routing
    agent = OrchestratorAgent()

    # v1.15.x 走查修复：显式 agent_type 校验前置到 SSE 响应创建之前——
    # 未知 agent_type 此前被静默路由答非所问；商业运营 Agent 仅管理员可用。
    precomputed_explicit_intent = AGENT_TYPE_TO_INTENT.get(data.agent_type)
    if data.agent_type and data.agent_type != "orchestrator" and not precomputed_explicit_intent:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"未知的 agent_type: {data.agent_type}（可用 Agent 列表见 /api/a2a/agents）",
        )
    if precomputed_explicit_intent and _business_ops_forbidden(precomputed_explicit_intent, current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_BUSINESS_OPS_FORBIDDEN_DETAIL,
        )

    async def generate_sse():
        nonlocal user_ctx  # v1.14.x: user_ctx 在闭包内被 _inject_preference_hint 更新，需声明 nonlocal
        # v1.14.x SSE 预热：classify/think 前立即发送初始事件，避免首 token 长时间无反馈
        warmup = json.dumps({'event': 'thinking_step', 'content': '开始分析您的请求…', 'agent_type': 'orchestrator'})
        yield f"data: {warmup}\n\n"
        await asyncio.sleep(0.01)

        classification = None  # v1.1.29: always defined for closure safety
        try:
            # 若客户端显式指定了 agent_type（非 orchestrator），直接路由到对应 Agent
            explicit_intent = precomputed_explicit_intent
            if explicit_intent:
                intent = explicit_intent
            else:
                classification = await agent.classify_intent(
                    data.message, db=db, user_id=current_user.id,
                    project_id=data.project_id,
                )
                intent = classification.get("intent", "general")
            # SSE 响应已开始无法再返回 403，以 error 事件拒绝并结束流
            if _business_ops_forbidden(intent, current_user):
                payload = {'event': 'error', 'content': _BUSINESS_OPS_FORBIDDEN_DETAIL, 'status': 403}
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                return

            # v1.4.x 意图成本路由观测：记录每次意图解析的成本档位（best-effort）
            try:
                from app.metrics import intent_cost_tier_total
                tier = "economy" if intent in settings.economy_intent_list else "standard"
                intent_cost_tier_total.labels(intent=intent, tier=tier).inc()
            except Exception:
                pass

            # v1.13.3（全链路闭环补齐）：/chat/stream 补 L4 偏好注入（与 /chat 对齐）
            try:
                user_ctx = await _inject_preference_hint(db, current_user.id, intent, user_ctx)
            except Exception:
                import structlog
                structlog.get_logger("agent").debug(
                    "stream_pref_hint_failed", exc_info=True,
                )

            # 真流式 Agent：LLM 模式下使用 think_stream() 逐 token 推送
            stream_agent = None
            stream_msg = None
            stream_ctx = None
            raw_reply_for_cards: str | None = None  # v1.2.3: 结构化 JSON 用于 A2UI 卡片生成

            # 获取回复文本（与 /chat 相同逻辑）
            if intent in ("content_publish",):
                cp_agent = ContentPublisherAgent()
                try:
                    product_intent = ContentPublisherAgent.classify_intent(data.message)
                    if product_intent != "create_product" or any(
                        kw in data.message for kw in ["修改", "更新", "下架", "库存", "我的产品", "列表"]
                    ):
                        reply = await cp_agent.think(
                            f"供应商 {current_user.name} 请求管理产品：{data.message}", user_ctx,
                            db=db, user_id=current_user.id, project_id=data.project_id,
                        )
                    else:
                        reply = await cp_agent.generate_content_publish_reply(
                            data.message, current_user.name,
                            db=db, user_id=current_user.id, project_id=data.project_id,
                        )
                finally:
                    await cp_agent.close()
            elif intent in ("design",):
                des_agent = DesignerAgent()
                try:
                    try:
                        raw_reply = await asyncio.wait_for(
                            des_agent.think(
                                data.message, user_ctx,
                                db=db, user_id=current_user.id, project_id=data.project_id,
                            ),
                            timeout=settings.design_llm_timeout_seconds,
                        )
                    except asyncio.TimeoutError:
                        # 超时确定性兜底：deepseek 生成复杂设计 JSON 可能 40-60s，
                        # 超时秒回 3 套预置户型，避免用户长时间等待（诚实标注无 AI 原始 JSON）。
                        logger.warning(
                            "designer_llm_timeout_stream: timeout=%.1fs falling back to layouts",
                            settings.design_llm_timeout_seconds,
                        )
                        layouts = await des_agent.generate_layouts(data.message)
                        reply = layouts["reply"]
                        raw_reply_for_cards = None
                    else:
                        raw_reply_for_cards = raw_reply  # v1.2.3: 保存原始 JSON 用于 A2UI 卡片
                        reply = _extract_reply_from_llm_json(raw_reply)
                        if _looks_like_reasoning_leak(reply) or "稍后重试" in reply or raw_reply.startswith("[mock]"):
                            logger.warning(
                                "designer_reply_leak_stream: falling back to layouts; "
                                "raw_head=%r", raw_reply[:200],
                            )
                            layouts = await des_agent.generate_layouts(data.message)
                            reply = layouts["reply"]
                            raw_reply_for_cards = None  # fallback 时无原始 JSON
                finally:
                    await des_agent.close()
            elif intent in ("budget",):
                # 与 /chat 对齐：FunctionCall 工具调用（get_budget）后流式推送最终回复
                bud_agent = BudgetAgent()
                try:
                    _tool_result = await bud_agent.think_with_tools(
                        data.message, user_ctx,
                        db=db, user_id=current_user.id, project_id=data.project_id,
                    )
                    reply = _tool_result["final_reply"]
                finally:
                    await bud_agent.close()
            elif intent in ("procurement",):
                proc_agent = ProcurementAgent()
                try:
                    _tool_result = await proc_agent.think_with_tools(
                        data.message, user_ctx,
                        db=db, user_id=current_user.id, project_id=data.project_id,
                    )
                    reply = _tool_result["final_reply"]
                finally:
                    await proc_agent.close()
            elif intent in ("construction",):
                cons_agent = ConstructionAgent()
                try:
                    _tool_result = await cons_agent.think_with_tools(
                        data.message, user_ctx,
                        db=db, user_id=current_user.id, project_id=data.project_id,
                    )
                    reply = _tool_result["final_reply"]
                finally:
                    await cons_agent.close()
            elif intent in ("settlement",):
                # v1.15.x 走查修复：注入真实结算台账（与 /chat 对齐）
                settlement_ctx = await _load_settlement_context(db, data.project_id)
                if settlement_ctx:
                    user_ctx = f"{user_ctx}\n{settlement_ctx}"
                stream_agent = SettlementAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("qa_inspector",):
                qa_agent = QAInspectorAgent()
                try:
                    _tool_result = await qa_agent.think_with_tools(
                        data.message, user_ctx,
                        db=db, user_id=current_user.id, project_id=data.project_id,
                    )
                    reply = _tool_result["final_reply"]
                finally:
                    await qa_agent.close()
            elif intent in ("concierge",):
                conc_agent = ConciergeAgent()
                try:
                    reply = await conc_agent.generate_response(
                        data.message, f"业主: {current_user.name}",
                        db=db, user_id=current_user.id, project_id=data.project_id,
                    )
                finally:
                    await conc_agent.close()
            elif intent in ("admin", "user_manage", "platform_stats", "identity_review"):
                stream_agent = AdminAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("ar_measurement",):
                # AR 测量引导：与 chat_with_agent 中 ar_measurement 分支保持一致
                reply_lines = [
                    "AR 空间测量功能可以帮助您快速测量房间尺寸、墙面面积等数据。",
                    "",
                    "使用方法：",
                    "1. 打开索克家居 App（支持 iOS/Android/鸿蒙）",
                    "2. 进入项目后点击「AR 扫描」或「量房」功能",
                    "3. 按照指引移动设备扫描房间",
                    f"4. 扫描完成后，数据将自动同步到项目 {data.project_id or ''} 中",
                    "",
                    "支持的功能：",
                    "- RoomPlan 全屋扫描（iPhone Pro 系列 LiDAR）",
                    "- 视觉 SLAM 空间建模（普通摄像头）",
                    "- 激光测距仪辅助校准",
                    "- 墙面特征自动识别（门窗、管道、电箱）",
                    "- 精度报告生成（RMS 误差分析）",
                    "",
                    "如果您正在使用移动端 App，可以直接打开 AR 扫描功能开始测量。",
                ]
                reply = "\n".join(reply_lines)
            elif intent in ("floorplans",):
                reply = "户型管理功能可以帮助您查看、保存和修改户型方案。您可以在项目中查看已保存的户型平面图。"
            elif intent in ("structural",):
                reply = "土建结构模块支持梁、柱、墙、板等结构元素的设计与分析。请告诉我具体的结构设计需求。"
            elif intent in ("lighting",):
                reply = "灯光设计模块支持照明方案规划、照度计算和色温推荐。请告诉我您想为哪个房间设计灯光方案。"
            elif intent in ("smart_home",):
                reply = "智能家居模块支持设备配置、场景联动和 Matter/Zigbee 协议。请告诉我您想配置哪种智能设备。"
            elif intent in ("scene_automation",):
                reply = "场景自动化支持创建和编辑智能场景联动规则，如离家模式、回家模式、睡眠模式等。"
            elif intent in ("custom_furniture",):
                reply = "定制家具模块支持参数化设计柜体（衣柜、橱柜、书柜等），自动计算板材用量和价格。"
            elif intent in ("tasks",):
                reply = "任务协调模块支持施工任务的分派、跟踪和管理。请告诉我您想创建或查看什么任务。"
            elif intent in ("change_orders",):
                reply = "变更管理模块支持工程变更的申请、审批和跟踪。请告诉我您想做什么样的变更。"
            elif intent in ("crews",):
                reply = "工程队管理模块支持班组匹配和施工队调度。请告诉我您的项目需求，我来帮您匹配合适的施工队。"
            elif intent in ("vr_panorama",):
                reply = "VR 全景查看器支持 360° 沉浸式漫游和场景切换。请打开 VR 全景页面开始体验。"
            elif intent in ("ai_render",):
                reply = "AI 渲染模块支持 2D/3D 效果图生成和风格迁移。请告诉我您想渲染什么内容。"
            elif intent in ("sketch_to_3d",):
                reply = "草图转3D 功能可以将手绘草图智能转换为 3D 模型。请上传您的草图，我来帮您转换。"
            elif intent in ("soft_furnishing",):
                reply = "软装设计模块支持窗帘、布艺、地毯、饰品等软装配饰的选择与搭配。"
            elif intent in ("hard_decoration",):
                reply = "硬装设计模块支持吊顶、墙面装饰、地面铺装等硬装方案设计。"
            elif intent in ("takeoff",):
                stream_agent = TakeoffAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("points",):
                reply = "积分系统支持积分累计、等级提升和积分兑换。您可以通过完成装修任务获取积分。"
            elif intent in ("cad_import",):
                reply = "CAD 导入模块支持 DXF/DWG 格式的户型图纸导入和墙体解析。"
            elif intent in ("kitchen",):
                stream_agent = KitchenAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("bathroom",):
                stream_agent = BathroomAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("mep",):
                stream_agent = MepAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("appliance",):
                stream_agent = ApplianceAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("furniture",):
                stream_agent = FurnitureAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("door_window",):
                stream_agent = DoorWindowAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("files",):
                stream_agent = FilesAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("products",):
                stream_agent = ProductsAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("identity",):
                stream_agent = IdentityAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("notifications",):
                stream_agent = NotificationsAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("ifc_export",):
                stream_agent = IfcExportAgent()
                stream_msg = data.message
                stream_ctx = user_ctx
            elif intent in ("voice",):
                reply = (
                    "语音对话已就绪，您可以直接说出装修需求。点击输入框旁的话筒按钮进入语音模式，"
                    "支持实时对话、多意图并行调度与任务进度查询（「任务进度」）。"
                )
            elif intent in _BUSINESS_OPS_INTENTS:
                # v1.15.x 走查修复：商业运营 Agent（管理员专用，角色门控见路由头）
                reply = await _build_business_ops_reply(intent, data.message, db, current_user.name)
            elif intent == "general":
                # v1.15.x 走查修复：general（含「整个装修流程」总览请求）走
                # Orchestrator 真实回答。Orchestrator 输出 JSON 信封，先提取
                # reply 再假流式推送（避免 ```json``` 信封流给用户）
                try:
                    _general_reply = await asyncio.wait_for(
                        agent.think(
                            data.message, user_ctx,
                            db=db, user_id=current_user.id, project_id=data.project_id,
                        ),
                        timeout=settings.harness_agent_timeout_seconds,
                    )
                    reply = _extract_reply_from_llm_json(_general_reply or "")
                    if reply.startswith("[mock]") or "稍后重试" in reply or not reply.strip():
                        reply = f"我理解您的问题是关于「{data.message[:40]}...」的。\n\n请告诉我具体需要什么帮助，例如：开始设计、查看预算、浏览材料、施工进度等。"
                except Exception:
                    logger.warning("chat_stream.general: orchestrator.think 失败，回退固定引导", exc_info=True)
                    reply = f"我理解您的问题是关于「{data.message[:40]}...」的。\n\n请告诉我具体需要什么帮助，例如：开始设计、查看预算、浏览材料、施工进度等。"
            else:
                reply = f"我理解您的问题是关于「{data.message[:40]}...」的。\n\n请告诉我具体需要什么帮助，例如：开始设计、查看预算、浏览材料、施工进度等。"

            # SSE 流式推送
            # 将 intent 反向映射为 agent_type，与非流式接口返回值保持一致
            # （如 intent="design" → agent_type="designer"）
            _intent_to_agent_type = {
                "design": "designer",
                "content_publish": "content_publisher",
                "ar_measurement": "ar_measurement",
                "floorplans": "floorplans",
                "structural": "structural",
                "lighting": "lighting",
                "smart_home": "smart_home",
                "scene_automation": "scene_automation",
                "custom_furniture": "custom_furniture",
                "tasks": "tasks",
                "change_orders": "change_orders",
                "crews": "crews",
                "vr_panorama": "vr_panorama",
                "ai_render": "ai_render",
                "sketch_to_3d": "sketch_to_3d",
                "soft_furnishing": "soft_furnishing",
                "hard_decoration": "hard_decoration",
                "takeoff": "takeoff",
                "points": "points",
                "cad_import": "cad_import",
                # v1.1.21 新增
                "kitchen": "kitchen",
                "bathroom": "bathroom",
                "mep": "mep",
                "appliance": "appliance",
                "furniture": "furniture",
                "door_window": "door_window",
                "files": "files",
                "products": "products",
                "identity": "identity",
                "notifications": "notifications",
                "ifc_export": "ifc_export",
                # v1.15.x 商业运营 Agent + general（orchestrator）
                "marketing": "marketing",
                "competitor_research": "competitor_research",
                "growth": "growth",
                "finance_recon": "finance_recon",
                "general": "orchestrator",
                "voice": "voice",
            }

            # ── v1.1.29: 发送思考步骤事件 ──
            # Step 1: 意图分类/路由完成
            if explicit_intent:
                payload = {
                    'event': 'thinking_step',
                    'content': f'直接路由至 {intent} Agent',
                    'agent_type': 'orchestrator',
                }
                yield f"data: {json.dumps(payload)}\n\n"
            elif classification:
                reason = classification.get("reasoning", f"路由至 {intent}")
                payload = {
                    'event': 'thinking_step',
                    'content': f'分析用户意图：{reason[:120]}',
                    'agent_type': 'orchestrator',
                }
                yield f"data: {json.dumps(payload)}\n\n"
                await asyncio.sleep(0.05)

            # Step 2: Agent 调度
            agent_name = _intent_to_agent_type.get(intent, intent)
            if stream_agent is not None:
                payload = {
                    'event': 'thinking_step',
                    'content': f'调度 {agent_name} Agent 生成回复',
                    'agent_type': agent_name,
                }
                yield f"data: {json.dumps(payload)}\n\n"
            else:
                payload = {
                    'event': 'thinking_step',
                    'content': f'{agent_name} Agent 准备回复',
                    'agent_type': agent_name,
                }
                yield f"data: {json.dumps(payload)}\n\n"
            await asyncio.sleep(0.05)
            agent_type_meta = _intent_to_agent_type.get(intent, intent)
            # v1.1.26: ar_measurement 返回 ar_scan_trigger 卡片类型
            message_type_meta = "ar_scan_trigger" if intent == "ar_measurement" else "text"
            card_payload_meta = None
            if intent == "ar_measurement":
                card_payload_meta = {
                    "title": "📏 AR空间测量",
                    "project_id": data.project_id,
                    "sensor_type": "LiDAR",
                    "supported_features": [
                        "RoomPlan 全屋扫描", "视觉 SLAM 空间建模",
                        "激光测距仪辅助校准", "墙面特征自动识别", "精度报告生成",
                    ],
                    "prompt": "点击开始 AR 空间测量，扫描房间生成户型图与测量数据",
                }
            meta_data = json.dumps({
                'event': 'meta', 'agent_type': agent_type_meta,
                'session_id': stream_session_id,
                'message_type': message_type_meta,
                'card_payload': card_payload_meta,
            })
            yield f"data: {meta_data}\n\n"
            await asyncio.sleep(0.05)

            accumulated_text = ""  # 累积完整回复用于持久化

            if stream_agent is not None:
                # 真流式：LLM 逐 token 产出，用户即时看到内容
                try:
                    async for chunk in stream_agent.think_stream(
                        stream_msg, stream_ctx,
                        db=db, user_id=current_user.id, project_id=data.project_id,
                    ):
                        accumulated_text += chunk
                        yield f"data: {json.dumps({'event': 'token', 'content': chunk})}\n\n"
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 流中断也必须向前端送达 error 事件
                    # v1.3.1: 流式 Agent 异常 → 诚实送达 error 事件而非静默断开。
                    # 若无 error/done，前端 for-await 会在流关闭时自然结束且 isLoading
                    # 永不复位（输入栏禁用 + typing 常驻），故此处必须显式报错。
                    logger.warning(
                        "chat_stream_agent_error: intent=%s error=%s", intent, exc,
                    )
                    error_msg = (str(exc)[:120]) or "Agent 生成回复时发生异常"
                    payload = {
                        'event': 'error',
                        'content': f'Agent 生成回复失败: {error_msg}',
                        'agent_type': agent_type_meta,
                    }
                    yield f"data: {json.dumps(payload)}\n\n"
                finally:
                    await stream_agent.close()
            else:
                # 假流式：已获取完整 reply，按句子/词组分块推送（mock 模式 / Designer JSON）
                accumulated_text = reply  # 假流式已有完整文本
                paragraphs = reply.split("\n\n")
                for p_idx, para in enumerate(paragraphs):
                    if p_idx > 0:
                        yield f"data: {json.dumps({'event': 'token', 'content': chr(10) + chr(10)})}\n\n"
                        await asyncio.sleep(0.1)

                    lines = para.split("\n")
                    for l_idx, line in enumerate(lines):
                        if l_idx > 0:
                            yield f"data: {json.dumps({'event': 'token', 'content': chr(10)})}\n\n"
                            await asyncio.sleep(0.03)

                        sents = line.replace("？", "?\x00").replace("！", "!\x00").replace("。", "。\x00").split("\x00")
                        for sent in sents:
                            sent = sent.strip()
                            if not sent:
                                continue
                            i = 0
                            while i < len(sent):
                                chunk = sent[i:i + 4]
                                i += len(chunk)
                                yield f"data: {json.dumps({'event': 'token', 'content': chunk})}\n\n"
                                await asyncio.sleep(0.03)

            # 持久化 assistant 消息
            if accumulated_text:
                try:
                    await agent_session_service.persist_message(
                        db, stream_session, "assistant", accumulated_text,
                        agent_type=agent_type_meta,
                    )
                except Exception:
                    import structlog
                    structlog.get_logger("agent").warning(
                        "session_persist_failed", session_id=stream_session_id, exc_info=True
                    )

            # 发送结束信号（含 session_id 和 A2UI 卡片）
            done_payload: dict = {'event': 'done', 'session_id': stream_session_id}
            # v1.2.3: 优先使用 raw_reply_for_cards（结构化 JSON），fallback 到 accumulated_text
            a2ui_source = raw_reply_for_cards or accumulated_text
            if a2ui_source:
                a2ui_cards = _generate_a2ui_cards(agent_type_meta, a2ui_source)
                if a2ui_cards:
                    done_payload['a2ui_cards'] = a2ui_cards
            yield f"data: {json.dumps(done_payload)}\n\n"

        finally:
            await agent.close()

    return StreamingResponse(
        generate_sse(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/design", response_model=DesignPlanResponse)
async def request_design(
    data: DesignRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = DesignerAgent()
    try:
        # 全链路记忆（写侧闭环）：提取用户需求中的偏好/城市入长期记忆
        await _extract_and_inject_agent_context(
            db, current_user, data.message, "", project_id=data.project_id,
        )
        msg = data.message
        if data.room_info:
            msg = f"户型信息: {data.room_info}\n\n用户需求: {data.message}"

        layouts = await agent.generate_layouts(msg)

        # 空间规划：逐套方案摘要 + 生成说明（brief 已含方案名）
        plan_summary = "；".join(p["brief"] for p in layouts["plans"])
        space_planning = f"{plan_summary}\n\n{layouts['reply']}"

        # 风格建议：推荐方案（generate_layouts 已输出可读方案名，如"方案B"）
        style_suggestion = f"推荐方案：{layouts['recommendation']}"

        # 动线分析：对推荐方案房间运行真实动线分析（确定性算法）
        rec_plan = layouts["plans"][1] if len(layouts["plans"]) > 1 else layouts["plans"][0]
        circulation = agent.analyze_circulation(rec_plan["rooms"])
        circulation_analysis = circulation.get("reply", "未提供动线分析")

        return DesignPlanResponse(
            space_planning=space_planning,
            style_suggestion=style_suggestion,
            circulation_analysis=circulation_analysis,
            material_plan="\n".join(layouts["materials"]),
            full_reply=json.dumps(layouts, ensure_ascii=False, indent=2),
        )
    finally:
        await agent.close()


@router.post("/design/circulation")
async def analyze_circulation(
    data: CirculationAnalysisRequest,
    current_user: User = Depends(get_current_user),
):
    """F28 智能布局动线分析：访客/家务/居住三条动线评分 + 冲突检测 + 优化建议"""
    agent = DesignerAgent()
    try:
        return agent.analyze_circulation(data.rooms)
    finally:
        await agent.close()


# ── v1.2.8 讨论式方案交互端点 ──
# 借鉴 Qwen-Audio-3.0-Realtime "能聊天更能办事"：LLM 生成多方案 + 语音调整修订
# 主路径走 WS FunctionCall 工具；此 REST 端点为降级/非语音输入路径


class DesignProposalRequest(BaseModel):
    requirement: str = Field(..., description="用户设计需求原文")
    session_id: str = Field("", description="语音会话ID（可选，供跨轮修订）")


class DesignProposalReviseRequest(BaseModel):
    change: str = Field(..., description="用户调整指令原文（如「加中岛」）")
    session_id: str = Field("", description="语音会话ID")


@router.post("/design/proposals")
async def generate_design_proposals(
    data: DesignProposalRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """生成 2-3 套差异化设计方案（讨论式交互入口）

    主路径：WS FunctionCall 工具 generate_design_proposals
    降级路径：此 REST 端点（WS 不可用 / 非语音输入时）
    """
    from app.services.design_proposal_service import generate_proposals

    # v1.10.x 全链路记忆：提取用户需求偏好入长期记忆 + 注入时间/空间/记忆上下文
    user_ctx = await _extract_and_inject_agent_context(
        db, current_user, data.requirement, "",
    )
    requirement = f"{user_ctx}\n{data.requirement}" if user_ctx else data.requirement
    # 缓存隔离硬约束：session_id 强制以当前用户 ID 命名空间，
    # 防止客户端传他人 session_id 跨用户读写缓存方案（IDOR）。
    session_id = f"proposal_{current_user.id}"
    if data.session_id:
        session_id = f"proposal_{current_user.id}:{data.session_id}"
    result = await generate_proposals(requirement, session_id)
    return {
        "proposals": [p.model_dump() for p in result.proposals],
        "session_id": result.session_id,
        "source": result.proposals[0].source if result.proposals else "unknown",
    }


@router.post("/design/proposals/{proposal_id}/revise")
async def revise_design_proposal(
    proposal_id: str,
    data: DesignProposalReviseRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """修订指定设计方案（讨论式交互调整）

    主路径：WS FunctionCall 工具 update_design_proposal
    降级路径：此 REST 端点
    """
    from app.services.design_proposal_service import revise_proposal

    # v1.10.x 全链路记忆：提取用户调整指令偏好入长期记忆 + 注入时间/空间/记忆上下文
    user_ctx = await _extract_and_inject_agent_context(
        db, current_user, data.change, "",
    )
    change = f"{user_ctx}\n{data.change}" if user_ctx else data.change
    # 缓存隔离硬约束：session_id 强制以当前用户 ID 命名空间，
    # 防止客户端传他人 session_id 跨用户读写缓存方案（IDOR）。
    session_id = f"proposal_{current_user.id}"
    if data.session_id:
        session_id = f"proposal_{current_user.id}:{data.session_id}"
    revised = await revise_proposal(proposal_id, change, session_id)
    if revised is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"未找到方案 {proposal_id}，请先调用 /design/proposals 生成方案",
        )
    return {"proposal": revised.model_dump(), "proposal_id": proposal_id}


@router.post("/budget", response_model=BudgetAnalysisResponse)
async def analyze_budget(
    data: AgentMessage,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    import structlog
    agent_logger = structlog.get_logger("agent")
    agent_logger.info(
        "agent_budget_request",
        user_id=current_user.id, project_id=data.project_id or "", message=data.message[:80],
    )
    agent = BudgetAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"业主: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        agent_logger.info("agent_budget_ctx_ready", ctx_len=len(user_ctx))
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        agent_logger.info("agent_budget_reply", reply_len=len(reply), reply_preview=reply[:80])
        # v1.15.x 走查修复：结构化字段此前与 full_reply 完全相同（同一全文复制
        # 四次），前端无法分区渲染。现在按 markdown 分节提取：summary=开头摘要、
        # category_breakdown=明细/拆解小节、cost_saving_tips=省钱/建议小节。
        sections = _split_markdown_sections(reply)
        return BudgetAnalysisResponse(
            summary=_pick_section(sections, ("结论", "总价", "总预算", "报价")),
            category_breakdown=_pick_section(sections, ("明细", "分类", "分项", "拆解", "预算分配", "清单")),
            cost_saving_tips=_pick_section(sections, ("省钱", "节省", "建议", "提示", "省", "Tips")),
            full_reply=reply,
        )
    finally:
        await agent.close()


@router.post("/procurement", response_model=ProcurementAnalysisResponse)
async def analyze_procurement(
    data: AgentMessage,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = ProcurementAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"采购经理: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        # v1.15.x 走查修复：结构化字段提取（此前三个字段与 full_reply 完全相同）
        sections = _split_markdown_sections(reply)
        return ProcurementAnalysisResponse(
            purchase_plan=_pick_section(sections, ("采购", "清单", "主材", "计划", "方案")),
            supplier_recommendation=_pick_section(sections, ("供应商", "推荐", "品牌", "渠道")),
            timeline=_pick_section(sections, ("时间", "节点", "到货", "排期", "工期", "进度")),
            full_reply=reply,
        )
    finally:
        await agent.close()


@router.post("/construction", response_model=ConstructionPlanResponse)
async def plan_construction(
    data: AgentMessage,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = ConstructionAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"工长: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        # v1.15.x 走查修复：结构化字段提取（此前三个字段与 full_reply 完全相同）
        sections = _split_markdown_sections(reply)
        return ConstructionPlanResponse(
            phases=_pick_section(sections, ("阶段", "工序", "步骤", "施工安排", "流程")),
            schedule=_pick_section(sections, ("工期", "时间", "排期", "进度", "计划", "节点")),
            quality_checklist=_pick_section(sections, ("验收", "检查", "质检", "清单", "标准", "质量")),
            full_reply=reply,
        )
    finally:
        await agent.close()


@router.post("/construction/publish-tasks")
async def construction_publish_tasks(
    project_id: str,
    sub_roles: list[str] | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """施工 Agent 根据位置和项目信息发布工种任务到任务池"""
    from sqlalchemy import select as sql_select
    from app.models.orchestrator_task import OrchestratorTask
    from app.services import points_service

    # 校验项目归属
    await verify_project_access(project_id=project_id, current_user=current_user, db=db)

    # 获取项目信息
    result = await db.execute(sql_select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    project_info = {
        "project_id": project.id,
        "project_name": project.name,
        "address": project.address or "",
        "project_type": project.project_type,
        "total_area": project.total_area or 0,
    }

    agent = ConstructionAgent()
    try:
        sub_task_data = agent.generate_sub_task_cards(
            project_info=project_info,
            sub_roles=sub_roles,
            location=project.address or None,
        )
    finally:
        await agent.close()

    # 将子任务写入任务池
    created_tasks = []
    for task_data in sub_task_data["tasks"]:
        task = OrchestratorTask(
            project_id=project_id,
            task_type=task_data["task_type"],
            title=task_data["title"],
            description=task_data["description"],
            assigned_agent="construction",
            claimable=True,
            claim_role="contractor",
            priority=7,
            created_by=current_user.id,
            status="pending",
        )
        db.add(task)
        created_tasks.append(task)

    await db.commit()

    # WebSocket 推送任务
    for task in created_tasks:
        await ws_manager.broadcast_to_project(project_id, "task.created", {
            "task_id": task.id,
            "title": task.title,
            "task_type": task.task_type,
            "claim_role": task.claim_role,
            "priority": task.priority,
        })

    # 奖励积分
    await points_service.earn_points(
        db, current_user.id, "product_publish",
        reference_id=project_id,
        description=f"发布工种施工任务: {project.name}",
    )

    return {
        "agent_type": "construction",
        "reply": sub_task_data["reply"],
        "sub_roles": sub_task_data["sub_roles"],
        "tasks_created": len(created_tasks),
        "task_ids": [t.id for t in created_tasks],
    }


# === v1.1.21 新增专用 Agent 端点 ===


@router.post("/kitchen", response_model=SimpleAgentResponse)
async def kitchen_design_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """厨房设计 Agent — 提供厨房空间规划、橱柜布局和功能分区建议"""
    import structlog
    agent_logger = structlog.get_logger("agent")
    agent_logger.info(
        "agent_kitchen_request",
        user_id=current_user.id, project_id=data.project_id or "", message=data.message[:80],
    )
    agent = KitchenAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        agent_logger.info("agent_kitchen_ctx_ready", ctx_len=len(user_ctx))
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        agent_logger.info("agent_kitchen_reply", reply_len=len(reply), reply_preview=reply[:80])
        return SimpleAgentResponse(
            agent_type="kitchen",
            reply=reply,
            suggestions=["厨房布局方案", "橱柜选型", "水电点位规划", "台面材质推荐"],
        )
    finally:
        await agent.close()


@router.post("/bathroom", response_model=SimpleAgentResponse)
async def bathroom_design_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """卫浴设计 Agent — 提供卫生间/浴室空间规划和干湿分离方案"""
    agent = BathroomAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        return SimpleAgentResponse(
            agent_type="bathroom",
            reply=reply,
            suggestions=["干湿分离方案", "洁具选型建议", "防水施工指南", "瓷砖搭配推荐"],
        )
    finally:
        await agent.close()


@router.post("/mep", response_model=SimpleAgentResponse)
async def mep_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """MEP/HVAC Agent — 暖通、给排水、电气系统设计与管线综合"""
    agent = MepAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        return SimpleAgentResponse(
            agent_type="mep",
            reply=reply,
            suggestions=["空调方案设计", "新风系统规划", "水电点位布置", "管线综合协调"],
        )
    finally:
        await agent.close()


@router.post("/appliance", response_model=SimpleAgentResponse)
async def appliance_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """家电 Agent — 家电产品推荐、能效评估与智能配置"""
    agent = ApplianceAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        return SimpleAgentResponse(
            agent_type="appliance",
            reply=reply,
            suggestions=["家电产品推荐", "能效对比", "嵌入式尺寸确认", "智能联动配置"],
        )
    finally:
        await agent.close()


@router.post("/furniture", response_model=SimpleAgentResponse)
async def furniture_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """家具目录 Agent — 家具产品查询、风格搭配与尺寸适配"""
    agent = FurnitureAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        return SimpleAgentResponse(
            agent_type="furniture",
            reply=reply,
            suggestions=["浏览家具目录", "风格搭配推荐", "尺寸适配检查", "生成家具清单"],
        )
    finally:
        await agent.close()


@router.post("/door-window", response_model=SimpleAgentResponse)
async def door_window_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """门窗/防水 Agent — 门窗选型、安装标准与防水工程指导"""
    agent = DoorWindowAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        return SimpleAgentResponse(
            agent_type="door-window",
            reply=reply,
            suggestions=["门窗选型建议", "尺寸测量指南", "防水方案设计", "安装验收标准"],
        )
    finally:
        await agent.close()


@router.post("/files", response_model=SimpleAgentResponse)
async def files_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """文件管理 Agent — 项目文档、图纸、合同的版本管理与共享"""
    agent = FilesAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        return SimpleAgentResponse(
            agent_type="files",
            reply=reply,
            suggestions=["上传文件", "查看图纸", "版本对比", "文件归档导出"],
        )
    finally:
        await agent.close()


@router.post("/products", response_model=SimpleAgentResponse)
async def products_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """产品管理 Agent — 建材/家居产品上架、更新与供应商管理"""
    agent = ProductsAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        return SimpleAgentResponse(
            agent_type="products",
            reply=reply,
            suggestions=["创建产品", "编辑产品信息", "查看产品列表", "管理库存"],
        )
    finally:
        await agent.close()


@router.get("/projects/{project_id}/weekly-briefing")
async def project_weekly_briefing(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """v1.15.7 用户侧项目周报（Long-Horizon 主动服务，Vinci2「有问必答→主动服务」借鉴）。

    项目 owner（或 admin）获取六段确定性数据（数据源逐段标注）+ AI 周度建议
    （economy 档 best-effort，失败诚实标 error）。flag 关闭 503 诚实报错。
    可被 FC 定时触发器批量拉取做主动推送（P2 路线图，见 frontier-borrowing 文档）。
    """
    settings_local = get_settings()
    if not settings_local.project_weekly_briefing_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="项目周报未启用（project_weekly_briefing_enabled=False）",
        )
    # 归属校验（对齐 /chat 项目校验：404 + 非 owner 非 admin 403）
    result = await db.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在")
    if current_user.role != "admin" and project.owner_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该项目")

    from app.agents.orchestrator import OrchestratorAgent

    orch = OrchestratorAgent()
    try:
        return await orch.generate_project_weekly_briefing(db, project_id)
    finally:
        await orch.close()


@router.post("/identity", response_model=SimpleAgentResponse)
async def identity_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """身份认证 Agent — 用户实名认证指导（管理员可咨询审核操作）。

    v1.15.x 走查修复：此前普通用户访问直接 403「仅管理员可访问身份认证审核
    功能」——22 个用户可见 Agent 中一个不可达。修复后：普通用户可咨询实名
    认证流程/材料要求（IdentityAgent 只做指引，真实核验由认证功能完成，
    无数据泄露面）；管理员保持审核相关建议。
    """
    agent = IdentityAgent()
    try:
        if current_user.role != "admin":
            # 普通用户：注入自身认证状态说明（诚实标注来源），咨询认证流程
            role_ctx = (
                f"用户: {current_user.name}\n"
                "（当前登录用户咨询实名认证流程与材料要求。你只做操作指引，"
                "不得声称已执行核验/审核；审核状态以应用内实名认证页面为准）"
            )
            user_ctx = await _extract_and_inject_agent_context(
                db, current_user, data.message, role_ctx,
                project_id=data.project_id, location=data.location,
            )
            reply = await agent.think(
                data.message, user_ctx,
                db=db, user_id=current_user.id, project_id=data.project_id,
            )
            return SimpleAgentResponse(
                agent_type="identity",
                reply=reply,
                suggestions=["实名认证流程", "认证材料要求", "查询认证状态"],
            )
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"管理员: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        return SimpleAgentResponse(
            agent_type="identity",
            reply=reply,
            suggestions=["查看待审核列表", "审核认证申请", "查询认证记录", "批量审核"],
        )
    finally:
        await agent.close()


@router.post("/notifications", response_model=SimpleAgentResponse)
async def notifications_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """通知 Agent — 系统消息推送、任务提醒与订阅管理"""
    agent = NotificationsAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        return SimpleAgentResponse(
            agent_type="notifications",
            reply=reply,
            suggestions=["查看通知列表", "设置通知偏好", "查看施工提醒", "消息归档"],
        )
    finally:
        await agent.close()


@router.post("/takeoff", response_model=SimpleAgentResponse)
async def takeoff_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """工程量计算 Agent — 材料用量估算、工程量清单生成"""
    agent = TakeoffAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        return SimpleAgentResponse(
            agent_type="takeoff",
            reply=reply,
            suggestions=["计算材料用量", "生成材料清单", "查看辅料用量", "导出工程量报表"],
        )
    finally:
        await agent.close()


@router.post("/ifc-export", response_model=SimpleAgentResponse)
async def ifc_export_agent(
    data: SimpleAgentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """IFC 导出 Agent — 装修方案导出为标准 IFC 格式用于 BIM 协作"""
    agent = IfcExportAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
            project_id=data.project_id, location=data.location,
        )
        reply = await agent.think(
            data.message, user_ctx,
            db=db, user_id=current_user.id, project_id=data.project_id,
        )
        return SimpleAgentResponse(
            agent_type="ifc-export",
            reply=reply,
            suggestions=["导出 IFC 2x3", "导出 IFC 4", "查看导出日志", "BIM 协作指南"],
        )
    finally:
        await agent.close()


# === QA Inspector Agent 端点 ===


@router.post("/qa-inspector/acceptance-report")
async def generate_acceptance_report(
    data: AcceptanceReportRequest,
    current_user: User = Depends(get_current_user),
):
    """生成验收报告（分项验收 + 总体验收结论）"""
    agent = QAInspectorAgent()
    try:
        return agent.generate_acceptance_report(data.model_dump())
    finally:
        await agent.close()


@router.post("/qa-inspector/compare-design")
async def compare_with_design(
    data: CompareDesignRequest,
    current_user: User = Depends(get_current_user),
):
    """照片与设计图纸比对"""
    agent = QAInspectorAgent()
    try:
        return agent.compare_with_design(data.model_dump())
    finally:
        await agent.close()


@router.post("/qa-inspector/defects")
async def detect_defects(
    data: DefectDetectionRequest,
    current_user: User = Depends(get_current_user),
):
    """工艺缺陷识别（mock CV 检测）"""
    agent = QAInspectorAgent()
    try:
        return agent.detect_defects(data.model_dump())
    finally:
        await agent.close()


# === Concierge Agent 端点 ===


@router.post("/concierge/faq")
async def answer_faq(
    data: FAQRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """FAQ 知识问答（基于预置知识库匹配）"""
    # 全链路记忆（写侧闭环）：提取用户咨询中的偏好/城市入长期记忆
    await _extract_and_inject_agent_context(db, current_user, data.question, "")
    agent = ConciergeAgent()
    try:
        return agent.answer_faq(data.question)
    finally:
        await agent.close()


@router.post("/concierge/classify")
async def classify_inquiry(
    data: ClassifyInquiryRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """分类用户咨询（类型 + 紧急度 + 是否需人工）"""
    # 全链路记忆（写侧闭环）：提取用户咨询中的偏好/城市入长期记忆
    await _extract_and_inject_agent_context(db, current_user, data.message, "")
    agent = ConciergeAgent()
    try:
        return agent.classify_inquiry(data.message)
    finally:
        await agent.close()


@router.post("/concierge/chat")
async def concierge_chat(
    data: ConciergeChatRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """生成客服回复（调用真实 LLM）"""
    agent = ConciergeAgent()
    try:
        user_ctx = await _extract_and_inject_agent_context(
            db, current_user, data.message, f"用户: {current_user.name}",
        )
        ctx = f"{user_ctx}\n{data.context}" if data.context else user_ctx
        # ConciergeChatRequest 无 project_id 字段 → 仅透传 db/user_id（诚实降级）
        reply = await agent.generate_response(
            data.message, ctx,
            db=db, user_id=current_user.id,
        )
        return {"agent_type": "concierge", "reply": reply}
    finally:
        await agent.close()


# ── L4 自适应学习：用户反馈收集（PRD §5.4 Phase 5 末项，提前布局）──

class AgentFeedbackRequest(BaseModel):
    """用户对 Agent 回复的反馈"""
    agent_name: str = Field(min_length=1, max_length=50)
    feedback_type: str = Field(pattern="^(like|dislike)$")
    rating: int | None = Field(default=None, ge=1, le=5)
    comment: str = Field(default="", max_length=500)
    user_message: str = Field(min_length=1, max_length=2000)
    agent_reply: str = Field(min_length=1, max_length=8000)
    session_id: str | None = Field(default=None, max_length=36)


@router.post("/feedback", status_code=status.HTTP_201_CREATED)
async def submit_agent_feedback(
    payload: AgentFeedbackRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """记录用户对 Agent 回复的反馈，用于 L4 自适应学习。

    - feedback_type="like"：正向反馈，BaseAgent.think() 后续会将该轮对话
      作为 few-shot 示例注入到同 agent 的 prompt，提升回复质量
    - feedback_type="dislike"：负向反馈，用于离线分析识别低满意度场景
    """
    import hashlib
    from app.models.agent_feedback import AgentFeedback
    message_hash = hashlib.sha256(payload.user_message.encode()).hexdigest()
    feedback = AgentFeedback(
        user_id=current_user.id,
        session_id=payload.session_id,
        agent_name=payload.agent_name,
        message_hash=message_hash,
        feedback_type=payload.feedback_type,
        rating=payload.rating,
        comment=payload.comment or None,
        user_message=payload.user_message,
        agent_reply=payload.agent_reply,
    )
    db.add(feedback)
    await db.commit()
    # 失效 preference hint 缓存（v1.1.27）— 用户提交新反馈后，下次 chat 应查到最新示例
    from app.agents.base import invalidate_pref_hint_cache
    await invalidate_pref_hint_cache(
        current_user.id, payload.agent_name, settings.agent_learning_max_examples
    )
    return {"status": "recorded", "feedback_id": feedback.id, "agent_learning_enabled": settings.agent_learning_enabled}


# ── v1.1.19: Agent 会话持久化 CRUD ──


@router.get("/sessions", response_model=list[AgentSessionListItem])
async def list_agent_sessions(
    project_id: str | None = None,
    skip: int = 0,
    limit: int = 20,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """列出当前用户的 Agent 对话会话列表"""
    sessions = await agent_session_service.list_sessions(
        db, current_user.id, project_id=project_id, skip=skip, limit=limit,
    )
    return sessions


@router.get("/sessions/{session_id}", response_model=AgentSessionResponse)
async def get_agent_session(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取会话详情（含最近 50 条消息）

    v1.1.27 B3: 会话详情缓存（120s TTL）。
    key=sess:{id}:{updated_at}，updated_at 随新消息持久化自动变化，
    旧缓存键自然失效，无需主动 invalidate。
    """
    # 轻量查询：仅取 updated_at 用于构建缓存键（不加载 messages）
    meta = await db.execute(
        select(AgentSession.updated_at).where(
            AgentSession.id == session_id,
            AgentSession.user_id == current_user.id,
            AgentSession.is_deleted == False,  # noqa: E712
        )
    )
    updated_at = meta.scalar_one_or_none()
    if updated_at is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")

    # updated_at 转为 ISO 字符串作为缓存键的一部分
    ua_str = updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at)
    settings = get_settings()
    if settings.cache_decorators_enabled:
        cache_key = f"sess:{session_id}:{ua_str}"
        cached = await cache.get(cache_key)
        if cached is not None:
            return cached

    session = await agent_session_service.get_session(db, session_id, current_user.id)
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    result = AgentSessionResponse.model_validate(session).model_dump(mode="json")

    if settings.cache_decorators_enabled:
        await cache.set(cache_key, result, ttl=120)
    return result


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_agent_session(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """软删除会话"""
    session = await agent_session_service.soft_delete_session(db, session_id, current_user.id)
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    return None


@router.post("/orchestrate", response_model=AgentResponse)
async def orchestrate_agent(
    data: OrchestrateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """多智能体协作编排（v1.12.x，受 agent_orchestration_pipeline_enabled 门控）。

    链路：用户需求 → Orchestrator 任务分解（LLM 优先/规则兜底）→ DAG 循环检测 →
    拓扑序派发子 Agent（每子任务落 agent_traces，workflow_id 贯穿）→ 结构化聚合。

    诚实降级：
    - flag 关闭 → 规则单任务执行（engine=rule_single，summary 注明编排未启用）
    - LLM 分解失败 → 规则单任务；子任务失败 → 标注 failed 不阻断聚合
    结构化编排明细（workflow_id/engine/summary/results）放入 card_payload 供前端渲染。
    """
    # 校验项目归属（若指定了 project_id）
    if data.project_id:
        result = await db.execute(select(Project).where(Project.id == data.project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在")
        if current_user.role != "admin" and project.owner_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该项目")

    import time as _time
    _t0 = _time.time()
    logger.info(
        "orchestrate_start: user_id=%s message=%r project_id=%s session_id=%s",
        current_user.id, data.message[:120], data.project_id or "", data.session_id or "",
    )

    # v1.10.x 全链路记忆：提取用户需求偏好入长期记忆 + 构建时间/空间/记忆上下文
    # （project_id 非空时按 project scope 提取，build_agent_context 注入 project 记忆）
    user_ctx = await _extract_and_inject_agent_context(
        db, current_user, data.message, "",
        project_id=data.project_id,
    )

    # 会话持久化（best-effort，失败不阻断编排）
    session_id = None
    try:
        session = await agent_session_service.get_or_create_session(
            db, current_user.id,
            session_id=data.session_id,
            project_id=data.project_id,
            first_message=data.message,
        )
        session_id = session.id
        await agent_session_service.persist_message(db, session, "user", data.message)
    except Exception:
        import structlog
        structlog.get_logger("agent").debug(
            "orchestrate_session_failed", user_id=current_user.id, exc_info=True
        )

    orch = OrchestratorAgent()
    try:
        result = await orch.plan_and_delegate(
            data.message, db=db, user_id=current_user.id,
            project_id=data.project_id or "",
            user_context=user_ctx,
        )
    except Exception as e:
        from app.metrics import agent_orchestration_total, agent_orchestration_duration_seconds
        logger.error(
            "orchestrate_failed: user_id=%s message=%r error=%s error_type=%s duration_ms=%.1f",
            current_user.id, data.message[:120], str(e), type(e).__name__,
            (_time.time() - _t0) * 1000,
            exc_info=True,
        )
        agent_orchestration_total.labels(engine="orchestration_pipeline", status="failed").inc()
        agent_orchestration_duration_seconds.labels(engine="orchestration_pipeline").observe(_time.time() - _t0)
        raise
    finally:
        await orch.close()

    # 持久化 assistant 消息（best-effort）
    if session_id and result.get("reply"):
        try:
            await agent_session_service.persist_message(
                db, session, "assistant", result["reply"],
            )
        except Exception:
            pass

    _results = result.get("results") or []
    _engine = result.get("engine", "orchestration_pipeline")
    logger.info(
        "orchestrate_complete: user_id=%s workflow_id=%s engine=%s summary=%s "
        "task_statuses=%s task_agents=%s duration_ms=%.1f",
        current_user.id, result.get("workflow_id", ""), _engine,
        result.get("summary", ""),
        [r.get("status") for r in _results],
        [r.get("agent_id") for r in _results],
        (_time.time() - _t0) * 1000,
    )
    from app.metrics import agent_orchestration_total, agent_orchestration_duration_seconds
    agent_orchestration_total.labels(
        engine=_engine, status="success" if result.get("success_count", 0) > 0 else "failed",
    ).inc()
    agent_orchestration_duration_seconds.labels(engine=_engine).observe(_time.time() - _t0)

    return AgentResponse(
        agent_type="orchestrator",
        reply=result.get("reply") or result.get("summary", ""),
        suggestions=[],
        session_id=session_id,
        message_type="text",
        card_payload={
            "workflow_id": result.get("workflow_id", ""),
            "engine": result.get("engine", ""),
            "summary": result.get("summary", ""),
            "results": result.get("results", []),
        },
    )

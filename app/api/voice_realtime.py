"""实时语音 WebSocket 端点 —— 对接 Qwen-Audio-3.0-Realtime

提供全双工实时语音交互能力：
- WebSocket 连接 (ws://host/api/voice/realtime?token=xxx)
- 真双工：客户端 ↔ 后端 ↔ Qwen-Audio-3.0-Realtime (WebSocket 桥接)
- 流式语音识别 + 流式音频输出
- FunctionCall 工具自主调用
- 双工打断 (barge-in)
- Mock 模式降级（无 API Key 时可用）
"""

import asyncio
import base64
import binascii
import json
import logging
import re
import time
from collections import deque

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.concierge import check_escalation
from app.agents.orchestrator import OrchestratorAgent
from app.auth.paseto_handler import verify_token, TokenExpiredError, TokenInvalidError
from app.auth import get_current_user
from app.config import get_settings
from app.database import get_db, async_session
from app.models.user import User
from app.models.project import Project
from app.services.voice_realtime_service import voice_session_manager, VoiceRealtimeSession
from app.services.agent_tool_registry import tool_registry
from app.services.reply_templates import ReplyTemplates

settings = get_settings()
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voice", tags=["实时语音"])

# ── 会话实例映射：websocket_id → session ──
_active_voice_ws: dict[int, VoiceRealtimeSession] = {}

# ── 音频资源预算 ──
# 单帧解码后 PCM 上限，与上游 websockets.connect(max_size=2**20) 一致
MAX_AUDIO_FRAME_BYTES = 1 << 20
# 输入音频契约 16kHz / 16bit / 单声道（见 app/config.py voice_input_audio_format）
PCM_BYTES_PER_SECOND = 16_000 * 2
MAX_VOICE_SOCKETS_PER_USER = 2
MAX_VOICE_SOCKET_OPENS_PER_MINUTE = 10
# 进程内计数，多 worker 不共享（best-effort）
_voice_sockets_by_user: dict[str, int] = {}
_voice_socket_opens: dict[str, deque[float]] = {}


def _acquire_voice_slot(user_id: str) -> str | None:
    """占用该用户的语音套接字名额；超限返回拒绝原因。

    同步执行（无 await），检查与占用之间不会被其他连接插入。
    """
    now = time.monotonic()
    opens = _voice_socket_opens.setdefault(user_id, deque())
    while opens and now - opens[0] > 60:
        opens.popleft()
    if _voice_sockets_by_user.get(user_id, 0) >= MAX_VOICE_SOCKETS_PER_USER:
        return "语音连接数已达上限"
    if len(opens) >= MAX_VOICE_SOCKET_OPENS_PER_MINUTE:
        return "语音连接过于频繁，请稍后再试"
    opens.append(now)
    _voice_sockets_by_user[user_id] = _voice_sockets_by_user.get(user_id, 0) + 1
    return None


def _release_voice_slot(user_id: str) -> None:
    remaining = _voice_sockets_by_user.get(user_id, 0) - 1
    if remaining > 0:
        _voice_sockets_by_user[user_id] = remaining
    else:
        _voice_sockets_by_user.pop(user_id, None)


def _audio_frame_size(audio_b64: object) -> int | None:
    """不解码地估算 base64 音频帧的 PCM 字节数上界；非法载荷返回 None。"""
    if not isinstance(audio_b64, str) or not audio_b64.isascii():
        return None
    n = len(audio_b64)
    pad = min(2, n - len(audio_b64.rstrip("=")))
    return (n - pad) * 3 // 4


# ── 索克家居语音助手系统指令 ──
VOICE_SYSTEM_INSTRUCTIONS = (
    "你是索克生活 APP 的智能语音助手，专注于装修、家居和设计领域。"
    "你可以帮助用户进行：装修预算分析、设计方案推荐、物料搜索、施工进度查询、质量检测。"
    "当用户提出与装修相关的问题时，主动调用合适的工具获取信息。"
    "保持友好、专业的语气。如果用户情绪低落，给予适当的安慰和帮助。"
    "所有价格以人民币计价，所有工期以工作日为准。"
)

# Qwen-Audio-3.0-Realtime Plus 增强指令（启用情感感知 + 副语言）
VOICE_SYSTEM_INSTRUCTIONS_PLUS = (
    VOICE_SYSTEM_INSTRUCTIONS
    + "你使用 Qwen-Audio-3.0-Realtime Plus 模型，支持情感感知生成与副语言信息处理。"
    "请根据用户语气动态调整回复的韵律、停顿和情感表达，"
    "在用户语气焦急时简化回复、加快动作；在用户分享喜悦时给予积极回应。"
    "能够识别笑声、叹息、犹豫等非语言信号并适当回应。"
)

# 语音智能体编排增强指令（voice_agent_orchestration_enabled 时追加）
VOICE_ORCHESTRATION_INSTRUCTIONS = (
    "当用户一句话提出多项任务（含「同时/顺便/另外」）时，除当前任务外，"
    "对其余任务调用 launch_agent_task 后台执行，并告知用户任务已启动；"
    "当用户询问任务进度/结果时调用 get_voice_tasks；"
    "当用户要求取消任务时调用 cancel_agent_task。"
    "后台任务启动后不要重复执行同一任务。"
)


class VoiceTextRequest(BaseModel):
    """语音文本处理请求"""
    text: str = Field(min_length=1, max_length=2000)
    project_id: str | None = None
    emotion_enabled: bool = True


class VoiceTextResponse(BaseModel):
    """语音文本处理响应"""
    transcript: str
    intent: str = "general"
    reply: str
    emotion: dict | None = None
    actions: list[dict] = []
    tool_calls: list[dict] = []
    need_escalation: bool = False


# ── REST 端点：文本语音处理 ──

@router.post("/process-enhanced", response_model=VoiceTextResponse)
async def process_voice_enhanced(
    data: VoiceTextRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """增强版语音文本处理：情绪检测 + Agent 路由 + 自动工具调用

    相比 /voice/process，新增：
    - 用户情绪检测
    - 自动工具调用 (FunctionCall)
    - 是否需要人工升级判断
    """
    # 校验项目归属（若指定了 project_id），防止越权发起会话
    if data.project_id:
        result = await db.execute(select(Project).where(Project.id == data.project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在")
        if current_user.role != "admin" and project.owner_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该项目")

    text = data.text

    # 1. 情绪检测
    emotion = None
    if data.emotion_enabled and settings.voice_emotion_detection:
        # v1.13.x P0-1: 情绪检测为纯文本规则（_detect_emotion_from_text），
        # 无需建立 Qwen WS 连接。原实现每次请求 create_session+connect+close，
        # 与实时 WS 会话共享同一 session 对象，connect() 覆盖 _ws 致实时连接
        # 被替换泄漏、close() 置 None 致实时连接静默失效。
        session = VoiceRealtimeSession(
            user_id=current_user.id, project_id=data.project_id,
        )
        emotion = await session._detect_emotion_from_text(text)

    # 2. 意图分类
    intent = "general"
    if not settings.deepseek_api_key and not settings.glm_api_key:
        classification = OrchestratorAgent.fallback_classify(text)
    else:
        agent = OrchestratorAgent()
        try:
            # classify_intent 内部已对 LLM 失败做 fallback 到 fallback_classify
            # v1.13.3（全链路闭环补齐，断点 A）：补 db/user_id/project_id 透传
            classification = await agent.classify_intent(
                text, db=db, user_id=current_user.id,
                project_id=data.project_id or "",
            )
        finally:
            await agent.close()
    intent = classification.get("intent", "general")

    # 3. 路由到专业 Agent 管道（修复语音→Agent 断点）
    reply = ""
    tool_calls = []
    actions = []

    if intent != "general":
        try:
            # v1.13.3（全链路闭环补齐，断点 E）：补 db/user_id/project_id 透传
            reply = await _route_voice_to_agent(
                text, intent, current_user.name, emotion=emotion,
                db=db, user_id=current_user.id, project_id=data.project_id or "",
            )
        except Exception as e:
            logger.warning(f"route_voice_to_agent_failed: intent={intent}, error={e}")
            # 降级：硬编码工具调用 + 模板回复
            if settings.agent_function_call_enabled:
                tool_calls = await _auto_tool_call(
                    intent, text, db=db, project_id=data.project_id or "",
                )
                if tool_calls:
                    reply = _format_tool_results(intent, tool_calls)
            if not reply:
                reply = _get_enhanced_reply(text, intent, emotion)
    else:
        reply = _get_enhanced_reply(text, intent, emotion)

    # 4. 升级判断
    need_escalation = False
    if settings.voice_duplex_mode:
        esc_result = check_escalation(text)
        need_escalation = esc_result.get("need_human", False)

    return VoiceTextResponse(
        transcript=text,
        intent=intent,
        reply=reply,
        emotion=emotion,
        actions=actions,
        tool_calls=tool_calls,
        need_escalation=need_escalation,
    )


# ── Agent 管道路由（修复语音→Agent 断点） ──

def _get_emotion_aware_system_prefix(emotion: dict | None) -> str:
    """根据用户情绪生成 Agent 系统指令前缀。

    Qwen-Audio-3.0-Realtime Plus 支持情感感知生成，但需要在 instructions 中
    显式提示 Agent 根据情绪调整语气。情绪路由层在意图路由之前生效。
    """
    if not emotion:
        return ""
    label = emotion.get("label", "neutral")
    score = float(emotion.get("score", 0))
    if score < 0.4:
        return ""  # 置信度低，不注入
    prefixes = {
        "anxious": "【用户情绪：焦虑】请用温和、安抚的语气，先确认用户需求再给出方案，避免一次性输出过多信息。",
        "angry": "【用户情绪：不满】请用专业、歉意的语气，先承认问题再提供解决方案，避免推诿。",
        "sad": "【用户情绪：低落】请用温暖、共情的语气，适度使用安慰性语言。",
        "tired": "【用户情绪：疲惫】请简化回复，突出关键信息，避免长篇大论。",
        "excited": "【用户情绪：兴奋】请用热情、积极的语气回应，与用户情绪共振。",
        "happy": "【用户情绪：愉悦】请用轻松、明快的语气回应。",
        "neutral": "",
    }
    return prefixes.get(label, "")


async def _route_voice_to_agent(  # noqa: C901
    text: str,
    intent: str,
    user_name: str,
    context: str = "",
    emotion: dict | None = None,
    db=None,
    user_id: str = "",
    project_id: str = "",
) -> str:
    """将语音意图路由到专业 Agent 管道，获取 LLM 驱动的回复。

    替代原有的 _auto_tool_call() + _get_enhanced_reply() 硬编码模板，
    使语音路径享有与文本路径同等的 Agent 推理能力。

    Args:
        text: 用户文本
        intent: 意图分类结果
        user_name: 用户名（用于上下文）
        context: 可选的对话历史上下文
        emotion: 情绪检测结果（可选）
        db: 异步数据库会话（RAG/自进化注入用，可选）
        user_id: 用户 ID（自进化注入/Case 沉淀用，可选）
        project_id: 项目 ID（空间感知注入用，可选）

    Returns:
        LLM 生成的专业回复文本

    v1.13.3（全链路闭环补齐，断点 E）：补 db/user_id/project_id 透传，
    使语音路径享有与文本路径相同的注入/沉淀闭环。
    """
    from app.agents.designer import DesignerAgent
    from app.agents.budget import BudgetAgent
    from app.agents.procurement import ProcurementAgent
    from app.agents.construction import ConstructionAgent
    from app.agents.qa_inspector import QAInspectorAgent
    from app.agents.settlement import SettlementAgent
    from app.agents.concierge import ConciergeAgent

    user_ctx = f"用户: {user_name}"
    if context:
        user_ctx = f"{context}\n{user_ctx}"
    # 情绪路由层：在意图路由之前注入情绪感知系统指令前缀
    emotion_prefix = _get_emotion_aware_system_prefix(emotion)
    if emotion_prefix:
        user_ctx = f"{emotion_prefix}\n{user_ctx}" if user_ctx else emotion_prefix
    mock_mode = not settings.deepseek_api_key and not settings.glm_api_key

    # ── design ──
    if intent in ("design",):
        agent = DesignerAgent()
        try:
            if mock_mode:
                layouts = await agent.generate_layouts(text)
                reply = layouts.get("reply", _get_enhanced_reply(text, intent, None))
            else:
                raw_reply = await agent.think(text, user_ctx, db=db, user_id=user_id,
                                              project_id=project_id)
                from app.api.agents import _extract_reply_from_llm_json
                reply = _extract_reply_from_llm_json(raw_reply)
        finally:
            await agent.close()
        return reply

    # ── budget ──
    if intent in ("budget",):
        agent = BudgetAgent()
        try:
            if mock_mode:
                reply = _get_enhanced_reply(text, intent, None)
            else:
                result = await agent.think_with_tools(text, user_ctx, db=db, user_id=user_id,
                                                      project_id=project_id)
                reply = result.get("final_reply", _get_enhanced_reply(text, intent, None))
        finally:
            await agent.close()
        return reply

    # ── procurement ──
    if intent in ("procurement",):
        agent = ProcurementAgent()
        try:
            if mock_mode:
                reply = _get_enhanced_reply(text, intent, None)
            else:
                result = await agent.think_with_tools(text, user_ctx, db=db, user_id=user_id,
                                                      project_id=project_id)
                reply = result.get("final_reply", _get_enhanced_reply(text, intent, None))
        finally:
            await agent.close()
        return reply

    # ── construction ──
    if intent in ("construction",):
        agent = ConstructionAgent()
        try:
            if mock_mode:
                reply = _get_enhanced_reply(text, intent, None)
            else:
                result = await agent.think_with_tools(text, user_ctx, db=db, user_id=user_id,
                                                      project_id=project_id)
                reply = result.get("final_reply", _get_enhanced_reply(text, intent, None))
        finally:
            await agent.close()
        return reply

    # ── qa_inspector ──
    if intent in ("qa_inspector",):
        agent = QAInspectorAgent()
        try:
            if mock_mode:
                reply = _get_enhanced_reply(text, intent, None)
            else:
                reply = await agent.think(text, user_ctx, db=db, user_id=user_id,
                                          project_id=project_id)
        finally:
            await agent.close()
        return reply

    # ── settlement ──
    if intent in ("settlement",):
        agent = SettlementAgent()
        try:
            if mock_mode:
                reply = _get_enhanced_reply(text, intent, None)
            else:
                reply = await agent.think(text, user_ctx, db=db, user_id=user_id,
                                          project_id=project_id)
        finally:
            await agent.close()
        return reply

    # ── concierge ──
    if intent in ("concierge",):
        agent = ConciergeAgent()
        try:
            if mock_mode:
                reply = agent.answer_faq(text)
            else:
                reply = await agent.generate_response(text, user_ctx)
        finally:
            await agent.close()
        return reply

    # ── ar_measurement ──
    if intent in ("ar_measurement",):
        return ReplyTemplates.module_guide("ar_measurement")

    # ── 新增业务模块（引导回复，后续可接入实际 Service） ──
    if intent in (
        "floorplans", "structural", "lighting", "smart_home",
        "scene_automation", "custom_furniture", "tasks", "change_orders",
        "crews", "vr_panorama", "ai_render", "sketch_to_3d",
        "soft_furnishing", "hard_decoration", "takeoff", "points",
        "cad_import",
    ):
        return ReplyTemplates.module_guide(intent)

    # ── general / 其他 ──
    return _get_enhanced_reply(text, intent, None)


# ── 原有辅助函数（保留用于降级和特殊情况） ──

async def _auto_tool_call(
    intent: str, text: str, db=None, project_id: str = "",
) -> list[dict]:
    """根据意图自动选择并执行工具调用

    v1.1.31 FP-1: 接受可选 db / project_id，透传给 tool_registry.execute
    以便工具 handler 查真实 DB（受 settings.tool_real_data_enabled 控制）。
    db 为 None 时工具回退到样例数据（降级路径可接受）。
    """
    results = []

    # 解析文本中的关键参数
    area_match = re.search(r"(\d+)\s*[平㎡m²]", text)
    area = float(area_match.group(1)) if area_match else 0

    style_map = {
        "现代": "modern", "简约": "modern", "北欧": "nordic",
        "日式": "japanese", "轻奢": "luxury", "中式": "chinese",
    }
    style = next((v for k, v in style_map.items() if k in text), "")

    # v1.1.31 FP-1: 隐式上下文参数（仅 _db 非 None 时注入）
    _inject = {"_db": db, "_project_id": project_id} if db is not None else {}

    try:
        if intent == "budget" and area > 0:
            result = await tool_registry.execute("get_budget", {"area": area, "style": style}, **_inject)
            results.append({"tool": "get_budget", "result": result})
        elif intent == "design" and area > 0:
            result = await tool_registry.execute(
                "get_design_layout", {"area": area, "style": style or "modern"}, **_inject
            )
            results.append({"tool": "get_design_layout", "result": result})
        elif intent == "procurement":
            for kw in ["瓷砖", "地板", "涂料"]:
                if kw in text:
                    result = await tool_registry.execute("search_materials", {"keyword": kw}, **_inject)
                    results.append({"tool": "search_materials", "result": result})
                    break
        elif intent == "construction":
            result = await tool_registry.execute("get_construction_progress", {}, **_inject)
            results.append({"tool": "get_construction_progress", "result": result})
        elif intent == "qa_inspector":
            result = await tool_registry.execute("run_qa_inspection", {"phase": "all"}, **_inject)
            results.append({"tool": "run_qa_inspection", "result": result})
    except Exception as e:
        logger.warning(f"auto_tool_call_error: intent={intent}, error={e}")

    return results


def _format_tool_results(intent: str, tool_calls: list[dict]) -> str:
    """格式化工具调用结果为自然语言回复"""
    if not tool_calls:
        return ""

    parts = []
    for tc in tool_calls:
        tool_name = tc["tool"]
        result = tc.get("result", {})

        if tool_name == "get_budget":
            tiers = result.get("tiers", {})
            comfort = tiers.get("comfort", {})
            parts.append(
                f"💰 **预算分析**\n\n"
                f"舒适型装修预估：{comfort.get('total_estimate', 'N/A')} 元\n\n"
                f"分项明细：\n"
            )
            for k, v in comfort.get("breakdown", {}).items():
                parts.append(f"- {k}：约 {v} 元")

        elif tool_name == "get_design_layout":
            parts.append(
                f"🎨 **设计方案**\n\n"
                f"风格：{result.get('style', '')}\n"
                f"配色：{', '.join(result.get('color_palette', []))}\n"
                f"特点：{', '.join(result.get('design_features', []))}\n"
                f"预估工期：{result.get('estimated_duration_days', 45)} 天"
            )

        elif tool_name == "search_materials":
            results = result.get("results", [])
            parts.append(f"🛒 **物料搜索结果**（共 {result.get('total', 0)} 条）\n")
            for r in results[:3]:
                parts.append(f"- {r['name']} | {r.get('price', '')} | 评分 {r.get('rating', '')}")

        elif tool_name == "get_construction_progress":
            parts.append(
                f"🔨 **施工进度**\n\n"
                f"整体进度：{result.get('overall_progress', 0)}%\n"
                f"预计剩余：{result.get('estimated_remaining_days', 0)} 天"
            )

        elif tool_name == "run_qa_inspection":
            parts.append(
                f"🔍 **质检结果**\n\n"
                f"合格率：{result.get('pass_rate', 0)}%\n"
                f"通过/总计：{result.get('passed', 0)}/{result.get('total_items', 0)}\n"
                f"结论：{result.get('conclusion', '')}"
            )

    return "\n\n".join(parts) if parts else "工具调用已完成，以上是分析结果。"


def _get_enhanced_reply(text: str, intent: str, emotion: dict | None) -> str:
    """生成增强版回复（含情绪感知）"""
    emotion_label = emotion.get("label", "neutral") if emotion else "neutral"
    base_reply = ReplyTemplates.enhanced_reply(intent)
    # 根据情绪调整回复语气
    prefix = ReplyTemplates.emotion_prefix(emotion_label)
    if prefix:
        return f"{prefix}\n\n{base_reply}"
    return base_reply


# ── Realtime 事件转发 ──

async def _qwen_events_to_client(  # noqa: C901
    websocket: WebSocket,
    session: VoiceRealtimeSession,
    user_id: str,
) -> None:
    """后台任务：接收 Qwen-Audio Realtime 事件并转发给客户端。

    处理的事件类型：
    - 转写: response.audio_transcript.delta / .done
    - 音频输出: response.audio.delta / .done
    - 语音活动: input_audio_buffer.speech_started / .stopped
    - 工具调用: response.function_call_arguments.done → 执行 → 写回
    - 响应生命周期: response.done, error
    """
    try:
        async for event in session.receive_events():
            event_type = event.get("type", "")

            # ── 转写事件 ──
            if event_type == "response.audio_transcript.delta":
                await websocket.send_json({
                    "type": "transcript_delta",
                    "text": event.get("delta", ""),
                })

            elif event_type == "response.audio_transcript.done":
                await websocket.send_json({
                    "type": "transcript_done",
                    "text": event.get("transcript", ""),
                    "is_final": True,
                })

            # ── 音频输出事件 ──
            elif event_type == "response.audio.delta":
                await websocket.send_json({
                    "type": "audio_delta",
                    "data": event.get("delta", ""),
                })

            elif event_type == "response.audio.done":
                await websocket.send_json({"type": "audio_done"})

            # ── 语音活动事件（用于双工打断） ──
            elif event_type == "input_audio_buffer.speech_started":
                await websocket.send_json({"type": "speech_started"})

            elif event_type == "input_audio_buffer.speech_stopped":
                await websocket.send_json({"type": "speech_stopped"})

            # ── 工具调用事件 ──
            elif event_type == "response.function_call_arguments.done":
                call_id = event.get("call_id", "")
                func_name = event.get("name", "")
                try:
                    args = json.loads(event.get("arguments", "{}"))
                except json.JSONDecodeError:
                    args = {}

                try:
                    # v1.1.31 FP-1: 注入隐式 _db / _project_id，让工具查真实 DB
                    # 按需创建 async session（工具 handler 内部 try/except 回退样例）
                    # _user_id: 语音编排工具（launch_agent_task 等）定位用户任务
                    # v1.4.0: _agent_id 供审计可还原（借鉴 YC QM 的"可还原"治理）
                    async with async_session() as _tool_db:
                        result = await tool_registry.execute(
                            func_name, args,
                            _db=_tool_db, _project_id=session.project_id or "",
                            _user_id=user_id,
                            _agent_id=f"voice:{func_name}",
                        )
                    await websocket.send_json({
                        "type": "tool_call",
                        "name": func_name,
                        "arguments": args,
                        "result": result,
                    })
                    await session.send_function_call_output(call_id, result)

                    # v1.2.8 讨论式方案交互：向前端推送方案事件
                    # generate_design_proposals → proposal_generated
                    # update_design_proposal → proposal_updated
                    if func_name == "generate_design_proposals" and result.get("generated"):
                        await websocket.send_json({
                            "type": "proposal_generated",
                            "proposals": result.get("proposals", []),
                            "session_id": result.get("session_id", ""),
                        })
                    elif func_name == "update_design_proposal" and result.get("updated"):
                        await websocket.send_json({
                            "type": "proposal_updated",
                            "proposal_id": result.get("proposal", {}).get("proposal_id", ""),
                            "proposal": result.get("proposal", {}),
                        })
                except Exception as e:
                    logger.error(f"tool_execute_error: {func_name}: {e}")
                    await session.send_function_call_output(
                        call_id, {"error": f"工具执行失败: {e}"}
                    )

            # ── 响应完成 ──
            elif event_type == "response.done":
                await websocket.send_json({
                    "type": "response_done",
                    "usage": event.get("response", {}).get("usage", {}),
                })

            # ── 错误 ──
            elif event_type == "error":
                error_info = event.get("error", event)
                await websocket.send_json({
                    "type": "error",
                    "message": str(error_info.get("message", error_info)),
                    "code": error_info.get("code", "unknown"),
                })

            # ── 其他事件 ──
            elif event_type in ("session.created", "session.updated"):
                logger.debug(f"voice_realtime: {event_type}")
            elif event_type in (
                "conversation.item.created",
                "response.created",
                "response.output_item.added",
                "response.content_part.added",
                "response.content_part.done",
                "response.output_item.done",
                "input_audio_buffer.committed",
                "conversation.item.input_audio_transcription.delta",
                "conversation.item.input_audio_transcription.completed",
            ):
                # 内部事件，仅日志
                pass

    except Exception as e:
        logger.info(f"qwen_events_to_client 结束: user={user_id}, reason={e}")
    finally:
        # v1.13.x P0-2: Qwen 连接断开（正常关闭或异常）时显式通知客户端。
        # 原实现后台任务结束后主循环仍 is_realtime=True 且 _ws 失效，后续音频
        # 全部静默丢弃，客户端永久挂起无感知。此处发送 error 事件供客户端
        # 提示重连/降级。
        try:
            await websocket.send_json({
                "type": "error",
                "code": "qwen_disconnected",
                "message": "实时语音连接已断开，请重新连接",
            })
        except Exception:
            pass


# ── Mock 模式处理 ──


def _decode_audio_data(audio_b64: str) -> bytes:
    """解码 WS 音频输入数据（v1.13.x P0-3）。

    协议约定 base64（见 WS 端点协议注释），历史实现误用 bytes.fromhex 致
    base64 抛 ValueError 后 fallback 把文本字节当 PCM，mock 语音识别全是噪音。
    现按协议 base64 解码，失败再兼容历史 hex 格式。
    """
    if not audio_b64:
        return b""
    try:
        return base64.b64decode(audio_b64)
    except (ValueError, TypeError, binascii.Error):
        try:
            return bytes.fromhex(audio_b64)
        except (ValueError, TypeError):
            return audio_b64.encode() if isinstance(audio_b64, str) else audio_b64


async def _close_for_audio_budget(websocket: WebSocket, code: str, message: str) -> None:
    try:
        await websocket.send_json({"type": "error", "code": code, "message": message})
        await websocket.close(code=1009, reason=code)
    except Exception:
        pass


async def _try_voice_orchestration(
    websocket: WebSocket,
    session: VoiceRealtimeSession,
    text: str,
) -> bool:
    """尝试语音智能体编排（任务控制 / 多意图并行）。

    命中编排语义时直接处理并回复，返回 True；返回 False 则走常规单意图路径。
    仅在 settings.voice_agent_orchestration_enabled 开启时生效。
    借鉴 GPT Voice / Claude Voice 的语音调度范式：长任务后台跑，语音随时查/停。
    """
    if not settings.voice_agent_orchestration_enabled:
        return False

    # 延迟导入避免模块级循环依赖（voice_orchestrate 依赖本模块的 _route_voice_to_agent）
    from app.api.voice_orchestrate import (
        _format_launch_reply,
        _handle_task_control,
        _launch_segment_tasks,
    )
    from app.services.voice_orchestrator import parse_task_command, split_multi_intent

    # 1. 任务控制指令（"任务进度" / "取消任务" / "任务列表"）
    control = parse_task_command(text)
    if control:
        result = await _handle_task_control(
            control["action"], control["task_ref"], session.user_id, text,
        )
        session.add_to_context("user", text)
        session.add_to_context("assistant", result.reply, "task_control")
        await websocket.send_json({
            "type": "reply",
            "text": result.reply,
            "intent": "task_control",
            "action": result.action,
            "tasks": result.tasks,
        })
        return True

    # 2. 多意图并行编排（单意图走常规路径，不重复处理）
    segments = split_multi_intent(text)
    if len(segments) < 2:
        return False
    # v1.13.x P2-2: 透传 db 使后台任务享有 RAG/自进化注入与 Case 沉淀
    async with async_session() as db:
        launched, inline_replies = await _launch_segment_tasks(
            session.user_id, "user", segments, db=db,
        )
    if not launched:
        return False
    reply = _format_launch_reply(launched, inline_replies)
    session.add_to_context("user", text)
    session.add_to_context("assistant", reply, "orchestrate")
    await websocket.send_json({
        "type": "reply",
        "text": reply,
        "intent": "orchestrate",
        "launched": [t.model_dump() for t in launched],
    })
    return True


async def _handle_mock_audio(
    websocket: WebSocket,
    session: VoiceRealtimeSession,
    audio_data: bytes,
    audio_format: str,
) -> None:
    """Mock 模式下的音频处理（ASR → 意图分类 → 工具调用 → TTS）"""
    transcript = await session.transcribe(audio_data, audio_format)

    await websocket.send_json({
        "type": "transcript",
        "text": transcript["text"],
        "is_final": transcript.get("is_final", True),
        "confidence": transcript.get("confidence", 0),
    })

    if settings.voice_emotion_detection:
        emotion = await session.detect_emotion_from_audio(audio_data)
        await websocket.send_json({"type": "emotion", "data": emotion})

    text = transcript["text"]
    if text and transcript.get("is_final"):
        # 语音编排：任务控制 / 多意图并行（命中则直接回复）
        if await _try_voice_orchestration(websocket, session, text):
            return
        session.add_to_context("user", text)
        intent_result = OrchestratorAgent.fallback_classify(text)
        intent_name = intent_result.get("intent", "general")

        # 路由到专业 Agent 管道（修复语音→Agent 断点）
        # 传递语音会话上下文，实现跨轮次对话记忆
        voice_context = ""
        if session._conversation_context:
            ctx_lines = []
            for c in session._conversation_context[-10:]:
                ctx_lines.append(f"{c.get('role', 'user')}: {c.get('content', '')[:500]}")
            voice_context = "\n".join(ctx_lines)
        try:
            reply = await _route_voice_to_agent(
                text, intent_name, "user", voice_context,
                emotion=transcript.get("emotion"),
            )
        except Exception as e:
            logger.warning(f"mock_agent_route_failed: intent={intent_name}, error={e}")
            # 降级：硬编码工具调用 + 模板回复
            if settings.agent_function_call_enabled and intent_name != "general":
                tool_results = await _auto_tool_call(intent_name, text)
                for tr in tool_results:
                    await websocket.send_json({
                        "type": "tool_call",
                        "name": tr["tool"],
                        "result": tr["result"],
                    })
            reply = _get_enhanced_reply(text, intent_name, transcript.get("emotion"))
        session.add_to_context("assistant", reply, intent_name)

        audio_response = None
        if settings.qwen_audio_api_key:
            audio_response = await session.synthesize_speech(reply)
            if audio_response:
                audio_response = audio_response.hex()

        await websocket.send_json({
            "type": "reply",
            "text": reply,
            "intent": intent_name,
            "audio": audio_response,
        })

        esc = check_escalation(text)
        if esc.get("need_human"):
            await websocket.send_json({
                "type": "escalation",
                "reason": esc.get("reason", ""),
                "urgency": esc.get("urgency", "low"),
            })


# ── WebSocket 端点：实时语音双工会话 ──

@router.websocket("/realtime")
async def voice_realtime_websocket(websocket: WebSocket):  # noqa: C901
    """实时语音双工会话 WebSocket 端点

    协议（Realtime 模式）：
    - 客户端发送 JSON:
      {"type": "audio", "data": "<base64_pcm16>", "format": "pcm16"}
      {"type": "audio_end"}                          # 提交音频缓冲区
      {"type": "text", "content": "..."}              # 文本输入
      {"type": "interrupt"}                           # 打断当前响应
      {"type": "ping"}                                # 心跳
      {"type": "get_emotion_trend"}                   # 获取情绪趋势
    - 服务端推送 JSON:
      {"type": "connected", "session_id": "...", "mode": "realtime|mock"}
      {"type": "transcript_delta", "text": "..."}     # 流式转写
      {"type": "transcript_done", "text": "...", "is_final": true}
      {"type": "audio_delta", "data": "<base64>"}     # 流式音频
      {"type": "audio_done"}
      {"type": "speech_started"}                       # 用户开始说话
      {"type": "speech_stopped"}                       # 用户停止说话
      {"type": "tool_call", "name": "...", "result": {...}}  # FunctionCall
      {"type": "response_done", "usage": {...}}
      {"type": "emotion_trend", "data": {...}}
      {"type": "error", "message": "..."}
    """
    # v1.13.x P1-5: 先 accept() 再做鉴权/归属校验——未 accept 时 close(code)
    # 无法作为 WS close frame 送达（Starlette 仅回 HTTP 403），自定义关闭码
    # （4001 令牌无效 / 4003 越权 / 4004 项目不存在）全部丢失，客户端无法
    # 区分失败原因。
    await websocket.accept()

    # 认证
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=4001, reason="缺少认证令牌")
        return

    try:
        payload = verify_token(token)
    except (TokenExpiredError, TokenInvalidError):
        await websocket.close(code=4001, reason="令牌无效或已过期")
        return

    user_id = payload.get("sub")
    user_role = payload.get("role", "homeowner")
    project_id = websocket.query_params.get("project_id")
    # 场景画像：default/site/support/elderly，决定 model/turn_detection/audio_prompt
    # 借鉴 Qwen-Audio-3.0-Realtime 场景化能力（工地双工 / 客服共情 / 养老陪伴）
    scenario = websocket.query_params.get("scenario")

    if not user_id:
        await websocket.close(code=4001, reason="令牌格式无效")
        return

    # ── 项目归属校验: 若指定 project_id 必须验证用户对该项目的访问权限 ──
    if project_id:
        async with async_session() as db:
            result = await db.execute(select(Project).where(Project.id == project_id))
            project = result.scalar_one_or_none()
            if not project:
                await websocket.close(code=4004, reason="项目不存在")
                return
            if user_role != "admin" and project.owner_id != user_id:
                await websocket.close(code=4003, reason="无权访问此项目")
                return

    # 名额必须在打开上游会话前占用，并在 finally 中释放
    slot_reject = _acquire_voice_slot(user_id)
    if slot_reject:
        await websocket.close(code=4029, reason=slot_reject)
        return

    ws_id = id(websocket)
    session: VoiceRealtimeSession | None = None
    qwen_task: asyncio.Task | None = None
    recording_budget = max(0, settings.voice_max_recording_seconds) * PCM_BYTES_PER_SECOND
    audio_bytes_received = 0

    try:
        # 创建并连接会话
        session = voice_session_manager.create_session(user_id, project_id, scenario)
        conn_result = await session.connect()
        is_realtime = conn_result.get("mode") == "realtime"

        _active_voice_ws[ws_id] = session

        # ── Realtime 模式：初始化会话 + 启动后台事件转发 ──
        if is_realtime:
            # v1.2.7: 依据 session.model（场景画像覆盖后）选择 instructions，
            # plus 模型启用 EmoSync 情感感知 + 副语言指令
            instructions = (
                VOICE_SYSTEM_INSTRUCTIONS_PLUS
                if session.model.endswith("-plus")
                else VOICE_SYSTEM_INSTRUCTIONS
            )
            # 语音编排：flag 开启时追加调度指令，让模型自主调用编排工具
            if settings.voice_agent_orchestration_enabled:
                instructions += VOICE_ORCHESTRATION_INSTRUCTIONS
            await session.init_realtime_session(
                tools=tool_registry.get_qwen_schemas(),
                instructions=instructions,
            )
            qwen_task = asyncio.create_task(
                _qwen_events_to_client(websocket, session, user_id)
            )

        # 发送欢迎消息
        await websocket.send_json({
            "type": "connected",
            "session_id": session._session_id,
            "mode": conn_result.get("mode", "mock"),
            "scenario": session.scenario,
            "model": session.model,
            "emotion_enabled": settings.voice_emotion_detection,
            "duplex_enabled": settings.voice_duplex_mode,
            "tool_call_enabled": settings.agent_function_call_enabled,
        })

        while True:
            raw = await websocket.receive_text()
            # v1.13.x P1-6: 非法 JSON 帧容错——原实现 json.loads 抛异常直接进
            # except Exception 杀死整条连接（恶意/损坏客户端单帧即可中断会话）。
            try:
                msg = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "voice_ws_invalid_json: user=%s msg=%r", user_id, str(raw)[:100],
                )
                try:
                    await websocket.send_json({
                        "type": "error",
                        "message": "无效消息格式（期望 JSON）",
                    })
                except Exception:
                    pass
                continue
            msg_type = msg.get("type", "")

            # ── 音频输入 ──
            if msg_type == "audio":
                audio_b64 = msg.get("data", "")
                audio_format = msg.get("format", "pcm16")

                # 预算校验必须先于解码与上游转发；越界即结束会话并关闭上游
                frame_bytes = _audio_frame_size(audio_b64)
                if frame_bytes is None or frame_bytes > MAX_AUDIO_FRAME_BYTES:
                    await _close_for_audio_budget(websocket, "audio_frame_too_large", "音频帧过大或格式无效")
                    break
                if audio_bytes_received + frame_bytes > recording_budget:
                    await _close_for_audio_budget(websocket, "recording_limit_exceeded", "已超过最大录音时长")
                    break
                audio_bytes_received += frame_bytes

                if is_realtime:
                    # 真双工：直接转发音频到 Qwen-Audio Realtime
                    await session.send_input_audio_buffer_append(audio_b64)
                else:
                    # Mock/降级模式
                    audio_data = _decode_audio_data(audio_b64)
                    # hex/原文回退分支的解码长度可能超出 base64 估算
                    overflow = len(audio_data) - frame_bytes
                    if overflow > 0:
                        audio_bytes_received += overflow
                        if (len(audio_data) > MAX_AUDIO_FRAME_BYTES
                                or audio_bytes_received > recording_budget):
                            await _close_for_audio_budget(
                                websocket, "recording_limit_exceeded", "已超过最大录音时长",
                            )
                            break
                    await _handle_mock_audio(websocket, session, audio_data, audio_format)

            # ── 音频结束标记 ──
            elif msg_type == "audio_end":
                if is_realtime:
                    await session.send_input_audio_buffer_commit()

            # ── 打断 ──
            elif msg_type == "interrupt":
                if is_realtime:
                    await session.send_response_cancel()
                    await session.send_input_audio_buffer_clear()
                    await websocket.send_json({"type": "interrupt_ack"})

            # ── 文本输入 ──
            elif msg_type == "text":
                text = msg.get("content", "")
                if is_realtime:
                    await session.send_text_input(text)
                else:
                    # 语音编排：任务控制 / 多意图并行（命中则直接回复）
                    if await _try_voice_orchestration(websocket, session, text):
                        continue
                    # Mock 模式文本处理
                    session.add_to_context("user", text)
                    intent = OrchestratorAgent.fallback_classify(text)
                    intent_name = intent.get("intent", "general")
                    reply = _get_enhanced_reply(text, intent_name, None)
                    session.add_to_context("assistant", reply, intent_name)
                    await websocket.send_json({
                        "type": "reply",
                        "text": reply,
                        "intent": intent_name,
                    })

            # ── 心跳 ──
            elif msg_type == "ping":
                await websocket.send_json({"type": "pong"})

            # ── 情绪趋势查询 ──
            elif msg_type == "get_emotion_trend":
                trend = session.get_emotion_trend()
                await websocket.send_json({
                    "type": "emotion_trend",
                    "data": trend,
                })

    except WebSocketDisconnect:
        logger.info(f"voice_ws_disconnect: user={user_id}")
    except Exception as e:
        logger.error(f"voice_ws_error: user={user_id}, error={e}")
        try:
            await websocket.send_json({"type": "error", "message": str(e)})
        except Exception:
            logger.warning("voice_ws_error_send_failed", user_id=user_id, exc_info=True)
    finally:
        # 取消后台任务
        if qwen_task and not qwen_task.done():
            qwen_task.cancel()
            try:
                await qwen_task
            except asyncio.CancelledError:
                pass
        _active_voice_ws.pop(ws_id, None)
        try:
            if session is not None:
                await session.close()
        finally:
            _release_voice_slot(user_id)

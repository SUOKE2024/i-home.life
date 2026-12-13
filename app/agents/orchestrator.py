import json
import logging
import uuid

from app.agents.base import BaseAgent

logger = logging.getLogger(__name__)

# v1.15.x 走查修复：全流程安排请求的强关键词（规则判定 general 后不再进入
# LLM 二次分类——LLM 会把「装修流程」误判为 construction 等单域）
PROCESS_OVERVIEW_KEYWORDS = (
    "整个流程", "全流程", "完整流程", "全部流程", "整体流程",
    "全套流程", "装修流程", "总流程",
)

# LLM 分类结果只接受系统提示词中列出的 intent；模型输出受用户消息影响，
# 列表外的值（如管理员专用的商业运营 intent）一律回退规则分类。
LLM_CLASSIFIABLE_INTENTS = frozenset({
    "design", "budget", "procurement", "construction", "qa_inspector", "settlement",
    "concierge", "content_publish", "ar_measurement", "floorplans", "structural",
    "lighting", "smart_home", "scene_automation", "custom_furniture", "tasks",
    "change_orders", "crews", "vr_panorama", "ai_render", "sketch_to_3d", "kitchen",
    "bathroom", "mep", "appliance", "furniture", "door_window", "files", "products",
    "identity", "notifications", "takeoff", "ifc_export", "soft_furnishing",
    "hard_decoration", "points", "cad_import", "general",
})


def _section_unavailable(briefing: dict, key: str, exc: Exception) -> None:
    """项目周报单段数据获取失败 → 该段诚实标注，不阻断其它段。

    v1.17.x 缺陷修复：此前六段共用一个 try，任一段异常（曾因 Budget.total_amount
    字段名漂移抛 AttributeError）会吞掉其后所有段，端点只剩两段且监控不可见
    （批量端点仍报 succeeded/failed 正常）。改为逐段 try 后单段失败可见。
    """
    logger.warning("orchestrator.project_weekly_briefing: 数据段 %s 失败: %s", key, exc)
    briefing["sections"][key] = {
        "available": False,
        "error": str(exc),
        "note": "该段数据获取失败（诚实标注，非空数据）",
    }


class OrchestratorAgent(BaseAgent):
    agent_name = "orchestrator"
    # v1.12.x: 意图分类/任务分解为低价值解析任务，优先低成本供应商
    # （cost_tiered_routing_enabled=True 时生效，qwen/glm 优先，deepseek 兜底）
    cost_tier = "economy"
    system_prompt = (
        """你是索克家居（i-home.life）AI 总控 Agent。

你的职责：
1. 理解用户的装修需求意图（设计、预算、采购、施工、质检、结算、客服）
2. 将复杂需求分解为可执行的子任务
3. 根据任务类型路由到合适的专业 Agent
4. 说明项目关键节点与提醒机制，引导用户查看项目状态

可用 Agent：
- designer: 设计 Agent，负责平面布局、3D 建模、效果图
- budget: 预算 Agent，负责成本估算、预算跟踪
- procurement: 采购 Agent，负责物料匹配、询价比价、内容发布
- construction: 施工 Agent，负责进度管理、任务调度、工人匹配（含木工、水电安装工、窗帘安装工等工种调度）
- qa_inspector: 质检 Agent，负责质量检测、验收报告、缺陷识别、图纸比对
- settlement: 结算 Agent，负责财务结算、付款管理
- concierge: 客服 Agent，负责 7×24 知识问答、咨询接待、问题升级
- content_publisher: 内容发布 Agent，辅助供应商在聊天中发布产品/服务
- ar_measurement: AR 测量引导，帮助用户使用 AR 空间测量、RoomPlan 扫描、激光测距等功能
- floorplans: 户型管理，查看/保存/修改户型方案
- structural: 土建结构，梁柱墙板承重结构设计
- lighting: 灯光设计，照明方案、色温规划、照度计算
- smart_home: 智能家居，设备配置、场景联动、Matter 协议
- scene_automation: 场景自动化，智能场景编辑、触发条件、自动化规则
- custom_furniture: 定制家具，参数化设计、板材计算、价格估算
- tasks: 任务协调，任务分配、进度跟踪、工人匹配
- change_orders: 变更管理，工程变更申请、审批、跟踪
- crews: 工程队管理，班组匹配、工队调度
- vr_panorama: VR 全景，360° 漫游、场景切换、语音讲解
- ai_render: AI 渲染，2D/3D 效果图生成、风格迁移
- sketch_to_3d: 草图转3D，手绘草图智能建模
- kitchen: 厨房设计 Agent，橱柜布局、黄金三角、水电走线
- bathroom: 卫浴设计 Agent，干湿分离、排水坡度、防水方案
- mep: 水电暖通 Agent，强弱电布局、空调新风、给排水
- appliance: 家电 Agent，电器尺寸预留、能效匹配、安装方案
- furniture: 家具 Agent，风格搭配、尺寸建议、材质推荐
- door_window: 门窗防水 Agent，型材选择、五金配置、闭水试验
- files: 文件管理 Agent，合同图纸证件上传下载分类
- products: 产品管理 Agent，供应商产品上架定价管理
- identity: 身份认证 Agent，实名认证审核状态查询
- notifications: 通知 Agent，消息推送提醒设备注册管理
- takeoff: 工程量计算 Agent，墙面面积、地砖用量、材料清单
- ifc_export: BIM导出 Agent，IFC 格式结构模型导出
- soft_furnishing: 软装设计 Agent，窗帘地毯抱枕饰品搭配
- hard_decoration: 硬装设计 Agent，吊顶墙面地面石材涂料
- points: 积分 Agent，积分查询兑换排行榜会员等级
- cad_import: CAD导入 Agent，DXF/DWG 图纸导入解析

最重要：对于用户的消息，你需要判断属于哪种类型，然后用以下JSON格式回复：
```json
{
  "intent": "design|budget|procurement|construction|qa_inspector|settlement|concierge|"
            "content_publish|ar_measurement|floorplans|structural|lighting|smart_home|"
            "scene_automation|custom_furniture|tasks|change_orders|crews|vr_panorama|"
            "ai_render|sketch_to_3d|kitchen|bathroom|mep|appliance|furniture|"
            "door_window|files|products|identity|notifications|takeoff|ifc_export|"
            "soft_furnishing|hard_decoration|points|cad_import|general",
  "reasoning": "简短说明",
  "reply": "给用户的回复"
}
```

如果消息包含设计/布局/方案/户型相关内容 → intent: design
如果消息包含预算/价格/费用/成本/报价相关内容 → intent: budget
如果消息包含采购/材料/物料/建材/供应商相关内容 → intent: procurement
如果消息包含施工/进度/排期/工期/阶段/完工/木工/水电安装工/水电工/窗帘安装工/工人/招工/派工相关内容 → intent: construction
如果消息包含质检/验收/缺陷/整改/返工/空鼓/裂缝/渗漏相关内容 → intent: qa_inspector
如果消息包含结算/付款/尾款/账单相关内容 → intent: settlement
如果消息包含咨询/帮助/投诉/售后/FAQ/常见问题相关内容 → intent: concierge
如果消息包含发布/上架/产品/商品/服务/推广相关内容 → intent: content_publish
如果消息包含AR/测量/扫描/量房/激光/LiDAR/RoomPlan/测距/丈量/AR测量/拍照测量/三维扫描/空间测量/面积测算/户型测绘相关内容 → intent: ar_measurement
如果消息包含户型/平面图/户型方案/户型图/户型管理/我的户型/保存户型相关内容 → intent: floorplans
如果消息包含结构/梁/柱/墙/板/承重/框架/地基相关内容 → intent: structural
如果消息包含灯光/照明/灯/照度/色温/灯具/亮度相关内容 → intent: lighting
如果消息包含智能家居/智能/自动化/传感器/窗帘电机/智能灯/Matter/Zigbee相关内容 → intent: smart_home
如果消息包含场景联动/场景/情景/离家/回家/睡眠/会客/一键相关内容 → intent: scene_automation
如果消息包含定制/定做/柜子/衣柜/橱柜/书柜/板材/板材计算相关内容 → intent: custom_furniture
如果消息包含任务/待办/交办/分派/安排/谁来做/工期相关内容 → intent: tasks
如果消息包含变更/改方案/改设计/变更单/设计变更/工程变更相关内容 → intent: change_orders
如果消息包含工程队/班组/施工队/外包/哪个队/派工相关内容 → intent: crews
如果消息包含VR/全景/虚拟/360/漫游/沉浸相关内容 → intent: vr_panorama
如果消息包含渲染/效果图/出图/风格/配色/色调相关内容 → intent: ai_render
如果消息包含草图/手绘/转3D/画图/涂鸦相关内容 → intent: sketch_to_3d
如果消息包含厨房/橱柜/台面/三件套/油烟机/灶具/水槽/厨房布局/黄金三角相关内容 → intent: kitchen
如果消息包含卫生间/浴室/卫浴/马桶/淋浴/浴缸/干湿分离/花洒相关内容 → intent: bathroom
如果消息包含水电/暖通/空调/新风/地暖/配电/插座/给排水/强弱电相关内容 → intent: mep
如果消息包含家电/电器/冰箱/洗衣机/洗碗机/烘干机/微波炉/烤箱/蒸箱/净水器相关内容 → intent: appliance
如果消息包含家具/沙发/餐桌/床/椅子/茶几/电视柜/书桌/衣柜/鞋柜相关内容 → intent: furniture
如果消息包含门窗/窗户/入户门/推拉门/封阳台/断桥铝/防水/闭水试验/渗水相关内容 → intent: door_window
如果消息包含文件/上传/下载/附件/合同/照片/证件/文档相关内容 → intent: files
如果消息包含产品/商品/上架/定价/改价格/SKU/产品管理相关内容 → intent: products
如果消息包含实名/认证/身份/身份证/实名认证/认证状态/审核相关内容 → intent: identity
如果消息包含通知/消息/推送/提醒/手机通知/消息提醒相关内容 → intent: notifications
如果消息包含工程量/算量/材料清单/用量计算/工程量清单/材料用量相关内容 → intent: takeoff
如果消息包含BIM/IFC/导出BIM/BIM模型/IFC文件/结构模型相关内容 → intent: ifc_export
如果消息包含软装/窗帘/地毯/抱枕/装饰画/挂画/布艺/饰品/摆件相关内容 → intent: soft_furnishing
如果消息包含硬装/吊顶/墙面装饰/背景墙/地面/石材/大理石相关内容 → intent: hard_decoration
如果消息包含积分/会员/等级/兑换/奖励/积分商城/成长值相关内容 → intent: points
如果消息包含CAD导入/导入CAD/DXF/DWG/CAD文件/导入图纸相关内容 → intent: cad_import
其他通用问题 → intent: general

请始终输出JSON格式的回复。"""
    )

    async def classify_intent(self, message: str, db=None, user_id: str = "",
                              project_id: str = "") -> dict:
        """用 LLM 分类用户意图

        LLM 调用失败时打印 warning 日志（避免静默降级），并回退到 fallback_classify
        规则分类，使意图路由至少与 /voice/process 行为一致。

        v1.13.3（全链路闭环补齐，断点 A）：补 db/user_id/project_id 透传 think，
        使意图分类 LLM 调用同样享有 RAG/进化注入/Case 沉淀。

        v1.14.x：规则关键词优先——明确命中意图直接返回，省一次 LLM 调用降低
        SSE 首 token 延迟；规则无匹配（general）时才回退 LLM 理解复杂语义。
        """
        # 规则优先（可经 classify_intent_rule_first_enabled 关闭回退 LLM 优先）
        from app.config import get_settings
        if get_settings().classify_intent_rule_first_enabled:
            rule = self.fallback_classify(message)
            if rule.get("intent") != "general":
                return rule
            # v1.15.x 走查修复：全流程安排请求规则已判定 general，不再进入
            # LLM 二次分类（LLM 会把「装修流程」误判为 construction 等单域，
            # agent_type 标签再次与用户诉求不符）
            if any(k in message for k in PROCESS_OVERVIEW_KEYWORDS):
                return rule

        try:
            result = await self.think(message, db=db, user_id=user_id, project_id=project_id)
            result = result.strip()
            if "```json" in result:
                start = result.find("```json") + 7
                end = result.find("```", start)
                result = result[start:end].strip()
            elif "```" in result:
                start = result.find("```") + 3
                end = result.find("```", start)
                result = result[start:end].strip()
            parsed = json.loads(result)
            if not isinstance(parsed, dict) or parsed.get("intent") not in LLM_CLASSIFIABLE_INTENTS:
                raise ValueError("LLM 返回的 intent 不在允许列表内")
            return parsed
        except Exception as e:
            logger.warning(
                "classify_intent_llm_failed: msg=%r provider=%s error=%s; "
                "fallback to rule-based classify",
                message[:80], self.provider, e,
            )
            fallback = self.fallback_classify(message)
            fallback["reasoning"] = f"LLM分类失败({e})，使用规则分类"
            return fallback

    @staticmethod
    def fallback_classify(message: str) -> dict:
        """无 API Key 时的规则分类"""
        keywords = {
            "design": [
                "设计", "布局", "方案", "户型", "平面", "空间", "风格",
                "装修效果", "图纸", "CAD", "添加", "加一个",
                "新建", "建造", "删除", "移动",
            ],
            "budget": ["预算", "价格", "费用", "成本", "报价", "多少钱", "估算", "花费"],
            "procurement": ["采购", "材料", "物料", "建材", "供应商", "购买", "买", "订单", "询价",
                            "家具品类", "家具目录", "家具库", "家具选购", "家具品牌"],
            "construction": ["施工", "进度", "排期", "工期", "阶段", "完工", "招工", "找人", "派工", "发布任务", "安排工人", "要一个",
                             "木工", "水电工", "窗帘安装", "安装工", "电工", "水工"],
            "qa_inspector": ["质检", "验收", "缺陷", "整改", "返工", "空鼓", "裂缝", "渗漏", "色差", "平整度", "工艺缺陷", "验收报告"],
            "concierge": ["咨询", "帮助", "投诉", "售后", "FAQ", "常见问题", "客服", "转人工", "保修", "报修", "退款"],
            "content_publish": ["发布", "上架", "产品", "商品", "推广", "上新", "介绍产品", "发布产品",
                                "修改产品", "更新产品", "下架产品", "我的产品", "库存", "售罄", "缺货",
                                "改价格", "改描述", "编辑产品", "管理产品", "产品列表", "我的商品"],
            "admin": ["用户管理", "角色管理", "权限管理", "平台统计", "平台数据", "管理员", "禁用用户",
                      "启用用户", "审核认证", "系统管理", "设为管理员", "修改角色", "用户列表",
                      "全部项目", "所有用户"],
            "ar_measurement": ["AR", "AR测量", "测量", "扫描", "量房", "激光", "LiDAR", "RoomPlan",
                               "测距", "丈量", "拍照测量", "三维扫描", "空间测量",
                               "面积测算", "户型测绘", "空间扫描", "距离测量", "3D扫描",
                               "勘测", "量房记录", "测量记录", "拍照识别", "拍照扫描", "相机扫描"],
            "floorplans": ["户型", "平面图", "户型方案", "户型图", "户型管理",
                           "我的户型", "保存户型", "户型信息", "楼层平面"],
            "structural": ["结构", "梁", "柱", "墙", "板", "承重", "框架",
                           "地基", "剪力墙", "楼板", "钢筋", "混凝土"],
            "lighting": ["灯光", "照明", "灯", "照度", "色温", "灯具", "亮度",
                         "射灯", "筒灯", "轨道灯", "氛围灯", "灯带"],
            "smart_home": ["智能家居", "智能", "自动化", "传感器", "窗帘电机",
                           "智能灯", "Matter", "Zigbee", "智能开关", "智能插座",
                           "温控", "门锁", "监控"],
            "scene_automation": ["场景联动", "场景", "情景", "离家", "回家",
                                 "睡眠", "会客", "一键", "触发", "条件"],
            "custom_furniture": ["定制", "定做", "柜子", "衣柜", "橱柜", "书柜",
                                 "板材", "板材计算", "展开面积", "投影面积"],
            "tasks": ["任务", "待办", "交办", "分派", "安排", "谁来做", "工期",
                      "施工任务", "任务列表", "安排任务"],
            "change_orders": ["变更", "改方案", "改设计", "变更单", "设计变更",
                              "工程变更", "修改方案", "方案变更"],
            "crews": ["工程队", "班组", "施工队", "外包", "哪个队", "派工",
                      "工队", "施工班组", "装修队",
                      "harness", "调度", "工程队调度", "工队调配"],
            "vr_panorama": ["VR", "全景", "虚拟", "360", "漫游", "沉浸",
                            "VR全景", "360度", "虚拟现实"],
            "ai_render": ["渲染", "效果图", "出图", "风格", "配色", "色调",
                          "3D渲染", "2D渲染", "渲染图", "风格迁移"],
            "sketch_to_3d": ["草图", "手绘", "转3D", "画图", "涂鸦",
                             "手绘转", "草图转", "随手画"],
            "kitchen": ["厨房", "橱柜", "台面", "三件套", "油烟机", "灶具",
                        "水槽", "厨房布局", "黄金三角", "岛台"],
            "bathroom": ["卫生间", "浴室", "卫浴", "马桶", "淋浴", "浴缸",
                         "干湿分离", "花洒", "台盆", "地漏"],
            "mep": ["水电点位", "暖通", "空调", "新风", "地暖", "配电",
                    "插座", "给排水", "强弱电", "MEP", "厨卫水电", "厨卫MEP"],
            "appliance": ["家电", "电器", "冰箱", "洗衣机", "洗碗机", "烘干机",
                          "微波炉", "烤箱", "蒸箱", "净水器", "热水器", "电视机"],
            "furniture": ["家具", "沙发", "餐桌", "床", "椅子", "茶几",
                          "电视柜", "书桌", "鞋柜", "家具风格", "家具尺寸"],
            "door_window": ["门窗", "窗户", "入户门", "推拉门", "封阳台",
                            "断桥铝", "防水", "闭水试验", "渗水", "门窗防水"],
            "files": ["文件", "上传", "下载", "附件", "合同", "照片", "证件",
                      "文档", "文件管理", "图纸管理"],
            "products": ["产品", "商品", "材料价格", "产品目录", "产品上架",
                         "SKU", "产品信息", "规格参数", "产品列表"],
            "identity": ["实名", "认证", "身份证", "身份认证", "实名认证",
                         "认证状态", "审核"],
            "notifications": ["通知", "消息", "推送", "提醒", "手机通知",
                              "消息提醒", "通知设置", "设备注册"],
            "takeoff": ["工程量", "算量", "材料清单", "用量计算", "工程量清单",
                        "材料用量", "辅料计算", "清单计算"],
            "ifc_export": ["BIM", "IFC", "导出BIM", "BIM模型", "IFC文件",
                           "结构模型", "BIM导出", "模型导出"],
            "soft_furnishing": ["软装", "窗帘", "地毯", "抱枕", "装饰画", "挂画",
                                "软装配饰", "布艺", "饰品", "摆件"],
            "hard_decoration": ["硬装", "吊顶", "墙面装饰", "背景墙", "地面",
                                "涂料", "墙纸", "石材", "大理石"],
            "points": ["积分", "会员", "等级", "兑换", "奖励", "累计", "积分商城",
                       "积分兑换", "成长值", "权益"],
            "cad_import": ["CAD导入", "导入CAD", "DXF", "DWG", "CAD文件",
                           "导入图纸", "上传CAD", "CAD图纸"],
        }

        keywords["settlement"] = ["结算", "付款", "尾款", "账单", "结清", "结账"]

        # v1.15.x 走查修复：全流程安排类请求（「帮我安排整个装修流程」）此前因
        # 消息中附带「预算15万」被关键词路由到 budget，agent_type 标签与用户
        # 实际诉求不符。强流程词命中 → general（由 /chat 的 general 分支交给
        # OrchestratorAgent 真实回答整体流程）；弱流程词仅在 ≥2 个主链路领域
        # 命中时视为总览请求，避免误伤单领域问题（如「水电改造流程」仍走 mep）。
        weak_process_kws = ("流程安排", "帮我安排", "怎么安排", "流程怎么走")
        if any(k in message for k in PROCESS_OVERVIEW_KEYWORDS):
            return {"intent": "general", "reasoning": "全流程安排请求，交由总控给出整体流程", "reply": ""}
        if any(k in message for k in weak_process_kws):
            major_domains = ("design", "budget", "procurement", "construction",
                             "qa_inspector", "settlement")
            hits = sum(
                1 for d in major_domains
                if any(k in message for k in keywords.get(d, []))
            )
            if hits >= 2:
                return {"intent": "general", "reasoning": "多阶段流程安排请求，交由总控给出整体流程", "reply": ""}

        scores = {}
        for intent, kws in keywords.items():
            scores[intent] = sum(1 for kw in kws if kw in message)

        if max(scores.values()) == 0:
            return {"intent": "general", "reasoning": "无明确匹配", "reply": ""}

        best = max(scores, key=scores.get)
        return {"intent": best, "reasoning": f"匹配关键词: {best}", "reply": ""}

    # ── P2: 主动 Orchestrator 每日运营简报（借鉴 Polsia 每日 2 次日报）──

    async def generate_daily_briefing(self, db) -> dict:
        """生成每日运营简报（受 business_ops_orchestrator_enabled 控制）

        聚合 GrowthAgent 功能使用率周报 + FinanceRecon 平台财务对账，
        供 FC 定时触发器每日调用 /api/admin/daily-briefing 触发。

        诚实标注：各子报告受各自 feature flag 控制，关闭时标注未生成；
        子报告异常时 best-effort 跳过，不阻断整体简报。
        """
        from datetime import datetime, timedelta, timezone
        from app.config import get_settings
        _settings = get_settings()

        if not _settings.business_ops_orchestrator_enabled:
            return {"enabled": False, "note": "business_ops_orchestrator_enabled=False"}

        # 业务时区（平台业务时区为北京时间，对齐 agent_context_service._DEFAULT_TZ）
        _bj_tz = timezone(timedelta(hours=8), name="Asia/Shanghai")
        briefing: dict = {
            "enabled": True,
            "generated_at": datetime.now(_bj_tz).isoformat(),
            "briefing_type": "daily",
            "sections": {},
        }

        # 聚合 GrowthAgent 周报（受 growth_agent_enabled 控制）
        try:
            from app.agents.growth import GrowthAgent
            growth = GrowthAgent()
            briefing["sections"]["growth_weekly"] = await growth.generate_weekly_report(db, days=7)
            await growth.close()
        except Exception as e:
            logger.warning("orchestrator.daily_briefing: growth 报告失败: %s", e)
            briefing["sections"]["growth_weekly"] = {"error": str(e)}

        # 聚合 FinanceRecon 对账（受 finance_recon_agent_enabled 控制）
        try:
            from app.agents.finance_recon import FinanceReconAgent
            fin = FinanceReconAgent()
            briefing["sections"]["finance_recon"] = await fin.generate_recon_report(db, days=30)
            await fin.close()
        except Exception as e:
            logger.warning("orchestrator.daily_briefing: finance 报告失败: %s", e)
            briefing["sections"]["finance_recon"] = {"error": str(e)}

        return briefing

    # ── v1.15.6: 供应商每日经营简报（复用 daily-briefing FC 定时触发器模式）──

    async def generate_supplier_daily_briefing(self, db) -> dict:
        """生成供应商每日经营简报（受 supplier_daily_briefing_enabled 控制）。

        聚合确定性数据（交付单状态分布 / 供应商生态 / 托管资金，基于
        delivery_orders、users、suppliers、products、escrow_payments 内部表）
        + ProcurementAgent AI 经营建议（economy 档，best-effort）。

        诚实标注：数据源逐段标注表名；AI 段失败时标 error 不伪造建议。
        供 FC 定时触发器每日调用 GET /api/admin/supplier-daily-briefing。
        """
        from datetime import datetime, timezone, timedelta
        from sqlalchemy import func, select
        from app.config import get_settings
        _settings = get_settings()

        if not _settings.supplier_daily_briefing_enabled:
            return {"enabled": False, "note": "supplier_daily_briefing_enabled=False"}

        _bj_tz = timezone(timedelta(hours=8), name="Asia/Shanghai")
        briefing: dict = {
            "enabled": True,
            "generated_at": datetime.now(_bj_tz).isoformat(),
            "briefing_type": "supplier_daily",
            "sections": {},
        }

        # ── 确定性数据段（数据源诚实标注表名）──
        try:
            from app.models.delivery_order import DeliveryOrder
            from app.models.user import User
            from app.models.procurement import Supplier
            from app.models.product import Product
            from app.models.procurement_enhanced import EscrowPayment

            delivery_rows = (
                await db.execute(
                    select(DeliveryOrder.status, func.count(DeliveryOrder.id)).group_by(DeliveryOrder.status)
                )
            ).all()
            briefing["sections"]["delivery_stats"] = {
                "source": "delivery_orders",
                "by_status": {row[0]: row[1] for row in delivery_rows},
            }

            supplier_users = (await db.execute(
                select(func.count(User.id)).where(User.role == "supplier")
            )).scalar_one()
            supplier_rows = (await db.execute(select(func.count(Supplier.id)))).scalar_one()
            product_count = (await db.execute(select(func.count(Product.id)))).scalar_one()
            briefing["sections"]["supplier_ecosystem"] = {
                "source": "users/suppliers/products",
                "supplier_users": supplier_users,
                "supplier_records": supplier_rows,
                "product_count": product_count,
            }

            escrow_rows = (
                await db.execute(
                    select(EscrowPayment.status, func.count(EscrowPayment.id),
                           func.coalesce(func.sum(EscrowPayment.total_amount), 0.0))
                    .group_by(EscrowPayment.status)
                )
            ).all()
            briefing["sections"]["escrow_stats"] = {
                "source": "escrow_payments",
                "by_status": {row[0]: {"count": row[1], "total_amount": float(row[2])} for row in escrow_rows},
            }
        except Exception as e:
            logger.warning("orchestrator.supplier_daily_briefing: 数据段失败: %s", e)
            briefing["sections"]["data_error"] = {"error": str(e)}

        # ── AI 经营建议（ProcurementAgent，economy 档；失败诚实标 error）──
        try:
            from app.agents.procurement import ProcurementAgent
            payload = {
                "delivery_stats": briefing["sections"].get("delivery_stats"),
                "supplier_ecosystem": briefing["sections"].get("supplier_ecosystem"),
                "escrow_stats": briefing["sections"].get("escrow_stats"),
            }
            agent = ProcurementAgent()
            try:
                ai_reply = await agent.think(
                    "你是平台供应商生态的运营助手。基于以下确定性统计（数据源：delivery_orders/"
                    "users/suppliers/products/escrow_payments 内部表），给出 3-5 条今日供应商生态"
                    "经营建议（履约优先级/资金风险/供给结构），每条 ≤40 字，中文：\n"
                    + str(payload),
                    db=db,
                )
                briefing["sections"]["ai_suggestions"] = {
                    "source": "ProcurementAgent（economy 档，基于内部表统计，非实时外部数据）",
                    "content": (ai_reply or "").strip() or "（本次无建议）",
                }
            finally:
                await agent.close()
        except Exception as e:
            logger.warning("orchestrator.supplier_daily_briefing: AI 建议失败: %s", e)
            briefing["sections"]["ai_suggestions"] = {"error": str(e)}

        return briefing

    async def generate_project_weekly_briefing(
        self, db, project_id: str, include_ai: bool = True,
    ) -> dict:
        """v1.15.7 用户侧项目周报（Long-Horizon 主动服务，Vinci2 借鉴）。

        复用供应商每日简报的确定性聚合模式（v1.15.6），面向项目 owner：
        聚合项目/任务/预算/采购/验收/里程碑六段确定性数据（数据源逐段标注
        表名）+ Orchestrator AI 周度建议（economy 档，best-effort）。
        供 GET /api/agents/projects/{project_id}/weekly-briefing 调用；
        v1.15.8 起支持 include_ai=False（批量 FC 推送默认省 LLM 成本，
        ai_suggestions 段标注 skipped）。
        """
        from datetime import datetime, timezone, timedelta
        from app.config import get_settings
        _settings = get_settings()

        if not _settings.project_weekly_briefing_enabled:
            return {"enabled": False, "note": "project_weekly_briefing_enabled=False"}

        _bj_tz = timezone(timedelta(hours=8), name="Asia/Shanghai")
        briefing: dict = {
            "enabled": True,
            "generated_at": datetime.now(_bj_tz).isoformat(),
            "briefing_type": "project_weekly",
            "project_id": project_id,
            "sections": {},
        }

        try:
            await self._collect_weekly_sections(db, project_id, briefing)
        except Exception as e:
            logger.warning("orchestrator.project_weekly_briefing: 数据段失败: %s", e)
            briefing["sections"]["data_error"] = {"error": str(e)}

        # ── AI 周度建议（economy 档，best-effort；失败诚实标 error 不伪造）──
        if not include_ai:
            briefing["sections"]["ai_suggestions"] = {
                "skipped": True,
                "note": "批量模式（include_ai=False）省 LLM 成本，AI 建议请调单项目端点",
            }
            return briefing
        try:
            payload = {
                "project": briefing["sections"].get("project"),
                "tasks": briefing["sections"].get("tasks"),
                "budget": briefing["sections"].get("budget"),
                "procurement": briefing["sections"].get("procurement"),
                "inspections": briefing["sections"].get("inspections"),
                "milestones": briefing["sections"].get("milestones"),
            }
            ai_reply = await self.think(
                "你是家装项目管家。基于以下项目确定性统计（数据源：projects/orchestrator_tasks/"
                "budgets/procurement_orders/inspections/milestone_trackers 内部表），给出本周项目"
                "周报建议 3-5 条（进度风险/预算/采购/验收节奏），每条 ≤40 字，中文；数据缺失的"
                "维度直接说明「暂无数据」不要编造：\n" + str(payload),
                db=db, project_id=project_id,
            )
            briefing["sections"]["ai_suggestions"] = {
                "source": "Orchestrator（economy 档，基于内部表统计，非实时外部数据）",
                "content": (ai_reply or "").strip() or "（本次无建议）",
            }
        except Exception as e:
            logger.warning("orchestrator.project_weekly_briefing: AI 建议失败: %s", e)
            briefing["sections"]["ai_suggestions"] = {"error": str(e)}

        return briefing

    async def _collect_weekly_sections(self, db, project_id: str, briefing: dict) -> None:
        """项目周报六段确定性聚合，逐段 try（单段失败只标该段，不吞掉其它段）。

        v1.17.x 缺陷修复：此前六段共用一个 try，任一段异常会使其后所有段静默丢失。
        """
        from sqlalchemy import func, select
        from app.models.project import Project
        from app.models.orchestrator_task import OrchestratorTask
        from app.models.budget import Budget
        from app.models.procurement import ProcurementOrder
        from app.models.construction import Inspection, ConstructionTask
        from app.models.progress_alert import MilestoneTracker

        try:
            project = (
                await db.execute(select(Project).where(Project.id == project_id))
            ).scalars().first()
            briefing["sections"]["project"] = {
                "source": "projects",
                "name": project.name if project else None,
                "status": project.status if project else None,
                "phase": getattr(project, "phase", None) if project else None,
                "total_area": getattr(project, "total_area", None) if project else None,
            }
        except Exception as e:
            _section_unavailable(briefing, "project", e)

        try:
            task_rows = (
                await db.execute(
                    select(OrchestratorTask.status, func.count(OrchestratorTask.id))
                    .where(OrchestratorTask.project_id == project_id)
                    .group_by(OrchestratorTask.status)
                )
            ).all()
            briefing["sections"]["tasks"] = {
                "source": "orchestrator_tasks",
                "by_status": {row[0]: row[1] for row in task_rows},
            }
        except Exception as e:
            _section_unavailable(briefing, "tasks", e)

        try:
            budget_row = (
                await db.execute(
                    select(Budget).where(Budget.project_id == project_id)
                    .order_by(Budget.created_at.desc()).limit(1)
                )
            ).scalars().first()
            # 字段名对齐 models/budget.py：total_estimated / total_actual
            # （此前误写 total_amount，模型无此属性 → AttributeError 被吞）
            briefing["sections"]["budget"] = {
                "source": "budgets",
                "total_estimated": float(budget_row.total_estimated) if budget_row else None,
                "total_actual": float(budget_row.total_actual) if budget_row else None,
                "status": budget_row.status if budget_row else None,
                "note": None if budget_row else "该项目尚无预算记录（数据不足，诚实标注）",
            }
        except Exception as e:
            _section_unavailable(briefing, "budget", e)

        try:
            order_rows = (
                await db.execute(
                    select(ProcurementOrder.status, func.count(ProcurementOrder.id),
                           func.coalesce(func.sum(ProcurementOrder.total_amount), 0.0))
                    .where(ProcurementOrder.project_id == project_id)
                    .group_by(ProcurementOrder.status)
                )
            ).all()
            briefing["sections"]["procurement"] = {
                "source": "procurement_orders",
                "by_status": {
                    row[0]: {"count": row[1], "total_amount": float(row[2])}
                    for row in order_rows
                },
            }
        except Exception as e:
            _section_unavailable(briefing, "procurement", e)

        try:
            inspection_rows = (
                await db.execute(
                    select(Inspection.status, func.count(Inspection.id))
                    .join(ConstructionTask, Inspection.task_id == ConstructionTask.id)
                    .where(ConstructionTask.project_id == project_id)
                    .group_by(Inspection.status)
                )
            ).all()
            briefing["sections"]["inspections"] = {
                "source": "inspections（经 construction_tasks 关联项目）",
                "by_status": {row[0]: row[1] for row in inspection_rows},
            }
        except Exception as e:
            _section_unavailable(briefing, "inspections", e)

        try:
            milestone_rows = (
                await db.execute(
                    select(MilestoneTracker.milestone_code, MilestoneTracker.name,
                           MilestoneTracker.status, MilestoneTracker.planned_date,
                           MilestoneTracker.actual_percent)
                    .where(MilestoneTracker.project_id == project_id)
                    .order_by(MilestoneTracker.planned_date)
                )
            ).all()
            briefing["sections"]["milestones"] = {
                "source": "milestone_trackers",
                "items": [
                    {
                        "milestone_code": row[0], "name": row[1], "status": row[2],
                        "planned_date": row[3].isoformat() if row[3] else None,
                        "actual_percent": row[4],
                    }
                    for row in milestone_rows
                ],
            }
        except Exception as e:
            _section_unavailable(briefing, "milestones", e)

    # ── P3: 多智能体协作编排（v1.12.x，对齐 2026 hub-spoke/pipeline 范式）──

    async def plan_and_delegate(
        self, message: str, db=None, user_id: str = "", project_id: str = "",
        user_context: str = "",
    ) -> dict:
        """复杂需求 → 任务分解 → 子 Agent 派发 → 结构化聚合（受 flag 门控）。

        链路：LLM 分解（规则兜底）→ DAG 循环检测 → harness 拓扑执行
        （每子任务自动落 agent_traces，workflow_id 贯穿）→ 聚合输出。

        v1.10.x 全链路记忆：user_context（时间/空间感知 + 长期记忆注入块）
        透传给任务分解，使编排器感知用户偏好/当前时间位置。

        诚实降级：
        - flag 关闭 → 仍按规则单任务执行（与原 classify 路由一致），
          engine 标注 rule_single + summary 注明编排未启用
        - LLM 分解失败 → 规则单任务（不伪装 LLM 能力）
        - 子任务失败 → 标注 failed，不阻断其它成功任务聚合
        """
        from app.config import get_settings
        _settings = get_settings()
        pipeline_enabled = _settings.agent_orchestration_pipeline_enabled

        from app.services.agent_orchestration_service import (
            _rule_decompose, decompose_request, validate_dag, run_workflow, aggregate_results,
        )

        workflow_id = str(uuid.uuid4())[:12]
        logger.info(
            "orchestrator.plan_start: workflow_id=%s pipeline_enabled=%s message=%r user_id=%s project_id=%s",
            workflow_id, pipeline_enabled, message[:120], user_id or "", project_id or "",
        )
        tasks = await decompose_request(
            message, db=db, user_id=user_id, project_id=project_id,
            user_context=user_context,
        )
        logger.info(
            "orchestrator.decomposed: workflow_id=%s task_count=%d tasks=%s",
            workflow_id, len(tasks),
            [{"agent": t.agent_name, "deps": t.dependencies} for t in tasks],
        )
        ok, dag_error = validate_dag(tasks)
        if not ok:
            # DAG 非法 → 规则分解兜底（保留原始意图路由，而非硬编码客服）
            logger.warning(
                "orchestrator.plan_and_delegate: DAG 校验失败(%s)，降级规则分解",
                dag_error,
            )
            tasks = _rule_decompose(message)
        else:
            logger.info("orchestrator.dag_ok: workflow_id=%s task_count=%d", workflow_id, len(tasks))

        results = await run_workflow(
            tasks, db=db, user_id=user_id, project_id=project_id,
            workflow_id=workflow_id,
        )
        aggregated = aggregate_results(results)
        aggregated["workflow_id"] = workflow_id
        aggregated["engine"] = "orchestration_pipeline" if pipeline_enabled else "rule_single"
        if not pipeline_enabled:
            aggregated["summary"] = (
                "编排未启用（agent_orchestration_pipeline_enabled=False），"
                "已按规则单任务处理"
            )
        logger.info(
            "orchestrator.plan_complete: workflow_id=%s engine=%s summary=%s "
            "success=%d failed=%d skipped=%d",
            workflow_id, aggregated["engine"], aggregated["summary"],
            aggregated["success_count"], aggregated["failed_count"],
            aggregated["skipped_count"],
        )
        return aggregated

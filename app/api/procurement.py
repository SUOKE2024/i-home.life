from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User
from app.models.project import Project
from app.schemas.procurement import (
    SupplierCreate,
    SupplierUpdate,
    SupplierResponse,
    SupplierVerifyRequest,
    QuotationCreate,
    QuotationResponse,
    OrderCreate,
    OrderUpdate,
    OrderResponse,
    DeliveryUpdateRequest,
    DeliveryConfirmRequest,
)
from app.auth import get_current_user
from app.config import get_settings
from app.rbac import require_user_write
from app.services import procurement_service, project_service
from app.agents.procurement import ProcurementAgent
from app.ws import ws_manager

router = APIRouter(prefix="/procurement", tags=["采购"])

# 业务时区（平台业务时区为北京时间，对齐 agent_context_service._DEFAULT_TZ）
_BJ_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")


async def _verify_project_owner(db: AsyncSession, project_id: str, user: User) -> Project:
    """校验当前用户是项目所有者或平台管理员，否则抛 403

    admin 口径修复（2026-09-24 生产交叉验证 H-06）：此前无 admin 分支，导致管理员
    读 ``GET /api/procurement/orders/detail/{order_id}`` 被 403，而同仓 ``verify_project_access``
    明确放行 admin —— 同一份「项目访问权」在不同函数下结论相反。现与后者对齐。
    """
    project = await project_service.get_project(db, project_id)
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="项目不存在")
    if user.role == "admin":
        return project
    if project.owner_id != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该项目")
    return project


class QuotationItem(BaseModel):
    supplier_name: str
    unit_price: float
    quantity: float = 1.0
    delivery_days: int = 7
    rating: float = 4.0


class CompareRequest(BaseModel):
    quotations: list[QuotationItem]


def _mask_phone(phone: str | None) -> str | None:
    """供应商手机号脱敏：保留前 3 后 4，中间 ****（138****1234）。

    v1.2.1 P1-6：供应商联系电话属 PII，列表接口对多用户可见，必须脱敏。
    过短或非标准号码原样返回（避免破坏非手机号格式的联系方式）。
    """
    if not phone or len(phone) < 7:
        return phone
    return phone[:3] + "****" + phone[-4:]


@router.get(
    "/suppliers",
    response_model=list[SupplierResponse],
    summary="获取供应商列表",
    description="获取系统中的供应商列表，可按物料品类筛选。",
    response_description="供应商列表",
    responses={
        200: {"description": "获取成功"},
        401: {"description": "未登录或 Token 无效"},
    },
)
async def list_suppliers(
    category: str | None = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # v1.2.1 P1-6 修复：原 list_suppliers 无 get_current_user 鉴权，匿名可枚举供应商
    # （含联系电话 PII）。现强制登录；并在 pii_masking_enabled 时对手机号脱敏。
    suppliers = await procurement_service.get_suppliers(db, category)
    results = [SupplierResponse.model_validate(s) for s in suppliers]
    if get_settings().pii_masking_enabled:
        for r in results:
            r.phone = _mask_phone(r.phone)
    return results


@router.post(
    "/suppliers",
    response_model=SupplierResponse,
    status_code=status.HTTP_201_CREATED,
    summary="创建供应商",
    description="平台管理员在全站供应商名录中添加供应商（名录对所有登录用户可见并参与采购/设计匹配）。",
    response_description="创建成功，返回供应商信息",
    responses={
        201: {"description": "创建成功"},
        400: {"description": "请求参数无效"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无管理员权限"},
    },
)
async def create_supplier(
    data: SupplierCreate,
    current_user: User = Depends(require_user_write),
    db: AsyncSession = Depends(get_db),
):
    supplier = await procurement_service.create_supplier(db, data.model_dump())
    return SupplierResponse.model_validate(supplier)


@router.patch(
    "/suppliers/{supplier_id}/verify",
    response_model=SupplierResponse,
    summary="设置供应商入驻认证状态",
    description="平台管理员授予/撤销供应商认证（设计 4.2：认证状态平台授予，非供应商自报）。",
    response_description="更新后的供应商信息",
    responses={
        200: {"description": "更新成功"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无管理员权限"},
        404: {"description": "供应商不存在"},
    },
)
async def set_supplier_verified(
    supplier_id: str,
    data: SupplierVerifyRequest,
    current_user: User = Depends(require_user_write),
    db: AsyncSession = Depends(get_db),
):
    """平台管理员授予/撤销供应商认证，未认证供应商在展厅标注 pending 水印。"""
    supplier = await procurement_service.set_supplier_verified(db, supplier_id, data.is_verified)
    if not supplier:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="供应商不存在")
    return SupplierResponse.model_validate(supplier)


@router.patch(
    "/suppliers/{supplier_id}",
    response_model=SupplierResponse,
    summary="更新供应商元数据",
    description="管理员更新供应商信息（含实景展厅全景 showroom_panorama_id，设计 4.2 验厂漫游）。",
    response_description="更新后的供应商信息",
    responses={
        200: {"description": "更新成功"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无管理员权限"},
        404: {"description": "供应商不存在"},
    },
)
async def update_supplier(
    supplier_id: str,
    data: SupplierUpdate,
    current_user: User = Depends(require_user_write),
    db: AsyncSession = Depends(get_db),
):
    """管理员更新供应商元数据（含实景展厅全景绑定，实现供应商线上验厂漫游）。"""
    payload = data.model_dump(exclude_none=True)
    supplier = await procurement_service.update_supplier(db, supplier_id, payload)
    if not supplier:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="供应商不存在")
    return SupplierResponse.model_validate(supplier)


@router.post(
    "/quotations",
    response_model=QuotationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="创建报价单",
    description="为项目的采购需求创建一个新的供应商报价单。",
    response_description="创建成功，返回报价单信息",
    responses={
        201: {"description": "创建成功"},
        400: {"description": "请求参数无效"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "项目不存在"},
    },
)
async def create_quotation(
    data: QuotationCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _verify_project_owner(db, data.project_id, current_user)
    quotation = await procurement_service.create_quotation(db, data.model_dump())
    resp = QuotationResponse.model_validate(quotation)
    await ws_manager.broadcast_to_project(data.project_id, "quotation.created", resp.model_dump())
    return resp


@router.get(
    "/quotations/{project_id}",
    response_model=list[QuotationResponse],
    summary="获取项目报价单列表",
    description="获取指定项目的所有供应商报价单。",
    response_description="报价单列表",
    responses={
        200: {"description": "获取成功"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "项目不存在"},
    },
)
async def get_quotations(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _verify_project_owner(db, project_id, current_user)
    quotations = await procurement_service.get_quotations(db, project_id)
    return [QuotationResponse.model_validate(q) for q in quotations]


@router.post(
    "/orders",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="创建采购订单",
    description="根据报价单创建一个新的采购订单，将报价转化为正式采购订单。",
    response_description="创建成功，返回订单信息",
    responses={
        201: {"description": "创建成功"},
        400: {"description": "请求参数无效"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "项目不存在"},
    },
)
async def create_order(
    data: OrderCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _verify_project_owner(db, data.project_id, current_user)
    order = await procurement_service.create_order(db, data.model_dump())
    resp = OrderResponse.model_validate(order)
    await ws_manager.broadcast_to_project(data.project_id, "order.created", resp.model_dump())
    return resp


@router.get(
    "/orders/{project_id}",
    response_model=list[OrderResponse],
    summary="获取项目采购订单列表",
    description="获取指定项目的所有采购订单。",
    response_description="订单列表",
    responses={
        200: {"description": "获取成功"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "项目不存在"},
    },
)
async def get_project_orders(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _verify_project_owner(db, project_id, current_user)
    orders = await procurement_service.get_project_orders(db, project_id)
    return [OrderResponse.model_validate(o) for o in orders]


@router.get(
    "/orders/detail/{order_id}",
    response_model=OrderResponse,
    summary="获取订单详情",
    description="根据订单 ID 获取采购订单的详细信息。",
    response_description="订单详情",
    responses={
        200: {"description": "获取成功"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "订单不存在"},
    },
)
async def get_order_detail(
    order_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await procurement_service.get_order(db, order_id)
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    await _verify_project_owner(db, order.project_id, current_user)
    return OrderResponse.model_validate(order)


class PaymentIntentVerifyRequest(BaseModel):
    """v1.15.5 可验证支付意图校验请求（AP2 Verifiable Intent 对齐）"""
    token: str
    order_id: str
    amount: float
    actor_user_id: str


@router.post(
    "/orders/{order_id}/payment-intent",
    summary="签发可验证支付意图",
    description=(
        "v1.15.5（2026 智能体支付协议 AP2「可验证意图」对齐）：对采购订单签发 "
        "HMAC-SHA256 意图 token（复用 PASETO 主密钥，短时有效），供结算/担保支付链"
        "校验 Agent 建议付款的真实性。仅签发不扣款（escrow 付款端点已绑定校验，"
        "支付闭环仍为 P2 规划，诚实标注）。"
    ),
    responses={
        200: {"description": "签发成功，返回 token/expires_at"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "订单不存在"},
        503: {"description": "agent_payment_intent_enabled=False"},
    },
)
async def create_payment_intent(
    order_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    settings = get_settings()
    if not settings.agent_payment_intent_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="可验证支付意图未启用",
        )
    order = await procurement_service.get_order(db, order_id)
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    if current_user.role != "admin":
        await _verify_project_owner(db, order.project_id, current_user)

    from app.services.agent_payment_intent import create_payment_intent as _create_intent

    intent = _create_intent(
        order_id=order.id,
        amount=float(order.total_amount),
        actor_user_id=current_user.id,
    )
    return {
        **intent,
        "note": "意图 token 仅证明付款建议真实性（AP2 Verifiable Intent），不触发任何扣款",
    }


@router.post(
    "/payment-intents/verify",
    summary="校验可验证支付意图",
    description=(
        "v1.15.5：结算/担保支付链校验支付意图 token 真实性（签名/过期/字段比对）。"
        "无状态验证，不泄露订单数据。"
    ),
    responses={
        200: {"description": "校验结果 {valid, reason}"},
        401: {"description": "未登录或 Token 无效"},
    },
)
async def verify_payment_intent_endpoint(
    data: PaymentIntentVerifyRequest,
    current_user: User = Depends(get_current_user),
):
    from app.services.agent_payment_intent import verify_payment_intent

    result = verify_payment_intent(
        data.token,
        order_id=data.order_id,
        amount=data.amount,
        actor_user_id=data.actor_user_id,
    )
    return result


@router.patch(
    "/orders/{order_id}",
    response_model=OrderResponse,
    summary="更新采购订单",
    description="根据订单 ID 更新采购订单的部分信息。",
    response_description="更新成功，返回订单信息",
    responses={
        200: {"description": "更新成功"},
        400: {"description": "请求参数无效"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "订单不存在"},
    },
)
async def update_order(
    order_id: str,
    data: OrderUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    existing = await procurement_service.get_order(db, order_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    await _verify_project_owner(db, existing.project_id, current_user)
    order = await procurement_service.update_order(db, order_id, data.model_dump(exclude_unset=True))
    resp = OrderResponse.model_validate(order)
    await ws_manager.broadcast_to_project(order.project_id, "order.updated", resp.model_dump())
    return resp


@router.patch(
    "/orders/{order_id}/status",
    response_model=OrderResponse,
    summary="更新订单状态",
    description="更新采购订单的状态（如：待确认、进行中、已发货、已完成、已取消）。",
    response_description="更新成功，返回订单信息",
    responses={
        200: {"description": "更新成功"},
        400: {"description": "无效的状态值"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "订单不存在"},
    },
)
async def update_order_status(
    order_id: str,
    status_val: str = Query(..., alias="status"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    existing = await procurement_service.get_order(db, order_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    await _verify_project_owner(db, existing.project_id, current_user)
    try:
        order = await procurement_service.update_order_status(db, order_id, status_val)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    resp = OrderResponse.model_validate(order)
    await ws_manager.broadcast_to_project(order.project_id, "order.status_updated", resp.model_dump())
    return resp


@router.delete(
    "/orders/{order_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除采购订单",
    description="根据订单 ID 删除采购订单。",
    response_description="删除成功，无返回内容",
    responses={
        204: {"description": "删除成功"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "订单不存在"},
    },
)
async def delete_order(
    order_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    existing = await procurement_service.get_order(db, order_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    await _verify_project_owner(db, existing.project_id, current_user)
    await procurement_service.delete_order(db, order_id)
    await ws_manager.broadcast_to_project(existing.project_id, "order.deleted", {"id": order_id})


# ── A5 采购交付透明度 ──

@router.patch(
    "/orders/{order_id}/delivery",
    response_model=OrderResponse,
    summary="更新物流状态",
    description="更新采购订单的物流状态、快递单号、承运商和预计送达时间。",
    response_description="更新成功，返回订单信息",
    responses={
        200: {"description": "更新成功"},
        400: {"description": "请求参数无效"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "订单不存在"},
    },
)
async def update_delivery_info(
    order_id: str,
    data: DeliveryUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """更新物流状态"""
    settings = get_settings()
    if not settings.delivery_tracking_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="物流追踪功能未启用",
        )
    existing = await procurement_service.get_order(db, order_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    await _verify_project_owner(db, existing.project_id, current_user)

    update_data = {}
    if data.delivery_status is not None:
        valid_statuses = ["pending", "shipping", "in_transit", "delivered", "delayed", "cancelled"]
        if data.delivery_status not in valid_statuses:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"无效的物流状态。有效值: {', '.join(valid_statuses)}",
            )
        update_data["delivery_status"] = data.delivery_status
    if data.tracking_number is not None:
        update_data["tracking_number"] = data.tracking_number
    if data.carrier is not None:
        update_data["carrier"] = data.carrier
    if data.estimated_delivery_date is not None:
        update_data["estimated_delivery_date"] = data.estimated_delivery_date
    if data.delivery_address is not None:
        update_data["delivery_address"] = data.delivery_address
    if data.assembly_required is not None:
        update_data["assembly_required"] = data.assembly_required
    if data.assembly_difficulty is not None:
        valid_difficulties = ["easy", "medium", "hard", "professional_required"]
        if data.assembly_difficulty not in valid_difficulties:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"无效的安装难度。有效值: {', '.join(valid_difficulties)}",
            )
        update_data["assembly_difficulty"] = data.assembly_difficulty
    if data.delivery_notes is not None:
        update_data["delivery_notes"] = data.delivery_notes

    order = await procurement_service.update_order(db, order_id, update_data)
    resp = OrderResponse.model_validate(order)
    await ws_manager.broadcast_to_project(
        order.project_id, "order.delivery_updated", resp.model_dump()
    )
    return resp


@router.get(
    "/orders/{order_id}/tracking",
    summary="查询物流信息",
    description="查询采购订单的物流追踪信息，包含模拟物流轨迹。",
    response_description="物流追踪信息",
    responses={
        200: {"description": "查询成功"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "订单不存在"},
    },
)
async def get_order_tracking(
    order_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """查询物流信息（含模拟物流轨迹）"""
    settings = get_settings()
    if not settings.delivery_tracking_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="物流追踪功能未启用",
        )
    order = await procurement_service.get_order(db, order_id)
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    await _verify_project_owner(db, order.project_id, current_user)

    # 根据 delivery_status 生成模拟物流轨迹
    tracking_history = _generate_mock_tracking(order)

    return {
        "order_id": order.id,
        "delivery_status": order.delivery_status,
        "tracking_number": order.tracking_number,
        "carrier": order.carrier,
        "estimated_delivery_date": order.estimated_delivery_date.isoformat() if order.estimated_delivery_date else None,
        "actual_delivery_date": order.actual_delivery_date.isoformat() if order.actual_delivery_date else None,
        "delivery_address": order.delivery_address,
        "tracking_history": tracking_history,
        "current_location": tracking_history[-1]["location"] if tracking_history else None,
        # 诚实标注：轨迹为本地生成的模拟数据，未接入真实物流商 API
        "data_source": "mock",
        "data_source_note": "模拟物流轨迹（未接入真实物流商 API）",
    }


def _generate_mock_tracking(order) -> list[dict]:
    """根据订单物流状态生成模拟物流轨迹"""
    from datetime import timedelta

    now = datetime.now()
    tracking = []

    status_steps = {
        "pending": [],
        "shipping": [
            {"status": "已揽件", "location": "发货地仓库", "description": "快递员已揽收包裹"},
        ],
        "in_transit": [
            {"status": "已揽件", "location": "发货地仓库", "description": "快递员已揽收包裹"},
            {"status": "运输中", "location": "分拣中心", "description": "包裹已到达分拣中心"},
            {"status": "运输中", "location": "中转站", "description": "包裹正在中转运输中"},
        ],
        "delivered": [
            {"status": "已揽件", "location": "发货地仓库", "description": "快递员已揽收包裹"},
            {"status": "运输中", "location": "分拣中心", "description": "包裹已到达分拣中心"},
            {"status": "运输中", "location": "中转站", "description": "包裹正在中转运输中"},
            {"status": "派送中", "location": "目的地网点", "description": "快递员正在派送中"},
            {"status": "已签收", "location": order.delivery_address or "收货地址", "description": "包裹已被签收"},
        ],
        "delayed": [
            {"status": "已揽件", "location": "发货地仓库", "description": "快递员已揽收包裹"},
            {"status": "运输中", "location": "分拣中心", "description": "包裹已到达分拣中心"},
            {"status": "异常", "location": "中转站", "description": "包裹因故延迟，请耐心等待"},
        ],
        "cancelled": [
            {"status": "已取消", "location": "发货地仓库", "description": "物流已取消"},
        ],
    }

    steps = status_steps.get(order.delivery_status, [])
    base_time = now - timedelta(hours=len(steps) * 4) if steps else now
    for i, step in enumerate(steps):
        tracking.append({
            "timestamp": (base_time + timedelta(hours=i * 4)).isoformat(),
            "status": step["status"],
            "location": step["location"],
            "description": step["description"],
            "source": "mock",
        })

    return tracking


@router.post(
    "/orders/{order_id}/delivery-confirm",
    response_model=OrderResponse,
    summary="确认收货",
    description="确认收货，将订单物流状态更新为 delivered 并记录实际送达时间。",
    response_description="确认成功，返回订单信息",
    responses={
        200: {"description": "确认成功"},
        400: {"description": "请求参数无效"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "订单不存在"},
    },
)
async def confirm_delivery(
    order_id: str,
    data: DeliveryConfirmRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """确认收货"""
    settings = get_settings()
    if not settings.delivery_tracking_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="物流追踪功能未启用",
        )
    existing = await procurement_service.get_order(db, order_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    await _verify_project_owner(db, existing.project_id, current_user)

    update_data = {
        "delivery_status": "delivered",
        "actual_delivery_date": data.actual_delivery_date or datetime.now(_BJ_TZ),
    }
    if data.delivery_notes:
        update_data["delivery_notes"] = data.delivery_notes

    order = await procurement_service.update_order(db, order_id, update_data)
    resp = OrderResponse.model_validate(order)
    await ws_manager.broadcast_to_project(
        order.project_id, "order.delivery_confirmed", resp.model_dump()
    )
    return resp


# ── F33 自动比价报告 ──
@router.post(
    "/compare",
    summary="AI 自动比价",
    description="AI 对多个供应商报价进行自动对比分析，生成最高性价比推荐。",
    responses={
        200: {"description": "比价成功"},
        400: {"description": "请求参数无效"},
    },
)
async def compare_quotations(
    data: CompareRequest,
    current_user: User = Depends(get_current_user),
):
    agent = ProcurementAgent()
    return agent.generate_comparison_report([q.model_dump() for q in data.quotations])


@router.get(
    "/recommend-suppliers",
    summary="AI 供应商推荐",
    description="AI 根据物料品类智能推荐合适的供应商。",
    responses={
        200: {"description": "推荐成功"},
        400: {"description": "请求参数无效"},
    },
)
async def recommend_suppliers(
    category: str = Query(..., description="物料品类"),
    current_user: User = Depends(get_current_user),
):
    agent = ProcurementAgent()
    return agent.recommend_suppliers(category)


# ── BOM 自动生成采购订单 ──


class VerifyDeliveryRequest(BaseModel):
    notes: str | None = None


class LinkToConstructionRequest(BaseModel):
    order_id: str
    task_id: str


@router.post(
    "/generate-from-bom/{project_id}",
    summary="从 BOM 生成采购订单",
    description="根据项目的 BOM 物料清单自动生成采购订单，按物料品类分组，"
    "为每个品类选择评分最高的供应商创建 draft 状态订单。",
    response_description="生成的采购订单列表",
    responses={
        200: {"description": "生成成功"},
        400: {"description": "项目无 BOM 物料清单"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "项目不存在"},
    },
    tags=["采购"],
)
async def generate_from_bom(
    project_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """从 BOM 物料清单自动生成采购订单

    以销定产（procurement_demand_driven_enabled 默认 True）：在生成采购订单的
    基础上按金额标注需求优先级（紧急/常规/可缓）；flag 关闭时回退原行为。
    """
    await _verify_project_owner(db, project_id, current_user)
    try:
        if get_settings().procurement_demand_driven_enabled:
            result = await procurement_service.drive_procurement_from_bom(db, project_id)
        else:
            result = await procurement_service.generate_from_bom(db, project_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    await ws_manager.broadcast_to_project(project_id, "procurement.bom_generated", result)
    return result


@router.get(
    "/compare-suppliers/{material_id}",
    summary="供应商比价",
    description="获取同一物料的所有供应商报价，按总价排序进行比价分析，"
    "包含供应商评分、交货天数和总成本。",
    response_description="比价结果",
    responses={
        200: {"description": "比价成功"},
        400: {"description": "物料不存在"},
        401: {"description": "未登录或 Token 无效"},
    },
    tags=["采购"],
)
async def compare_suppliers(
    material_id: str,
    quantity: float = Query(default=100.0, description="采购数量"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """多供应商比价分析"""
    try:
        return await procurement_service.compare_suppliers(db, material_id, quantity)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post(
    "/verify-delivery/{order_id}",
    summary="到货核验",
    description="核验采购订单的实际到货情况，对比每个订单行明细的订购数量与实际到货数量，"
    "记录核验时间和差异清单。",
    response_description="核验结果",
    responses={
        200: {"description": "核验成功"},
        400: {"description": "订单不存在"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "订单不存在"},
    },
    tags=["采购"],
)
async def verify_delivery(
    order_id: str,
    data: VerifyDeliveryRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """到货核验"""
    existing = await procurement_service.get_order(db, order_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    await _verify_project_owner(db, existing.project_id, current_user)

    try:
        result = await procurement_service.verify_delivery(db, order_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    # 追加用户备注到 delivery_notes
    if data.notes:
        existing = await procurement_service.get_order(db, order_id)
        if existing:
            existing.delivery_notes = (
                (existing.delivery_notes or "") + f"\n[核验备注] {data.notes}"
            ).strip()
            await db.commit()

    await ws_manager.broadcast_to_project(
        existing.project_id, "procurement.delivery_verified", result
    )
    return result


@router.post(
    "/link-to-construction",
    summary="采购-施工联动",
    description="将采购订单关联到施工任务，当订单已交付时自动更新关联的施工任务状态，"
    "并记录物料到达时间。",
    response_description="联动结果",
    responses={
        200: {"description": "关联成功"},
        400: {"description": "订单或任务不存在，或项目不一致"},
        401: {"description": "未登录或 Token 无效"},
        403: {"description": "无权访问该项目"},
        404: {"description": "订单或任务不存在"},
    },
    tags=["采购"],
)
async def link_to_construction(
    data: LinkToConstructionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """将采购订单关联到施工任务"""
    existing = await procurement_service.get_order(db, data.order_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    await _verify_project_owner(db, existing.project_id, current_user)

    try:
        result = await procurement_service.link_to_construction(
            db, data.order_id, data.task_id
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    await ws_manager.broadcast_to_project(
        existing.project_id, "procurement.linked_to_construction", result
    )
    return result


@router.get(
    "/material-availability/{material_id}",
    summary="物料库存查询",
    description="查询物料在各供应商的库存和可供应情况，返回可用数量、交货周期等信息。",
    response_description="物料供应情况",
    responses={
        200: {"description": "查询成功"},
        400: {"description": "物料不存在"},
        401: {"description": "未登录或 Token 无效"},
    },
    tags=["采购"],
)
async def get_material_availability(
    material_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """查询物料在各供应商的库存和可供应情况"""
    try:
        return await procurement_service.get_material_availability(db, material_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

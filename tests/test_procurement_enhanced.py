"""F33/F34 增强功能测试 — AI 比价 + 担保支付 + 物流追踪 + 样品索要"""

import pytest
from httpx import AsyncClient
from starlette.routing import Mount

# 显式导入增强模型，确保表会被 Base.metadata.create_all 创建
from app.models import procurement_enhanced  # noqa: F401
from app.main import app
from app.api import procurement_enhanced as procurement_enhanced_api
from tests.catalog_helpers import catalog_publisher_headers

# 临时注册增强路由（主代理后续会在 app/main.py 中正式注册）
# 注意：必须注册在 StaticFiles mount 之前，否则会被静态文件拦截返回 405
_enhanced_registered = any(
    getattr(r, "path", "").startswith("/api/procurement-enhanced") for r in app.routes
)
if not _enhanced_registered:
    # 暂时移除根路径 StaticFiles mount（path 可能是 "/" 或 ""）
    _static_mounts = [
        r for r in app.router.routes
        if isinstance(r, Mount) and r.path in ("/", "")
    ]
    app.router.routes = [
        r for r in app.router.routes
        if not (isinstance(r, Mount) and r.path in ("/", ""))
    ]
    # 注册增强路由
    app.include_router(procurement_enhanced_api.router, prefix="/api")
    # 重新添加 StaticFiles mount 到末尾
    app.router.routes.extend(_static_mounts)


async def _register_and_login(client: AsyncClient, phone: str = "13900009001") -> tuple[str, dict]:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": phone, "name": "采购增强测试用户", "password": "test123456"},
    )
    token = resp.json()["access_token"]
    return token, {"Authorization": f"Bearer {token}"}


async def _create_project(client: AsyncClient, headers: dict, name: str = "采购增强测试项目") -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 100.0},
        headers=headers,
    )
    return str(resp.json()["id"])


async def _create_category_material_and_bom(
    client: AsyncClient,
    headers: dict,
    project_id: str,
    category_code: str = "flooring",
    material_sku: str = "PE-MAT-001",
    material_name: str = "增强测试瓷砖",
) -> tuple[str, str]:
    """创建物料分类、物料、BOM 物料，返回 (material_id, bom_item_id)"""
    pub_headers = await catalog_publisher_headers(client)
    cat_resp = await client.post(
        "/api/materials/categories",
        json={"name": f"增强分类-{category_code}", "code": category_code},
        headers=pub_headers,
    )
    cat_id = cat_resp.json()["id"]

    mat_resp = await client.post(
        "/api/materials",
        json={
            "category_id": cat_id,
            "name": material_name,
            "sku": material_sku,
            "unit": "㎡",
            "unit_price": 200.0,
            "brand": "测试品牌",
            "spec": "800×800mm",
        },
        headers=pub_headers,
    )
    material_id = mat_resp.json()["id"]

    bom_resp = await client.post(
        "/api/materials/bom",
        json={
            "project_id": project_id,
            "material_id": material_id,
            "quantity": 50.0,
            "unit_price": 200.0,
        },
        headers=headers,
    )
    bom_item_id = bom_resp.json()["id"]
    return material_id, bom_item_id


async def _create_suppliers(client: AsyncClient, headers: dict, category: str = "flooring") -> list[str]:
    """创建多个供应商，返回 ID 列表"""
    supplier_ids = []
    for idx, (name, rating) in enumerate([
        ("比价供应商A", 4.8),
        ("比价供应商B", 4.2),
        ("比价供应商C", 3.8),
    ]):
        resp = await client.post(
            "/api/procurement/suppliers",
            json={"name": name, "category": category, "rating": rating, "address": "上海市"},
            headers=headers,
        )
        supplier_ids.append(resp.json()["id"])
    return supplier_ids


async def _create_order(
    client: AsyncClient,
    headers: dict,
    project_id: str,
    supplier_id: str,
    material_id: str,
) -> str:
    """创建采购订单，返回 order_id"""
    resp = await client.post(
        "/api/procurement/orders",
        json={
            "project_id": project_id,
            "supplier_id": supplier_id,
            "lines": [{"material_id": material_id, "quantity": 10, "unit_price": 180.0}],
        },
        headers=headers,
    )
    return str(resp.json()["id"])


# ── F33 比价报告 ──

@pytest.mark.asyncio
async def test_generate_comparison_from_bom(client: AsyncClient):
    """F33 从 BOM 生成比价报告"""
    token, headers = await _register_and_login(client, "13900009001")
    project_id = await _create_project(client, headers, "比价报告测试")
    await _create_suppliers(client, headers, "flooring")
    material_id, bom_item_id = await _create_category_material_and_bom(
        client, headers, project_id,
        material_sku="PE-CMP-001", material_name="比价瓷砖",
    )

    # 生成比价报告
    resp = await client.post(
        "/api/procurement-enhanced/comparisons",
        json={"project_id": project_id, "bom_id": None},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["project_id"] == project_id
    assert data["status"] == "completed"
    assert data["item_count"] == 1
    assert data["supplier_count"] >= 1
    assert data["total_quotes"] >= 1
    assert data["total_savings"] >= 0.0
    assert data["report_no"].startswith("PC-")
    assert len(data["items"]) == 1
    item = data["items"][0]
    assert item["material_name"] == "比价瓷砖"
    assert item["quantity"] == 50.0
    assert len(item["quotations"]) >= 1
    assert item["recommended_supplier_id"] is not None
    assert item["recommended_price"] > 0


@pytest.mark.asyncio
async def test_ai_match_suppliers(client: AsyncClient):
    """F33 AI 供应商匹配"""
    token, headers = await _register_and_login(client, "13900009002")
    project_id = await _create_project(client, headers, "AI 匹配测试")
    await _create_suppliers(client, headers, "wall")
    _, bom_item_id = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="wall",
        material_sku="PE-AI-001",
        material_name="AI 匹配涂料",
    )

    resp = await client.post(
        "/api/procurement-enhanced/ai-match",
        json={"bom_item_id": bom_item_id, "location": "上海"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["bom_item_id"] == bom_item_id
    assert data["material_name"] == "AI 匹配涂料"
    assert len(data["matched_suppliers"]) >= 1
    # 综合评分最高的应排第一
    top = data["matched_suppliers"][0]
    assert "score" in top
    assert top["score"] > 0
    assert data["recommended_supplier_id"] == top["supplier_id"]
    assert data["reason"]
    # 诚实标注：每个候选报价都带 source=mock
    for sup in data["matched_suppliers"]:
        assert sup.get("source") == "mock"


@pytest.mark.asyncio
async def test_ai_match_suppliers_quote_source_note(client: AsyncClient, db_session):
    """服务层：ai_match_suppliers 顶层响应带 quote_source_note 诚实标注"""
    from app.models.material import MaterialCategory, Material, BOMItem
    from app.models.procurement import Supplier
    from app.services.procurement_enhanced_service import ai_match_suppliers

    token, headers = await _register_and_login(client, "13900009060")
    project_id = await _create_project(client, headers, "服务层标注测试")

    cat = MaterialCategory(name="服务层标注分类", code="svc_annotate")
    db_session.add(cat)
    await db_session.commit()
    await db_session.refresh(cat)

    material = Material(category_id=cat.id, name="服务层标注物料", sku="PE-SVC-001", unit="㎡", unit_price=200.0)
    db_session.add(material)
    await db_session.commit()
    await db_session.refresh(material)

    supplier = Supplier(name="服务层标注供应商", category="svc_annotate", rating=4.5, is_active=True)
    db_session.add(supplier)
    await db_session.commit()
    await db_session.refresh(supplier)

    bom_item = BOMItem(project_id=project_id, material_id=material.id, quantity=10.0, unit_price=200.0)
    db_session.add(bom_item)
    await db_session.commit()
    await db_session.refresh(bom_item)

    result = await ai_match_suppliers(db_session, bom_item, location="上海")
    assert result["quote_source_note"] == "模拟市场报价（真实供应商询价需配置采购 API）"
    assert result["matched_suppliers"]
    for quote in result["matched_suppliers"]:
        assert quote.get("source") == "mock"


@pytest.mark.asyncio
async def test_comparison_rank_and_savings(client: AsyncClient):
    """F33 报价排名 + 节省金额计算"""
    token, headers = await _register_and_login(client, "13900009003")
    project_id = await _create_project(client, headers, "排名节省测试")
    await _create_suppliers(client, headers, "mep")
    _, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="mep",
        material_sku="PE-RANK-001",
        material_name="排名测试电线",
    )

    resp = await client.post(
        "/api/procurement-enhanced/comparisons",
        json={"project_id": project_id},
        headers=headers,
    )
    assert resp.status_code == 201
    comparison = resp.json()

    # 验证报价按综合评分降序排列
    items_resp = await client.get(
        f"/api/procurement-enhanced/comparisons/{comparison['id']}/items",
        headers=headers,
    )
    assert items_resp.status_code == 200
    items = items_resp.json()
    assert len(items) == 1
    quotes = items[0]["quotations"]
    # 至少有 3 个供应商报价
    assert len(quotes) >= 3
    # 验证评分降序
    scores = [q["score"] for q in quotes]
    assert scores == sorted(scores, reverse=True)
    # 推荐供应商应等于排名第一的供应商
    assert items[0]["recommended_supplier_id"] == quotes[0]["supplier_id"]

    # 节省金额：推荐价 vs 最高价
    prices = [q["price"] for q in quotes]
    max_price = max(prices)
    recommended_price = items[0]["recommended_price"]
    expected_savings = round((max_price - recommended_price) * 50.0, 2)
    assert items[0]["savings_per_item"] == expected_savings
    # 总节省金额 ≥ 0（推荐价 ≤ 最高价）
    assert comparison["total_savings"] >= 0


@pytest.mark.asyncio
async def test_comparison_list_get_delete(client: AsyncClient):
    """F33 比价报告列表 + 详情 + 删除"""
    token, headers = await _register_and_login(client, "13900009004")
    project_id = await _create_project(client, headers, "列表删除测试")
    await _create_suppliers(client, headers, "doors_windows")
    await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="doors_windows",
        material_sku="PE-LST-001",
        material_name="列表测试门",
    )

    # 创建报告
    resp = await client.post(
        "/api/procurement-enhanced/comparisons",
        json={"project_id": project_id},
        headers=headers,
    )
    assert resp.status_code == 201
    comparison_id = resp.json()["id"]

    # 列表查询
    list_resp = await client.get(
        f"/api/procurement-enhanced/comparisons/project/{project_id}",
        headers=headers,
    )
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1

    # 详情查询
    detail_resp = await client.get(
        f"/api/procurement-enhanced/comparisons/{comparison_id}",
        headers=headers,
    )
    assert detail_resp.status_code == 200
    assert detail_resp.json()["id"] == comparison_id

    # 删除
    del_resp = await client.delete(
        f"/api/procurement-enhanced/comparisons/{comparison_id}",
        headers=headers,
    )
    assert del_resp.status_code == 204

    # 再次查询应 404
    not_found = await client.get(
        f"/api/procurement-enhanced/comparisons/{comparison_id}",
        headers=headers,
    )
    assert not_found.status_code == 404


@pytest.mark.asyncio
async def test_comparison_empty_bom(client: AsyncClient):
    """F33 空 BOM 生成比价报告应失败"""
    token, headers = await _register_and_login(client, "13900009005")
    project_id = await _create_project(client, headers, "空 BOM 测试")

    resp = await client.post(
        "/api/procurement-enhanced/comparisons",
        json={"project_id": project_id},
        headers=headers,
    )
    assert resp.status_code == 400


# ── F34 担保支付 ──

@pytest.mark.asyncio
async def test_escrow_full_lifecycle(client: AsyncClient):
    """F34 担保支付完整生命周期: 创建 → 付款 → 释放"""
    token, headers = await _register_and_login(client, "13900009010")
    project_id = await _create_project(client, headers, "担保支付测试")
    supplier_ids = await _create_suppliers(client, headers, "kitchen_bath")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="kitchen_bath",
        material_sku="PE-ESC-001",
        material_name="担保支付马桶",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    # 1. 创建担保支付
    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    payment = resp.json()
    assert payment["status"] == "pending"
    assert payment["buyer_paid"] is False
    assert payment["supplier_received"] is False
    assert payment["total_amount"] == 1800.0  # 10 × 180
    # 担保手续费 0.5%
    assert payment["escrow_fee"] == round(1800.0 * 0.005, 2)
    assert payment["escrow_no"].startswith("ES-")
    escrow_id = payment["id"]

    # 2. 买家付款
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/pay",
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "buyer_paid"
    assert resp.json()["buyer_paid"] is True
    assert resp.json()["buyer_paid_at"] is not None

    # 3. 释放资金给供应商
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/release",
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "supplier_received"
    assert resp.json()["supplier_received"] is True
    assert resp.json()["supplier_received_at"] is not None


@pytest.mark.asyncio
async def test_escrow_refund(client: AsyncClient):
    """F34 担保支付退款流程"""
    token, headers = await _register_and_login(client, "13900009011")
    project_id = await _create_project(client, headers, "退款测试")
    supplier_ids = await _create_suppliers(client, headers, "ceiling")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="ceiling",
        material_sku="PE-RFD-001",
        material_name="退款测试吊顶",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    # 创建担保支付
    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id},
        headers=headers,
    )
    escrow_id = resp.json()["id"]

    # 买家付款
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/pay",
        headers=headers,
    )
    assert resp.status_code == 200

    # 申请退款
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/refund",
        json={"reason": "货物与样品不符"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "refunded"
    assert resp.json()["dispute_reason"] == "货物与样品不符"


@pytest.mark.asyncio
async def test_escrow_invalid_state_transitions(client: AsyncClient):
    """F34 担保支付非法状态流转"""
    token, headers = await _register_and_login(client, "13900009012")
    project_id = await _create_project(client, headers, "状态流转测试")
    supplier_ids = await _create_suppliers(client, headers, "appliances")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="appliances",
        material_sku="PE-INV-001",
        material_name="状态流转空调",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    # 创建担保支付
    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id},
        headers=headers,
    )
    escrow_id = resp.json()["id"]

    # 在 pending 状态下直接释放应失败
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/release",
        headers=headers,
    )
    assert resp.status_code == 400

    # 在 pending 状态下退款应失败
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/refund",
        json={"reason": "测试"},
        headers=headers,
    )
    assert resp.status_code == 400

    # 付款
    await client.post(f"/api/procurement-enhanced/escrow/{escrow_id}/pay", headers=headers)

    # 已付款后再次付款应失败
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/pay",
        headers=headers,
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_escrow_not_found(client: AsyncClient):
    """F34 不存在的担保支付"""
    token, headers = await _register_and_login(client, "13900009013")
    resp = await client.get(
        "/api/procurement-enhanced/escrow/non-existent-id",
        headers=headers,
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_escrow_order_not_found(client: AsyncClient):
    """F34 不存在的订单创建担保支付"""
    token, headers = await _register_and_login(client, "13900009014")
    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": "non-existent-order"},
        headers=headers,
    )
    assert resp.status_code == 400


# ── F34 物流追踪 ──

@pytest.mark.asyncio
async def test_logistics_create_and_track(client: AsyncClient):
    """F34 物流单创建 + 轨迹更新 + ETA"""
    token, headers = await _register_and_login(client, "13900009020")
    project_id = await _create_project(client, headers, "物流追踪测试")
    supplier_ids = await _create_suppliers(client, headers, "soft_decor")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="soft_decor",
        material_sku="PE-LOG-001",
        material_name="物流测试沙发",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    # 1. 创建物流单
    resp = await client.post(
        "/api/procurement-enhanced/logistics",
        json={
            "order_id": order_id,
            "carrier": "sf_express",
            "ship_from": "广东深圳市",
            "ship_to": "上海市浦东新区",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    tracking = resp.json()
    assert tracking["status"] == "pending"
    assert tracking["carrier"] == "sf_express"
    assert tracking["tracking_no"].startswith("LG-")
    assert tracking["estimated_arrival"] is not None  # ETA 已计算
    assert tracking["ship_from"] == "广东深圳市"
    assert tracking["ship_to"] == "上海市浦东新区"
    tracking_id = tracking["id"]

    # 2. 更新轨迹：已发货
    resp = await client.patch(
        f"/api/procurement-enhanced/logistics/{tracking_id}",
        json={"status": "shipped", "location": "深圳转运中心", "description": "已揽收"},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "shipped"
    assert len(data["tracking_history"]) == 1
    assert data["tracking_history"][0]["location"] == "深圳转运中心"

    # 3. 更新轨迹：运输中
    resp = await client.patch(
        f"/api/procurement-enhanced/logistics/{tracking_id}",
        json={"status": "in_transit", "location": "上海中转场", "description": "运输中"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert len(resp.json()["tracking_history"]) == 2

    # 4. 更新轨迹：已签收
    resp = await client.patch(
        f"/api/procurement-enhanced/logistics/{tracking_id}",
        json={"status": "delivered", "location": "上海浦东", "description": "客户已签收"},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "delivered"
    assert data["actual_arrival"] is not None
    assert len(data["tracking_history"]) == 3


@pytest.mark.asyncio
async def test_logistics_eta_computation(client: AsyncClient):
    """F34 ETA 计算 — 不同承运商和起止地"""
    from app.services.procurement_enhanced_service import compute_eta
    from app.models.procurement_enhanced import LogisticsTracking

    # 顺丰，同省份
    t1 = LogisticsTracking(
        tracking_no="T1", carrier="sf_express",
        ship_from="上海市闵行区", ship_to="上海市浦东新区",
    )
    eta1 = compute_eta(t1)
    assert eta1 is not None

    # 德邦，跨省份（额外 1 天）
    t2 = LogisticsTracking(
        tracking_no="T2", carrier="debon",
        ship_from="北京市朝阳区", ship_to="上海市浦东新区",
    )
    eta2 = compute_eta(t2)
    assert eta2 is not None

    # 自送，无起止地
    t3 = LogisticsTracking(
        tracking_no="T3", carrier="self_delivery",
        ship_from=None, ship_to=None,
    )
    eta3 = compute_eta(t3)
    assert eta3 is not None


@pytest.mark.asyncio
async def test_logistics_order_query(client: AsyncClient):
    """F34 按订单查询物流"""
    token, headers = await _register_and_login(client, "13900009021")
    project_id = await _create_project(client, headers, "物流查询测试")
    supplier_ids = await _create_suppliers(client, headers, "custom_furniture")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="custom_furniture",
        material_sku="PE-LQ-001",
        material_name="物流查询衣柜",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    # 创建 2 个物流单
    for carrier in ["sf_express", "jd_logistics"]:
        resp = await client.post(
            "/api/procurement-enhanced/logistics",
            json={"order_id": order_id, "carrier": carrier, "ship_from": "广州", "ship_to": "上海"},
            headers=headers,
        )
        assert resp.status_code == 201

    # 按订单查询
    resp = await client.get(
        f"/api/procurement-enhanced/logistics/order/{order_id}",
        headers=headers,
    )
    assert resp.status_code == 200
    assert len(resp.json()) == 2


@pytest.mark.asyncio
async def test_logistics_not_found(client: AsyncClient):
    """F34 不存在的物流单"""
    token, headers = await _register_and_login(client, "13900009022")
    resp = await client.get(
        "/api/procurement-enhanced/logistics/non-existent-id",
        headers=headers,
    )
    assert resp.status_code == 404


# ── F34 样品索要 ──

@pytest.mark.asyncio
async def test_sample_full_lifecycle(client: AsyncClient):
    """F34 样品索要完整流程"""
    token, headers = await _register_and_login(client, "13900009030")
    project_id = await _create_project(client, headers, "样品索要测试")
    supplier_ids = await _create_suppliers(client, headers, "wall")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="wall",
        material_sku="PE-SMP-001",
        material_name="样品测试涂料",
    )

    # 1. 索要样品
    resp = await client.post(
        "/api/procurement-enhanced/samples",
        json={
            "project_id": project_id,
            "supplier_id": supplier_ids[0],
            "material_id": material_id,
            "sample_type": "色卡",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    sample = resp.json()
    assert sample["status"] == "requested"
    assert sample["sample_type"] == "色卡"
    assert sample["shipped_at"] is None
    assert sample["received_at"] is None
    sample_id = sample["id"]

    # 2. 更新状态：已寄出
    resp = await client.patch(
        f"/api/procurement-enhanced/samples/{sample_id}",
        json={"status": "shipped"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "shipped"
    assert resp.json()["shipped_at"] is not None

    # 3. 更新状态：已收到
    resp = await client.patch(
        f"/api/procurement-enhanced/samples/{sample_id}",
        json={"status": "received", "notes": "样品质量良好"},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "received"
    assert data["received_at"] is not None
    assert data["notes"] == "样品质量良好"


@pytest.mark.asyncio
async def test_sample_list_by_project(client: AsyncClient):
    """F34 项目样品列表"""
    token, headers = await _register_and_login(client, "13900009031")
    project_id = await _create_project(client, headers, "样品列表测试")
    supplier_ids = await _create_suppliers(client, headers, "flooring")

    # 创建 2 个样品索要
    for idx in range(2):
        resp = await client.post(
            "/api/procurement-enhanced/samples",
            json={
                "project_id": project_id,
                "supplier_id": supplier_ids[idx],
                "sample_type": "小样",
            },
            headers=headers,
        )
        assert resp.status_code == 201

    # 列表查询
    resp = await client.get(
        f"/api/procurement-enhanced/samples/project/{project_id}",
        headers=headers,
    )
    assert resp.status_code == 200
    assert len(resp.json()) == 2


@pytest.mark.asyncio
async def test_sample_not_found(client: AsyncClient):
    """F34 不存在的样品"""
    token, headers = await _register_and_login(client, "13900009032")
    resp = await client.patch(
        "/api/procurement-enhanced/samples/non-existent-id",
        json={"status": "shipped"},
        headers=headers,
    )
    assert resp.status_code == 404


# ── 服务层直接测试 ──

@pytest.mark.asyncio
async def test_rank_quotations_algorithm():
    """F33 评分算法: 价格 40% + 交期 25% + 库存 15% + 评分 20%"""
    from app.services.procurement_enhanced_service import rank_quotations

    quotations = [
        {"supplier_id": "A", "supplier_name": "A", "price": 100.0, "delivery_days": 5, "in_stock": True, "rating": 4.5},
        {"supplier_id": "B", "supplier_name": "B", "price": 120.0, "delivery_days": 3, "in_stock": True, "rating": 4.8},
        {"supplier_id": "C", "supplier_name": "C", "price": 90.0,
         "delivery_days": 10, "in_stock": False, "rating": 3.5},
    ]
    ranked = rank_quotations(quotations)
    assert len(ranked) == 3
    # 所有都应有 score 字段
    for q in ranked:
        assert "score" in q
        assert 0 <= q["score"] <= 100
    # 应按 score 降序排列
    scores = [q["score"] for q in ranked]
    assert scores == sorted(scores, reverse=True)


@pytest.mark.asyncio
async def test_compute_savings_algorithm():
    """F33 节省金额计算"""
    from app.services.procurement_enhanced_service import compute_savings

    class FakeItem:
        def __init__(self, quotations, recommended_price, quantity):
            self.quotations = quotations
            self.recommended_price = recommended_price
            self.quantity = quantity

    items = [
        # 最高价 120, 推荐价 100, 数量 10 → 节省 200
        FakeItem(
            quotations=[{"price": 100.0}, {"price": 120.0}, {"price": 110.0}],
            recommended_price=100.0,
            quantity=10.0,
        ),
        # 最高价 200, 推荐价 150, 数量 5 → 节省 250
        FakeItem(
            quotations=[{"price": 150.0}, {"price": 200.0}],
            recommended_price=150.0,
            quantity=5.0,
        ),
    ]
    total = compute_savings(items)
    assert total == 450.0


@pytest.mark.asyncio
async def test_rank_quotations_empty():
    """F33 空报价列表"""
    from app.services.procurement_enhanced_service import rank_quotations
    assert rank_quotations([]) == []


# ── F34 担保支付状态机补充分支 ──


@pytest.mark.asyncio
async def test_escrow_dispute_resolve_to_refunded(client: AsyncClient):
    """F34 争议流程: buyer_paid → disputed → resolve(refunded)"""
    token, headers = await _register_and_login(client, "13900009040")
    project_id = await _create_project(client, headers, "争议退款测试")
    supplier_ids = await _create_suppliers(client, headers, "lighting")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="lighting",
        material_sku="PE-DSP-001",
        material_name="争议测试灯具",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    # 创建并付款
    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id}, headers=headers,
    )
    escrow_id = resp.json()["id"]
    await client.post(f"/api/procurement-enhanced/escrow/{escrow_id}/pay", headers=headers)

    # 发起争议
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/dispute",
        json={"reason": "到货损坏"}, headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "disputed"
    assert resp.json()["dispute_reason"] == "到货损坏"

    # 解决争议: 退款
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/resolve",
        json={"resolution": "refunded"}, headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "refunded"


@pytest.mark.asyncio
async def test_escrow_dispute_resolve_to_supplier(client: AsyncClient):
    """F34 争议流程: buyer_paid → disputed → resolve(supplier_received)"""
    token, headers = await _register_and_login(client, "13900009041")
    project_id = await _create_project(client, headers, "争议释放测试")
    supplier_ids = await _create_suppliers(client, headers, "flooring")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="flooring",
        material_sku="PE-DSR-001",
        material_name="争议释放地板",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id}, headers=headers,
    )
    escrow_id = resp.json()["id"]
    await client.post(f"/api/procurement-enhanced/escrow/{escrow_id}/pay", headers=headers)
    await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/dispute",
        json={"reason": "规格不符"}, headers=headers,
    )

    # 解决争议: 释放给供应商
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/resolve",
        json={"resolution": "supplier_received"}, headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "supplier_received"
    assert data["supplier_received"] is True
    assert data["supplier_received_at"] is not None


@pytest.mark.asyncio
async def test_escrow_refund_from_disputed(client: AsyncClient):
    """F34 从争议状态直接退款: disputed → refunded"""
    token, headers = await _register_and_login(client, "13900009042")
    project_id = await _create_project(client, headers, "争议后退款测试")
    supplier_ids = await _create_suppliers(client, headers, "wall")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="wall",
        material_sku="PE-RFD2-001",
        material_name="争议退款涂料",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id}, headers=headers,
    )
    escrow_id = resp.json()["id"]
    await client.post(f"/api/procurement-enhanced/escrow/{escrow_id}/pay", headers=headers)
    await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/dispute",
        json={"reason": "色差"}, headers=headers,
    )

    # 从 disputed 直接退款
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/refund",
        json={"reason": "协商退款"}, headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "refunded"
    assert resp.json()["dispute_reason"] == "协商退款"


@pytest.mark.asyncio
async def test_escrow_dispute_invalid_state(client: AsyncClient):
    """F34 非买家已付款状态不允许发起争议"""
    token, headers = await _register_and_login(client, "13900009043")
    project_id = await _create_project(client, headers, "非法争议测试")
    supplier_ids = await _create_suppliers(client, headers, "mep")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="mep",
        material_sku="PE-INV-DSP-001",
        material_name="非法争议电线",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id}, headers=headers,
    )
    escrow_id = resp.json()["id"]

    # pending 状态下发起争议应失败
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/dispute",
        json={"reason": "测试"}, headers=headers,
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_escrow_resolve_invalid_state(client: AsyncClient):
    """F34 非争议状态不允许解决争议"""
    token, headers = await _register_and_login(client, "13900009044")
    project_id = await _create_project(client, headers, "非法解决测试")
    supplier_ids = await _create_suppliers(client, headers, "ceiling")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="ceiling",
        material_sku="PE-INV-RSV-001",
        material_name="非法解决吊顶",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id}, headers=headers,
    )
    escrow_id = resp.json()["id"]
    # 付款后（buyer_paid，非 disputed）尝试解决争议应失败
    await client.post(f"/api/procurement-enhanced/escrow/{escrow_id}/pay", headers=headers)
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/resolve",
        json={"resolution": "refunded"}, headers=headers,
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_escrow_resolve_invalid_resolution(client: AsyncClient):
    """F34 解决争议的 resolution 参数非法应失败"""
    token, headers = await _register_and_login(client, "13900009045")
    project_id = await _create_project(client, headers, "非法 resolution 测试")
    supplier_ids = await _create_suppliers(client, headers, "appliances")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="appliances",
        material_sku="PE-INV-RES-001",
        material_name="非法 resolution 空调",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id}, headers=headers,
    )
    escrow_id = resp.json()["id"]
    await client.post(f"/api/procurement-enhanced/escrow/{escrow_id}/pay", headers=headers)
    await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/dispute",
        json={"reason": "质量问题"}, headers=headers,
    )

    # 非法 resolution
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/resolve",
        json={"resolution": "unknown"}, headers=headers,
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_list_order_escrow(client: AsyncClient):
    """F34 按订单查询担保支付记录"""
    token, headers = await _register_and_login(client, "13900009046")
    project_id = await _create_project(client, headers, "订单担保列表测试")
    supplier_ids = await _create_suppliers(client, headers, "kitchen_bath")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="kitchen_bath",
        material_sku="PE-LST-ESC-001",
        material_name="列表担保马桶",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    # 创建 2 笔担保支付
    for _ in range(2):
        resp = await client.post(
            "/api/procurement-enhanced/escrow",
            json={"order_id": order_id}, headers=headers,
        )
        assert resp.status_code == 201

    # 按订单查询
    resp = await client.get(
        f"/api/procurement-enhanced/escrow/order/{order_id}", headers=headers,
    )
    assert resp.status_code == 200
    items = resp.json()
    assert len(items) == 2
    assert all(it["order_id"] == order_id for it in items)


@pytest.mark.asyncio
async def test_list_project_escrow(client: AsyncClient):
    """F34 按项目查询担保支付记录（v1.0.16 新增）"""
    token, headers = await _register_and_login(client, "13900009050")
    project_id = await _create_project(client, headers, "项目担保列表测试")
    supplier_ids = await _create_suppliers(client, headers, "kitchen_bath")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="kitchen_bath",
        material_sku="PE-PRJ-ESC-001",
        material_name="项目担保马桶",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    # 创建 2 笔担保支付
    for _ in range(2):
        resp = await client.post(
            "/api/procurement-enhanced/escrow",
            json={"order_id": order_id}, headers=headers,
        )
        assert resp.status_code == 201

    # 按项目查询
    resp = await client.get(
        f"/api/procurement-enhanced/escrow/project/{project_id}", headers=headers,
    )
    assert resp.status_code == 200, resp.text
    items = resp.json()
    assert len(items) == 2
    assert all(it["project_id"] == project_id for it in items)

    # 跨用户访问应被拒绝
    _, headers_b = await _register_and_login(client, "13900009051")
    resp = await client.get(
        f"/api/procurement-enhanced/escrow/project/{project_id}", headers=headers_b,
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_list_project_logistics(client: AsyncClient):
    """F34 按项目查询物流追踪记录（v1.0.16 新增）"""
    token, headers = await _register_and_login(client, "13900009052")
    project_id = await _create_project(client, headers, "项目物流列表测试")
    supplier_ids = await _create_suppliers(client, headers, "custom_furniture")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="custom_furniture",
        material_sku="PE-PRJ-LOG-001",
        material_name="项目物流衣柜",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    # 创建 2 个物流单
    for carrier in ["sf_express", "jd_logistics"]:
        resp = await client.post(
            "/api/procurement-enhanced/logistics",
            json={"order_id": order_id, "carrier": carrier, "ship_from": "广州", "ship_to": "上海"},
            headers=headers,
        )
        assert resp.status_code == 201

    # 按项目查询
    resp = await client.get(
        f"/api/procurement-enhanced/logistics/project/{project_id}", headers=headers,
    )
    assert resp.status_code == 200, resp.text
    items = resp.json()
    assert len(items) == 2
    assert all(it["project_id"] == project_id for it in items)

    # 跨用户访问应被拒绝
    _, headers_b = await _register_and_login(client, "13900009053")
    resp = await client.get(
        f"/api/procurement-enhanced/logistics/project/{project_id}", headers=headers_b,
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_escrow_cross_user_forbidden(client: AsyncClient):
    """F34 跨用户访问担保支付应被拒绝"""
    token_a, headers_a = await _register_and_login(client, "13900009047")
    project_id = await _create_project(client, headers_a, "跨用户A")
    supplier_ids = await _create_suppliers(client, headers_a, "soft_decor")
    material_id, _ = await _create_category_material_and_bom(
        client, headers_a, project_id,
        category_code="soft_decor",
        material_sku="PE-CROSS-001",
        material_name="跨用户沙发",
    )
    order_id = await _create_order(client, headers_a, project_id, supplier_ids[0], material_id)

    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id}, headers=headers_a,
    )
    escrow_id = resp.json()["id"]
    await client.post(f"/api/procurement-enhanced/escrow/{escrow_id}/pay", headers=headers_a)

    # 用户 B 登录，尝试操作 A 的担保支付
    _, headers_b = await _register_and_login(client, "13900009048")
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/release", headers=headers_b,
    )
    assert resp.status_code == 403


# ── F34 其它缺口补充 ──


@pytest.mark.asyncio
async def test_sample_rejected_status(client: AsyncClient):
    """F34 样品被拒绝流程"""
    token, headers = await _register_and_login(client, "13900009049")
    project_id = await _create_project(client, headers, "样品拒绝测试")
    supplier_ids = await _create_suppliers(client, headers, "doors_windows")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="doors_windows",
        material_sku="PE-REJ-001",
        material_name="拒绝测试门",
    )

    resp = await client.post(
        "/api/procurement-enhanced/samples",
        json={
            "project_id": project_id, "supplier_id": supplier_ids[0],
            "material_id": material_id, "sample_type": "小样",
        },
        headers=headers,
    )
    sample_id = resp.json()["id"]

    # 更新为已拒绝
    resp = await client.patch(
        f"/api/procurement-enhanced/samples/{sample_id}",
        json={"status": "rejected", "notes": "样品不合格"},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "rejected"
    assert data["notes"] == "样品不合格"


@pytest.mark.asyncio
async def test_logistics_exception_status(client: AsyncClient):
    """F34 物流异常状态更新"""
    token, headers = await _register_and_login(client, "13900009050")
    project_id = await _create_project(client, headers, "物流异常测试")
    supplier_ids = await _create_suppliers(client, headers, "custom_furniture")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="custom_furniture",
        material_sku="PE-EXC-001",
        material_name="异常测试衣柜",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    resp = await client.post(
        "/api/procurement-enhanced/logistics",
        json={"order_id": order_id, "carrier": "zto", "ship_from": "广州", "ship_to": "上海"},
        headers=headers,
    )
    tracking_id = resp.json()["id"]

    # 更新为异常状态
    resp = await client.patch(
        f"/api/procurement-enhanced/logistics/{tracking_id}",
        json={"status": "exception", "location": "中转场", "description": "包裹破损"},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "exception"
    assert len(data["tracking_history"]) == 1
    assert data["tracking_history"][0]["description"] == "包裹破损"


@pytest.mark.asyncio
async def test_comparison_multiple_bom_items(client: AsyncClient):
    """F33 多物料 BOM 比价报告"""
    token, headers = await _register_and_login(client, "13900009051")
    project_id = await _create_project(client, headers, "多物料比价测试")
    await _create_suppliers(client, headers, "flooring")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="flooring",
        material_sku="PE-MULTI-001",
        material_name="多物料测试A",
    )

    # 再创建一个 BOM 项（复用同品类物料）
    resp = await client.post(
        "/api/materials/bom",
        json={
            "project_id": project_id, "material_id": material_id,
            "quantity": 20.0, "unit_price": 200.0,
        },
        headers=headers,
    )
    assert resp.status_code == 200 or resp.status_code == 201

    resp = await client.post(
        "/api/procurement-enhanced/comparisons",
        json={"project_id": project_id}, headers=headers,
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["item_count"] == 2
    assert len(data["items"]) == 2
    assert data["total_quotes"] >= 2
    # 每个项都有推荐供应商
    for item in data["items"]:
        assert item["recommended_supplier_id"] is not None
        assert item["recommended_price"] > 0


@pytest.mark.asyncio
async def test_escrow_pay_binds_payment_intent(client: AsyncClient):
    """v1.15.8 P2：escrow 买家付款绑定可验证支付意图 token（AP2 Verifiable Intent）"""
    token, headers = await _register_and_login(client, "13900009061")
    project_id = await _create_project(client, headers, "支付意图绑定测试")
    supplier_ids = await _create_suppliers(client, headers, "flooring")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="flooring",
        material_sku="PE-INTENT-001",
        material_name="意图绑定测试瓷砖",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)

    # 1. 创建担保支付
    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    escrow_id = resp.json()["id"]
    escrow_total = resp.json()["total_amount"]

    # 2. 签发支付意图 token
    resp = await client.post(
        f"/api/procurement/orders/{order_id}/payment-intent",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    intent = resp.json()
    assert intent["token"]
    assert intent["order_id"] == order_id
    assert intent["amount"] == escrow_total

    # 3. 携带合法 token 付款 → 200（端到端闭环：签发 → escrow 绑定校验）
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/pay",
        json={"payment_intent_token": intent["token"]},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "buyer_paid"

    # 4. 篡改 token 付款 → 400（签名校验拒绝）
    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    escrow2 = resp.json()["id"]
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow2}/pay",
        json={"payment_intent_token": intent["token"] + "x"},
        headers=headers,
    )
    assert resp.status_code == 400, resp.text
    assert "支付意图校验失败" in resp.json()["detail"]

    # 5. 未携带 token 付款 → 200（兼容旧行为：业主手动付款）
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow2}/pay",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "buyer_paid"


@pytest.mark.asyncio
async def test_escrow_pay_intent_flag_off_fail_closed(client: AsyncClient, monkeypatch):
    """v1.20.x：flag 关闭时携带意图 token → 503 拒绝（不再静默跳过校验）。"""
    from app.config import get_settings

    token, headers = await _register_and_login(client, "13900009062")
    project_id = await _create_project(client, headers, "支付意图 fail-closed 测试")
    supplier_ids = await _create_suppliers(client, headers, "flooring")
    material_id, _ = await _create_category_material_and_bom(
        client, headers, project_id,
        category_code="flooring",
        material_sku="PE-INTENT-OFF-001",
        material_name="意图开关关闭测试瓷砖",
    )
    order_id = await _create_order(client, headers, project_id, supplier_ids[0], material_id)
    resp = await client.post(
        "/api/procurement-enhanced/escrow",
        json={"order_id": order_id},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    escrow_id = resp.json()["id"]

    monkeypatch.setattr(get_settings(), "agent_payment_intent_enabled", False)
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/pay",
        json={"payment_intent_token": "any-token"},
        headers=headers,
    )
    assert resp.status_code == 503, resp.text
    assert "agent_payment_intent_enabled=False" in resp.json()["detail"]

    # 未携带 token 的旧路径不受影响（仍可手动付款）
    resp = await client.post(
        f"/api/procurement-enhanced/escrow/{escrow_id}/pay",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "buyer_paid"

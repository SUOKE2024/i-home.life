"""v1.12.x 编排可观测性指标上报测试。

覆盖：
- /metrics 端点暴露 v1.12.x 新增编排/轨迹指标（agent_orchestration_* / agent_trace_persisted_total）
- 真实编排调用后指标自增（不依赖精确计数，仅断言存在性，兼容 -n auto 并行 worker）
"""
import pytest
from httpx import AsyncClient

from app.config import get_settings
from app.metrics import (
    agent_orchestration_total,
    agent_orchestration_duration_seconds,
    agent_orchestration_task_total,
    agent_trace_persisted_total,
)
from tests.test_agent_orchestration import _register

_SCRAPE_TOKEN = "placeholder-metrics-scrape-token-0123456789"
_SCRAPE_HEADERS = {"Authorization": f"Bearer {_SCRAPE_TOKEN}"}


@pytest.fixture(autouse=True)
def _metrics_scrape_token(monkeypatch):
    monkeypatch.setattr(get_settings(), "metrics_scrape_token", _SCRAPE_TOKEN)


@pytest.mark.asyncio
async def test_metrics_exposes_orchestration_indicators(client: AsyncClient):
    """打点后 /metrics 暴露 v1.12.x 编排/轨迹指标名。"""
    agent_orchestration_total.labels(engine="orchestration_pipeline", status="success").inc()
    agent_orchestration_duration_seconds.labels(engine="orchestration_pipeline").observe(1.5)
    agent_orchestration_task_total.labels(agent="designer", status="success").inc()
    agent_trace_persisted_total.labels(agent="designer", status="success").inc()

    resp = await client.get("/metrics", headers=_SCRAPE_HEADERS)
    assert resp.status_code == 200
    text = resp.text
    for name in (
        "agent_orchestration_total",
        "agent_orchestration_duration_seconds",
        "agent_orchestration_task_total",
        "agent_trace_persisted_total",
    ):
        assert name in text, f"指标 {name} 未在 /metrics 暴露"


@pytest.mark.asyncio
async def test_orchestrate_flow_updates_metrics(client: AsyncClient):
    """真实编排调用后 agent_orchestration_total / task_total 指标可见。"""
    token = await _register(client)
    headers = {"Authorization": f"Bearer {token}"}
    resp = await client.post(
        "/api/agents/orchestrate",
        json={"message": "帮我算一下120平米装修预算"},
        headers=headers,
    )
    assert resp.status_code == 200

    resp = await client.get("/metrics", headers=_SCRAPE_HEADERS)
    assert resp.status_code == 200
    text = resp.text
    assert 'agent_orchestration_total{engine="orchestration_pipeline"' in text
    assert "agent_orchestration_duration_seconds" in text
    # 子任务指标：本次至少有一个子任务执行并计数
    assert 'agent_orchestration_task_total{' in text


@pytest.mark.asyncio
async def test_metrics_rejects_missing_or_wrong_scrape_credential(client: AsyncClient):
    """无凭据 / 错误凭据 / 用户登录令牌均 401，且不带出指标文档。"""
    user_token = await _register(client)
    for headers in (
        {},
        {"Authorization": "Bearer wrong-placeholder-token"},
        {"Authorization": f"Basic {_SCRAPE_TOKEN}"},
        {"Authorization": f"Bearer {user_token}"},
    ):
        resp = await client.get("/metrics", headers=headers)
        assert resp.status_code == 401
        assert "process_" not in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", ["", "too-short-placeholder"])
async def test_metrics_disabled_without_strong_scrape_token(client: AsyncClient, monkeypatch, configured):
    """未配置或过短的抓取凭据时 /metrics 不对外提供（404），即使请求方携带同值。"""
    monkeypatch.setattr(get_settings(), "metrics_scrape_token", configured)
    resp = await client.get("/metrics", headers={"Authorization": f"Bearer {configured}"})
    assert resp.status_code == 404

"""匿名与普通用户不得从健康检查读到集成地址和依赖报错原文。

这些断言描述修复后的行为：漏洞还在时会失败，收口后应通过。
匿名调用方只能得到简短的上下线状态。Vault 地址、密钥指纹、供应商同步
目标、最近一次同步错误、供应商 id、磁盘容量，以及数据库 / Redis / 磁盘 /
密钥管理 / 同步 / 意图契约检查抛出的异常原文，都不得出现在公开响应里。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import get_settings
from app.services import ecosystem_sync
from app.services.secret_manager import get_paseto_key_fingerprint

VAULT_URL = "https://vault-secret-host.invalid:8200"
VAULT_NAMESPACE = "vault-ns-marker"
SYNC_URL = "https://sync-secret-host.invalid"
REDIS_HOST = "redis-secret-host.invalid"
REDIS_URL = f"redis://{REDIS_HOST}:6379/0"
DB_HOST = "127.0.0.1"
DB_URL = f"postgresql+asyncpg://dbuser:placeholder-db-password@{DB_HOST}:1/app"
SUPPLIER_ID = "supplier-marker-7f3a"
SYNC_KEY = "placeholder-sync-key"
VAULT_TOKEN = "placeholder-vault-token"
INTENT_DIR = "/tmp/intent-secret-host.invalid"
DISK_ERROR = "disk probe failed on disk-secret-host.invalid"
SECRET_ERROR = "vault fingerprint probe failed for vault-check-host.invalid"

# 公开响应里不得再出现这些字段名。401 的 detail 不在此列。
_FORBIDDEN_KEYS = frozenset({
    "vault_url",
    "vault_namespace",
    "vault_configured",
    "paseto_key_fingerprint",
    "key_fingerprint",
    "target",
    "last_error",
    "last_local_id",
    "free_gb",
    "total_gb",
    "free_percent",
})

_PUBLIC_HEADERS = {
    "X-Forwarded-For": "203.0.113.50",
    "X-Real-IP": "203.0.113.50",
}


def _configure_integrations(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "secret_manager_enabled", True, raising=False)
    monkeypatch.setattr(settings, "vault_url", VAULT_URL, raising=False)
    monkeypatch.setattr(settings, "vault_token", VAULT_TOKEN, raising=False)
    monkeypatch.setattr(settings, "vault_namespace", VAULT_NAMESPACE, raising=False)
    monkeypatch.setattr(settings, "ecosystem_sync_url", SYNC_URL, raising=False)
    monkeypatch.setattr(settings, "ecosystem_sync_key", SYNC_KEY, raising=False)


def _sync_key_fingerprint() -> str:
    return hashlib.sha256(SYNC_KEY.encode()).hexdigest()[:8]


def _collect_keys(node, found: set[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            found.add(str(key))
            _collect_keys(value, found)
    elif isinstance(node, list):
        for item in node:
            _collect_keys(item, found)


def _assert_no_diagnostics(response, markers: list[str]) -> None:
    """公开响应不得含集成地址、指纹、容量或异常原文。"""
    body_text = response.text
    for marker in markers:
        assert marker not in body_text
    leaked = set()
    _collect_keys(response.json(), leaked)
    assert leaked.isdisjoint(_FORBIDDEN_KEYS)


@pytest.fixture(autouse=True)
def _reset_sync_state():
    ecosystem_sync.reset_status()
    yield
    ecosystem_sync.reset_status()


@pytest.mark.asyncio
async def test_anonymous_health_detail_omits_integration_targets(
    client: AsyncClient, monkeypatch,
):
    """未带令牌、并声明来自公网地址时，响应不含 Vault / 同步目标 / 指纹 / 磁盘容量。"""
    _configure_integrations(monkeypatch)
    response = await client.get("/api/health/detail", headers=_PUBLIC_HEADERS)
    _assert_no_diagnostics(
        response,
        [
            VAULT_URL,
            VAULT_NAMESPACE,
            SYNC_URL,
            get_paseto_key_fingerprint(),
            _sync_key_fingerprint(),
        ],
    )
    assert "checks" not in response.json()


@pytest.mark.asyncio
async def test_homeowner_health_detail_omits_integration_targets(
    client: AsyncClient, auth_headers: dict, monkeypatch,
):
    """普通业主会话同样不能读取这些诊断字段。"""
    me = await client.get("/api/auth/me", headers=auth_headers)
    assert me.status_code == 200
    assert me.json()["role"] == "homeowner"

    _configure_integrations(monkeypatch)
    response = await client.get("/api/health/detail", headers=auth_headers)
    _assert_no_diagnostics(
        response,
        [
            VAULT_URL,
            VAULT_NAMESPACE,
            SYNC_URL,
            get_paseto_key_fingerprint(),
            _sync_key_fingerprint(),
        ],
    )
    assert "checks" not in response.json()


@pytest.mark.asyncio
async def test_anonymous_health_detail_omits_database_and_redis_errors(
    client: AsyncClient, monkeypatch,
):
    """数据库连不上、Redis 主机不可解析时，异常原文不得回到匿名响应。"""
    engine = create_async_engine(DB_URL, connect_args={"timeout": 2})
    monkeypatch.setattr("app.database.engine", engine)
    monkeypatch.setattr(get_settings(), "redis_url", REDIS_URL, raising=False)
    try:
        response = await client.get("/api/health/detail", headers=_PUBLIC_HEADERS)
    finally:
        await engine.dispose()
    _assert_no_diagnostics(
        response,
        [REDIS_HOST, "connecting to", DB_HOST, "Connect call failed"],
    )


@pytest.mark.asyncio
async def test_anonymous_health_detail_omits_sync_failure_record(
    client: AsyncClient, monkeypatch,
):
    """同步推送失败后，匿名响应不得含目标 URL、错误原文和供应商 id。"""
    _configure_integrations(monkeypatch)
    supplier = SimpleNamespace(
        id=SUPPLIER_ID,
        name="marker-supplier",
        category="main",
        is_active=True,
        is_verified=False,
    )
    pushed = await ecosystem_sync.push_supplier(supplier)
    assert pushed is False

    response = await client.get("/api/health/detail", headers=_PUBLIC_HEADERS)
    _assert_no_diagnostics(
        response,
        [SYNC_URL, SUPPLIER_ID, "ConnectError", "Name or service not known"],
    )


@pytest.mark.asyncio
async def test_anonymous_health_detail_omits_disk_exception_text(
    client: AsyncClient, monkeypatch,
):
    """磁盘检查抛错时，异常原文不得出现在匿名响应。"""
    def _disk_usage(_path):
        raise OSError(DISK_ERROR)

    monkeypatch.setattr("shutil.disk_usage", _disk_usage)
    response = await client.get("/api/health/detail", headers=_PUBLIC_HEADERS)
    _assert_no_diagnostics(response, [DISK_ERROR, "disk-secret-host.invalid"])


@pytest.mark.asyncio
async def test_anonymous_health_detail_omits_secret_manager_exception_text(
    client: AsyncClient, monkeypatch,
):
    """密钥指纹计算失败时，真实 get_health_info 把异常交给端点，匿名响应不得带回原文。"""
    _configure_integrations(monkeypatch)

    def _fingerprint_fails() -> str:
        raise OSError(SECRET_ERROR)

    # get_health_info 先清指纹缓存，再调用指纹函数。替身必须保留这一顺序，
    # 否则失败发生在 cache_clear，测不到端点对指纹异常原文的回显。
    monkeypatch.setattr(
        "app.services.secret_manager.clear_fingerprint_cache",
        lambda: None,
    )
    monkeypatch.setattr(
        "app.services.secret_manager.get_paseto_key_fingerprint",
        _fingerprint_fails,
    )
    response = await client.get("/api/health/detail", headers=_PUBLIC_HEADERS)
    _assert_no_diagnostics(response, [SECRET_ERROR, "vault-check-host.invalid"])


@pytest.mark.asyncio
async def test_anonymous_health_detail_omits_sync_status_exception_text(
    client: AsyncClient, monkeypatch,
):
    """sync_status 自身抛错时，匿名响应不得带回异常原文。"""
    def _sync_status_fails():
        raise OSError("sync status failed for sync-probe-host.invalid")

    monkeypatch.setattr(
        "app.services.ecosystem_sync.sync_status",
        _sync_status_fails,
    )
    response = await client.get("/api/health/detail", headers=_PUBLIC_HEADERS)
    _assert_no_diagnostics(
        response,
        ["sync status failed for sync-probe-host.invalid", "sync-probe-host.invalid"],
    )


@pytest.mark.asyncio
async def test_anonymous_health_detail_omits_intent_contract_exception_text(
    client: AsyncClient, monkeypatch,
):
    """意图契约路径不可读时，匿名响应不得含异常原文里的路径。"""
    Path(INTENT_DIR).mkdir(exist_ok=True)
    monkeypatch.setattr(
        get_settings(), "intent_contract_path", INTENT_DIR, raising=False,
    )
    response = await client.get("/api/health/detail", headers=_PUBLIC_HEADERS)
    _assert_no_diagnostics(response, [INTENT_DIR, "Is a directory"])

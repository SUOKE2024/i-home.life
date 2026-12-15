"""跨仓角色映射（R10.1）：JSON 映射表 + 纯函数 resolver + 「缺失即降权」红线。

契约事实源：`config/role_mapping.json`（三仓同源副本，宿主仓 suoke.club
`backend/contracts/role_mapping.json`）。
本模块只做**角色语义转换**，不做鉴权、不读数据库、不发请求：

- 映射表：`mappings["{source_brand}->{target_brand}"][source_role] = target_role`
- 红线（缺失即降权）：映射未配置 / 源角色为空或未知 / 目标角色不在本仓角色表 /
  目标角色属高权角色（含 `*`）→ 一律返回目标仓最小权限角色 `fallback_role`。
  禁止默认透传（把外部角色直接当成本仓角色）、禁止默认升权。
- 取值状态：当前映射表为空（业务口径未定），因此 resolver 恒走降权分支；
  这是**预期行为**，不是缺陷。

纯函数约定：裁决函数 `resolve_role*` 只吃传入的 contract dict，便于单测注入。
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any, Dict, List, Mapping, Optional

CONTRACT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "config",
    "role_mapping.json",
)

# 裁决原因（审计留痕用固定标识，禁止改成自由文本）
REASON_MAPPED = "mapped"
REASON_SOURCE_EMPTY = "source_role_empty"
REASON_SOURCE_BRAND_UNKNOWN = "source_brand_unknown"
REASON_TARGET_BRAND_UNKNOWN = "target_brand_unknown"
REASON_MAPPING_MISSING = "mapping_missing"
REASON_TARGET_UNKNOWN = "target_role_unknown"
REASON_TARGET_PRIVILEGED = "target_role_privileged"


def load_contract(path: str = CONTRACT_PATH) -> Dict[str, Any]:
    """读取映射契约文件（IO 与纯函数裁决分离，便于测试注入）。"""
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


@lru_cache(maxsize=1)
def default_contract() -> Dict[str, Any]:
    """进程内缓存默认契约（文件变更需重启或调用 default_contract.cache_clear()）。"""
    return load_contract()


def _brand_spec(contract: Mapping[str, Any], brand: str) -> Mapping[str, Any]:
    brands = contract.get("brands") or {}
    spec = brands.get(str(brand or "").strip())
    return spec if isinstance(spec, Mapping) else {}


def fallback_role(contract: Mapping[str, Any], target_brand: str) -> str:
    """目标仓最小权限角色（降权落点）。"""
    role = str(_brand_spec(contract, target_brand).get("fallback_role") or "").strip()
    if role:
        return role
    return str(contract.get("default_fallback_role") or "guest").strip()


def mapping_key(source_brand: str, target_brand: str) -> str:
    return f"{str(source_brand or '').strip()}->{str(target_brand or '').strip()}"


def resolve_role_detail(
    contract: Mapping[str, Any],
    source_brand: str,
    source_role: str,
    target_brand: str,
) -> Dict[str, Any]:
    """纯函数：把外部角色裁决为目标仓角色，返回 {role, downgraded, reason}。

    任何不确定情形一律降权（fail-closed 到最小权限），不抛异常。
    """
    fallback = fallback_role(contract, target_brand)
    src_brand = str(source_brand or "").strip()
    dst_brand = str(target_brand or "").strip()
    role = str(source_role or "").strip()

    def _down(reason: str) -> Dict[str, Any]:
        return {"role": fallback, "downgraded": True, "reason": reason}

    if not role:
        return _down(REASON_SOURCE_EMPTY)
    if not _brand_spec(contract, src_brand):
        return _down(REASON_SOURCE_BRAND_UNKNOWN)
    if not _brand_spec(contract, dst_brand):
        return _down(REASON_TARGET_BRAND_UNKNOWN)

    mappings = contract.get("mappings") or {}
    table = mappings.get(mapping_key(src_brand, dst_brand))
    if not isinstance(table, Mapping):
        return _down(REASON_MAPPING_MISSING)
    mapped = str(table.get(role) or "").strip()
    if not mapped:
        return _down(REASON_MAPPING_MISSING)

    spec = _brand_spec(contract, dst_brand)
    roles = {str(r) for r in (spec.get("roles") or [])}
    privileged = {str(r) for r in (spec.get("privileged_roles") or [])}
    if mapped == "*" or mapped in privileged:
        return _down(REASON_TARGET_PRIVILEGED)
    if mapped not in roles:
        return _down(REASON_TARGET_UNKNOWN)
    return {"role": mapped, "downgraded": False, "reason": REASON_MAPPED}


def resolve_role(
    contract: Mapping[str, Any],
    source_brand: str,
    source_role: str,
    target_brand: str,
) -> str:
    """纯函数：外部角色 → 目标仓角色（缺失即降权）。"""
    return str(resolve_role_detail(contract, source_brand, source_role, target_brand)["role"])


def resolve_roles(
    contract: Mapping[str, Any],
    source_brand: str,
    source_roles: Optional[Any],
    target_brand: str,
) -> List[str]:
    """多角色裁决：逐个降权/映射后去重（保持输入顺序）。"""
    if isinstance(source_roles, str):
        source_roles = [source_roles]
    resolved: List[str] = []
    for role in source_roles or []:
        target = resolve_role(contract, source_brand, role, target_brand)
        if target and target not in resolved:
            resolved.append(target)
    return resolved

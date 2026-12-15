"""R10.1：跨仓角色映射 resolver —— 「缺失即降权」红线回归（家居侧）。

契约事实源：`config/role_mapping.json`（三仓同源，宿主仓 suoke.club）。
映射取值当前为空表（业务口径未定），故本测试重点验证**降权路径**，
以及注入映射后仍不得升权到高权角色。
"""
import copy

from app.auth.role_mapping import (
    REASON_MAPPING_MISSING,
    REASON_MAPPED,
    REASON_SOURCE_EMPTY,
    REASON_SOURCE_BRAND_UNKNOWN,
    REASON_TARGET_BRAND_UNKNOWN,
    REASON_TARGET_PRIVILEGED,
    REASON_TARGET_UNKNOWN,
    default_contract,
    fallback_role,
    load_contract,
    mapping_key,
    resolve_role,
    resolve_role_detail,
    resolve_roles,
)


def _contract(**tables) -> dict:
    """默认契约 + 注入映射表（不改动磁盘文件）。"""
    contract = copy.deepcopy(default_contract())
    for key, table in tables.items():
        contract["mappings"][key.replace("__", "->")] = table
    return contract


def test_contract_is_placeholder_with_empty_mappings():
    contract = load_contract()
    assert contract["status"] == "placeholder_values_pending_business_rule"
    assert contract["mappings"], "映射表键位应预置（值为空表示待业务口径）"
    for key, table in contract["mappings"].items():
        assert table == {}, f"{key} 应为空表（取值待业务口径）"


def test_mapping_key_format():
    assert mapping_key("suoke_life", "i_home") == "suoke_life->i_home"


def test_fallback_role_per_brand():
    contract = default_contract()
    assert fallback_role(contract, "i_home") == "homeowner"
    assert fallback_role(contract, "suoke_club") == "member"
    assert fallback_role(contract, "unknown_brand") == contract["default_fallback_role"]


def test_empty_mapping_downgrades_to_min_privilege():
    """核心红线：映射未配置 → 本仓最小权限角色，绝不透传源角色。"""
    contract = default_contract()
    detail = resolve_role_detail(contract, "suoke_life", "doctor", "i_home")
    assert detail == {"role": "homeowner", "downgraded": True, "reason": REASON_MAPPING_MISSING}


def test_no_passthrough_for_privileged_source_role():
    """源角色名恰与本仓高权角色同名（admin）也不得透传。"""
    contract = default_contract()
    assert resolve_role(contract, "suoke_club", "operator", "i_home") == "homeowner"
    assert resolve_role(contract, "suoke_life", "admin", "i_home") == "homeowner"


def test_mapped_role_is_applied():
    contract = _contract(suoke_club__i_home={"provider": "contractor"})
    detail = resolve_role_detail(contract, "suoke_club", "provider", "i_home")
    assert detail == {"role": "contractor", "downgraded": False, "reason": REASON_MAPPED}


def test_mapping_to_privileged_role_downgrades():
    contract = _contract(suoke_club__i_home={"provider": "admin"})
    detail = resolve_role_detail(contract, "suoke_club", "provider", "i_home")
    assert detail["role"] == "homeowner"
    assert detail["downgraded"] is True
    assert detail["reason"] == REASON_TARGET_PRIVILEGED


def test_mapping_to_unknown_role_downgrades():
    contract = _contract(suoke_club__i_home={"provider": "building_captain"})
    detail = resolve_role_detail(contract, "suoke_club", "provider", "i_home")
    assert detail["role"] == "homeowner"
    assert detail["reason"] == REASON_TARGET_UNKNOWN


def test_unmapped_source_role_downgrades():
    contract = _contract(suoke_club__i_home={"provider": "contractor"})
    detail = resolve_role_detail(contract, "suoke_club", "unknown_role", "i_home")
    assert detail["role"] == "homeowner"
    assert detail["reason"] == REASON_MAPPING_MISSING


def test_empty_source_role_downgrades():
    contract = default_contract()
    detail = resolve_role_detail(contract, "suoke_club", "  ", "i_home")
    assert detail["role"] == "homeowner"
    assert detail["reason"] == REASON_SOURCE_EMPTY


def test_unknown_brands_downgrade():
    contract = default_contract()
    assert (
        resolve_role_detail(contract, "ghost", "member", "i_home")["reason"]
        == REASON_SOURCE_BRAND_UNKNOWN
    )
    assert (
        resolve_role_detail(contract, "suoke_club", "member", "ghost")["reason"]
        == REASON_TARGET_BRAND_UNKNOWN
    )


def test_resolve_roles_dedupes_downgraded_results():
    contract = default_contract()
    assert resolve_roles(contract, "suoke_club", ["member", "grower"], "i_home") == ["homeowner"]
    assert resolve_roles(contract, "suoke_club", "member", "i_home") == ["homeowner"]
    assert resolve_roles(contract, "suoke_club", None, "i_home") == []


def test_empty_mapping_never_returns_privileged_role():
    """兜底：空表下三仓互转都只会落在最小权限角色。"""
    contract = default_contract()
    brands = list(contract["brands"])
    for src in brands:
        for dst in brands:
            for role in contract["brands"][src]["roles"]:
                assert resolve_role(contract, src, role, dst) == fallback_role(contract, dst)

"""生态契约 v1.0.0：令牌类型声明的双读归一（纯函数，无外部依赖）。

契约事实源：`suoke.club/backend/contracts/ecosystem_token_contract.json`（R6.2）。

三仓现状：俱乐部用 `typ`（at/rt）、生活侧双写、家居侧用 `type`（access/refresh）
并把 refresh 标记额外写进 PASETO footer。跨品牌链路按单键判断就会误拒或误放，
故验签侧统一按本模块规则**双读**：

1. 先取规范键 `type`（access/refresh/internal/mcp）；
2. 缺失再取历史别名 `typ`（at→access、rt→refresh、mcp→mcp）；
3. 两键同时存在且归一后不一致 → 冲突（调用方必须 fail-closed 拒绝）；
4. 两键都缺失 → 返回空串，由调用方按端点语义决定（access 端点维持历史放行，
   生态令牌必须显式拒绝）。

footer 不属于 claims，只在 `is_refresh_declaration` 中作为**叠加**信号使用，
不得作为类型判定的唯一依据。
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

TOKEN_TYPE_ALIAS_MAP = {"at": "access", "rt": "refresh", "mcp": "mcp"}


class TokenTypeConflict(ValueError):
    """`type` 与 `typ` 声明冲突（疑似伪造或签发缺陷，调用方必须拒绝）。"""


def canonical_token_type(value: Any) -> str:
    """把单个类型字面量归一为规范值（at→access、rt→refresh）；空值返回空串。"""
    text = str(value or "").strip()
    if not text:
        return ""
    return TOKEN_TYPE_ALIAS_MAP.get(text, text)


def normalize_token_type(claims: Optional[Mapping[str, Any]]) -> str:
    """双读 `type` / `typ` 并归一为规范类型。

    Returns:
        "access" / "refresh" / "internal" / "mcp" / 其它原样值；两键均缺失返回 ""。

    Raises:
        TokenTypeConflict: 两键同时存在且归一后不一致。
    """
    if not isinstance(claims, Mapping):
        return ""
    canonical = canonical_token_type(claims.get("type"))
    alias = canonical_token_type(claims.get("typ"))
    if canonical and alias and canonical != alias:
        raise TokenTypeConflict("令牌类型声明冲突（type/typ 不一致）")
    return canonical or alias


def is_access_declaration(
    claims: Optional[Mapping[str, Any]], footer: Optional[Mapping[str, Any]] = None
) -> bool:
    """声明为 access（或未声明类型）且 footer 未标记 refresh。

    access 端点口径：无类型声明的存量令牌维持历史放行；footer.typ=rt 或
    claims 归一为 refresh 任一命中即非 access。
    """
    token_type = normalize_token_type(claims)
    if token_type and token_type != "access":
        return False
    return canonical_token_type((footer or {}).get("typ")) != "refresh"


def is_refresh_declaration(
    claims: Optional[Mapping[str, Any]], footer: Optional[Mapping[str, Any]] = None
) -> bool:
    """声明为 refresh：claims 双读归一为 refresh 或 footer.typ=rt 任一命中。"""
    return (
        normalize_token_type(claims) == "refresh"
        or canonical_token_type((footer or {}).get("typ")) == "refresh"
    )

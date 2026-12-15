"""R6.2：生态契约 v1.0.0 —— 家居侧验签双读 type/typ。

契约事实源：`suoke.club/backend/contracts/ecosystem_token_contract.json`。
覆盖：
1. 纯函数归一（at→access / rt→refresh；冲突 fail-closed）
2. `verify_token`：只带 `typ=rt`（跨品牌风格、无 footer）的令牌不得当访问令牌
3. `verify_refresh_token`：footer typ=rt（本仓历史）或 claims typ=rt/type=refresh 任一命中即认可
4. `verify_life_token`：生态令牌只带 `typ=at` 时归一为 access 后接受，refresh 拒绝
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

import paseto
from paseto.protocols.v4 import ProtocolVersion4 as v4

from app.auth.token_type import (
    TokenTypeConflict,
    canonical_token_type,
    is_access_declaration,
    is_refresh_declaration,
    normalize_token_type,
)
from app.auth.paseto_handler import (
    TokenInvalidError,
    _get_sign_key,
    create_refresh_token,
    create_token,
    verify_refresh_token,
    verify_token,
)


def _claims(**overrides) -> dict:
    now = datetime.now(timezone.utc)
    claims = {
        "sub": "ihome-user-r62",
        "user_id": "ihome-user-r62",
        "role": "homeowner",
        "jti": str(uuid.uuid4()),
        "iat": now.isoformat(),
        "exp": (now + timedelta(hours=1)).isoformat(),
        "iss": "i-home-auth",
        "aud": "i-home-app",
    }
    claims.update(overrides)
    return claims


def _mint(claims: dict, footer: dict | None = None) -> str:
    key = _get_sign_key()
    if footer is None:
        return paseto.create(key=key, purpose="public", claims=claims)
    return paseto.create(key=key, purpose="public", claims=claims, footer=footer)


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


def test_canonical_token_type_maps_aliases():
    assert canonical_token_type("at") == "access"
    assert canonical_token_type("rt") == "refresh"
    assert canonical_token_type("access") == "access"
    assert canonical_token_type("") == ""
    assert canonical_token_type(None) == ""


def test_normalize_token_type_dual_read():
    assert normalize_token_type({"type": "access"}) == "access"
    assert normalize_token_type({"typ": "rt"}) == "refresh"
    assert normalize_token_type({"type": "refresh", "typ": "rt"}) == "refresh"
    assert normalize_token_type({}) == ""


def test_normalize_token_type_conflict_rejected():
    with pytest.raises(TokenTypeConflict):
        normalize_token_type({"type": "access", "typ": "rt"})


def test_declaration_helpers():
    assert is_access_declaration({"type": "access"}) is True
    assert is_access_declaration({}) is True  # 无类型声明的存量令牌维持放行
    assert is_access_declaration({"typ": "rt"}) is False
    assert is_access_declaration({"type": "access"}, {"typ": "rt"}) is False
    assert is_refresh_declaration({}, {"typ": "rt"}) is True
    assert is_refresh_declaration({"typ": "rt"}) is True
    assert is_refresh_declaration({"type": "access"}) is False


# ---------------------------------------------------------------------------
# 本品牌验签路径
# ---------------------------------------------------------------------------


def test_verify_token_accepts_canonical_access():
    payload = verify_token(create_token("ihome-user-r62", "homeowner"))
    assert payload["sub"] == "ihome-user-r62"


def test_verify_token_rejects_typ_rt_only_claim():
    """跨品牌风格：只带 typ=rt、无 footer，也必须判为刷新令牌并拒绝。"""
    token = _mint(_claims(typ="rt"))
    with pytest.raises(TokenInvalidError):
        verify_token(token)


def test_verify_token_rejects_refresh_token():
    token = create_refresh_token("ihome-user-r62", "homeowner")
    with pytest.raises(TokenInvalidError):
        verify_token(token)


def test_verify_token_rejects_conflicting_type_keys():
    token = _mint(_claims(type="access", typ="rt"))
    with pytest.raises(TokenInvalidError):
        verify_token(token)


def test_verify_refresh_token_accepts_footer_only():
    """本仓历史信号：claims 无类型、footer typ=rt 仍认可。"""
    token = _mint(_claims(), footer={"typ": "rt"})
    payload = verify_refresh_token(token)
    assert payload["sub"] == "ihome-user-r62"


def test_verify_refresh_token_accepts_claims_typ_rt_only():
    """双读：只带 claims typ=rt（跨品牌风格、无 footer）也认可为刷新令牌。"""
    token = _mint(_claims(typ="rt"))
    assert verify_refresh_token(token)["sub"] == "ihome-user-r62"


def test_verify_refresh_token_rejects_access_token():
    token = create_token("ihome-user-r62", "homeowner")
    with pytest.raises(TokenInvalidError):
        verify_refresh_token(token)


# ---------------------------------------------------------------------------
# 生态（索克生活）令牌验签双读
# ---------------------------------------------------------------------------


@pytest.fixture()
def life_keypair(monkeypatch):
    """生成生活侧 Ed25519 密钥对：私钥签发、公钥注入 ECOSYSTEM 验签配置。"""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    from app.auth.paseto_handler import (
        _public_key_from_material,
        _secret_key_from_material,
        _secret64_from_seed,
    )

    sk = ed25519.Ed25519PrivateKey.generate()
    seed = sk.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    pub_raw = sk.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    import base64

    public_paserk = "k4.public." + base64.urlsafe_b64encode(pub_raw).rstrip(b"=").decode()
    private_key = _secret_key_from_material(
        "k4.secret." + base64.urlsafe_b64encode(_secret64_from_seed(seed)).rstrip(b"=").decode()
    )
    # 自检：公钥可由 PASERK 还原（与生产验签一致）
    _public_key_from_material(public_paserk)
    return private_key, public_paserk


def _mint_life(private_key, **overrides) -> str:
    now = datetime.now(timezone.utc)
    claims = {
        "user_id": "life-user-r62",
        "sub": "life-user-r62",
        "username": "life_user",
        "roles": ["user"],
        "jti": str(uuid.uuid4()),
        "iat": now.isoformat(),
        "exp": (now + timedelta(hours=1)).isoformat(),
        "iss": "suoke-life-auth",
        "aud": "suoke-life-app",
    }
    claims.update(overrides)
    return paseto.create(key=private_key, purpose="public", claims=claims)


def test_verify_life_token_accepts_typ_alias(life_keypair):
    from app.auth.ecosystem import verify_life_token

    private_key, public_paserk = life_keypair
    claims = verify_life_token(_mint_life(private_key, typ="at"), public_paserk)
    assert claims["type"] == "access"
    assert claims["user_id"] == "life-user-r62"


def test_verify_life_token_rejects_refresh(life_keypair):
    from app.auth.ecosystem import EcosystemAuthError, verify_life_token

    private_key, public_paserk = life_keypair
    with pytest.raises(EcosystemAuthError) as ei:
        verify_life_token(_mint_life(private_key, typ="rt"), public_paserk)
    assert ei.value.code == "ECOSYSTEM_TYPE_MISMATCH"


def test_verify_life_token_rejects_missing_type(life_keypair):
    from app.auth.ecosystem import EcosystemAuthError, verify_life_token

    private_key, public_paserk = life_keypair
    with pytest.raises(EcosystemAuthError) as ei:
        verify_life_token(_mint_life(private_key), public_paserk)
    assert ei.value.code == "ECOSYSTEM_TYPE_MISSING"

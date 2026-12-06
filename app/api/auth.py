from datetime import datetime, timezone

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.database import get_db
from app.models.user import User
from app.rbac import get_effective_permission_codes
from app.models.webauthn_credential import WebAuthnCredential
from app.schemas.user import (
    UserCreate,
    UserLogin,
    OneClickLoginRequest,
    H5OneClickLoginRequest,
    WeChatLoginRequest,
    WeChatBindPhoneRequest,
    RefreshRequest,
    LogoutRequest,
    EcosystemLoginRequest,
    TokenResponse,
    UserResponse,
)
from app.schemas.webauthn import (
    WebAuthnRegisterBeginRequest,
    WebAuthnRegisterCompleteRequest,
    WebAuthnRegisterCompleteResponse,
    WebAuthnLoginBeginRequest,
    WebAuthnLoginCompleteRequest,
    WebAuthnLoginCompleteResponse,
    WebAuthnCredentialResponse,
)
from app.auth.paseto_handler import (
    create_token,
    create_token_pair,
    verify_refresh_token,
    TokenExpiredError,
    TokenInvalidError,
)
from app.auth import get_current_user
from app.services import refresh_token_store
from app.services.user_service import (
    create_user,
    authenticate_user,
    get_or_create_phone_user,
    get_or_create_wechat_user,
    bind_phone_to_user,
)
from app.services import phone_number_auth_service, wechat_oauth_service
from app.services.webauthn_service import (
    webauthn_register_begin,
    webauthn_register_complete,
    webauthn_login_begin,
    webauthn_login_complete,
)
from app.services.audit_log_service import log_audit_event

from app.config import get_settings

router = APIRouter(prefix="/auth", tags=["认证"])

settings = get_settings()


def _token_response(user: User, pair: dict) -> TokenResponse:
    """由令牌对构造响应（剥离内部字段 refresh_jti/family_id）。"""
    return TokenResponse(
        access_token=pair["access_token"],
        token_type=pair["token_type"],
        refresh_token=pair["refresh_token"],
        expires_in=pair["expires_in"],
        user=UserResponse.model_validate(user),
    )


async def _issue_and_persist(db: AsyncSession, user: User) -> dict:
    """签发 access+refresh 令牌对并持久化 refresh 会话行（调用方负责 commit）。

    认证改造 v4.public：登录/注册等改为下发可轮换的 refresh 令牌对；
    refresh 会话行落库，作为复用检测与族撤销的 SSOT。
    """
    pair = create_token_pair(user.id, user.role)
    await refresh_token_store.persist_refresh_token(db, pair, user.id)
    return pair


def _client_ip(request: Request) -> str:
    """从请求中提取客户端 IP（兼容反向代理）"""
    # X-Forwarded-For: client, proxy1, proxy2 — 取第一个
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else ""


# ═══════════════════════════════════════════
#  传统密码登录/注册
# ═══════════════════════════════════════════


@router.post(
    "/register",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="用户注册",
    description="使用手机号和密码创建新账户，成功后返回 PASETO Token 和用户信息。",
    response_description="注册成功，返回访问令牌和用户信息",
    responses={
        201: {"description": "注册成功"},
        400: {"description": "请求参数无效"},
        409: {"description": "手机号已注册"},
    },
    tags=["认证"],
)
async def register(
    data: UserCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    # 注册角色白名单：仅开放非管理角色，禁止自注册 admin（防权限提升）。
    # 管理员账号只能由既有 admin 通过 /api/admin/users/{id}/role 提升。
    allowed_roles = {"homeowner", "designer", "contractor", "supplier"}
    if data.role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效角色。注册可选角色: homeowner / designer / contractor / supplier",
        )

    existing = await db.execute(select(User).where(User.phone == data.phone))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="手机号已注册",
        )

    user = await create_user(db, data)
    pair = await _issue_and_persist(db, user)

    # 审计日志：记录注册事件（失败不影响主流程，受 audit_log_enabled 控制）
    await log_audit_event(
        db=db,
        user_id=user.id,
        action="REGISTER",
        resource_type="user",
        resource_id=user.id,
        details={"role": user.role, "phone_suffix": user.phone[-4:]},
        request_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()

    return _token_response(user, pair)


@router.post(
    "/login",
    response_model=TokenResponse,
    summary="用户登录",
    description="使用手机号和密码登录，验证成功后返回 PASETO Token 和用户信息。",
    response_description="登录成功，返回访问令牌和用户信息",
    responses={
        200: {"description": "登录成功"},
        400: {"description": "请求参数无效"},
        401: {"description": "手机号或密码错误"},
    },
    tags=["认证"],
)
async def login(
    data: UserLogin,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = await authenticate_user(db, data.phone, data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="手机号或密码错误",
        )

    pair = await _issue_and_persist(db, user)

    # 审计日志：记录登录事件（失败不影响主流程，受 audit_log_enabled 控制）
    await log_audit_event(
        db=db,
        user_id=user.id,
        action="LOGIN",
        resource_type="user",
        resource_id=user.id,
        details={"role": user.role},
        request_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()

    return _token_response(user, pair)


@router.get(
    "/me",
    response_model=UserResponse,
    summary="获取当前用户信息",
    description="根据 PASETO Token 返回当前登录用户的账户信息。",
    response_description="当前用户信息",
    responses={
        200: {"description": "获取成功"},
        401: {"description": "未登录或 Token 无效"},
    },
)
async def me(current_user: User = Depends(get_current_user)):
    return UserResponse.model_validate(current_user)


@router.get(
    "/me/permissions",
    summary="获取当前用户生效权限码（菜单/导航出口）",
    description="返回角色与生效权限码（平台默认映射 ∪ DB 角色权限表；admin 返回全集）。"
    "供三端按角色渲染导航与页面触达，v1.15.4 供应商工作台引入。",
    response_description="角色与权限码列表",
    responses={
        200: {"description": "获取成功"},
        401: {"description": "未登录或 Token 无效"},
    },
)
async def me_permissions(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    codes = await get_effective_permission_codes(db, current_user.role)
    return {"role": current_user.role, "permissions": codes}


@router.post(
    "/logout",
    status_code=status.HTTP_200_OK,
    summary="用户登出",
    description="撤销当前 PASETO Token 使其立即失效，并清除服务端用户缓存。"
    "v1.8.1 P0-2：原无 logout 端点，token 签发后 24h 内一直有效，"
    "用户登出/改密码/被禁用后 token 仍可访问。现通过 jti 撤销列表 + 用户缓存失效解决。",
    response_description="登出成功",
    responses={
        200: {"description": "登出成功"},
        401: {"description": "未登录或 Token 无效"},
    },
    tags=["认证"],
)
async def logout(
    request: Request,
    body: LogoutRequest | None = Body(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """撤销当前 token（v1.8.1 P0-2）；认证改造后支持撤销 refresh 令牌族。

    流程：
    1. 从 request.state.paseto_payload 读取 jti + exp（中间件已缓存）
    2. revoke_token(jti, exp) 加入撤销列表（TTL = 剩余 exp 时间）
    3. 若携带 refresh_token → 撤销其整个令牌族（refresh_tokens.revoked=True）
    4. invalidate_user_cache(user_id) 清除 30s LRU 用户缓存
    5. 写审计日志

    向后兼容：旧 token 无 jti → 跳过 blacklist 写入，但仍清缓存。
    多 worker 限制：blacklist 仅当前 worker 生效（FC 单实例 OK）。
    """
    from app.auth import invalidate_user_cache
    from app.auth.paseto_handler import revoke_token

    payload = getattr(request.state, "paseto_payload", None) or {}
    jti = payload.get("jti")
    exp_iso = payload.get("exp")

    if jti and exp_iso:
        revoke_token(jti, exp_iso)
    # 撤销 refresh 令牌族（若客户端携带 refresh_token）
    if body and body.refresh_token:
        try:
            rt_claims = verify_refresh_token(body.refresh_token)
            rt_jti = rt_claims.get("jti")
            rec = await refresh_token_store.get_refresh_token(db, rt_jti) if rt_jti else None
            if rec is not None and rec.user_id == current_user.id:
                await refresh_token_store.revoke_refresh_token_family(db, rec.family_id)
        except (TokenExpiredError, TokenInvalidError):
            pass  # 非法 refresh_token 不阻断登出主流程
    # 无论 jti 是否存在，都清用户缓存（确保被禁用/改密码立即生效）
    invalidate_user_cache(current_user.id)

    # 审计日志：记录登出事件
    await log_audit_event(
        db=db,
        user_id=current_user.id,
        action="LOGOUT",
        resource_type="user",
        resource_id=current_user.id,
        details={"role": current_user.role},
        request_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()

    return {"detail": "登出成功"}


@router.post(
    "/refresh",
    response_model=TokenResponse,
    summary="刷新令牌轮换",
    description="用登录下发的 refresh_token 换取新的 access+refresh 对（同族轮换 + 复用检测）。",
    responses={
        200: {"description": "刷新成功"},
        401: {"description": "刷新令牌无效/过期/重放"},
    },
    tags=["认证"],
)
async def refresh_token(
    data: RefreshRequest,
    db: AsyncSession = Depends(get_db),
):
    """刷新令牌轮换（OAuth 2.1 风格，与 suoke_club 对齐）。

    流程：
    1. 验签 refresh 令牌（要求 footer typ=rt）→ 取 jti
    2. 查服务端会话行：
       - 不存在 → 401 刷新令牌不可用
       - revoked → 重放 → 撤销整族 → 401
       - used_at 已设：grace 窗口内 → 返回轮换后的令牌（网络抖动重试）；超窗 → 重放 → 撤族
       - 首次使用 → 同族续签新对 → 200
    """
    try:
        claims = verify_refresh_token(data.refresh_token)
    except TokenExpiredError as e:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(e))
    except TokenInvalidError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"刷新令牌无效：{e}",
        )

    jti = claims.get("jti")
    user_id = claims.get("sub")
    if not jti or not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="刷新令牌格式无效")

    rec = await refresh_token_store.get_refresh_token(db, jti)
    if rec is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="刷新令牌不可用")

    if rec.revoked:
        await refresh_token_store.revoke_refresh_token_family(db, rec.family_id)
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="检测到刷新令牌重放，已撤销整个令牌族",
        )

    db_user = await db.get(User, user_id)
    if db_user is None or not db_user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="账户不存在或已禁用")

    if rec.used_at is not None:
        now = datetime.now(timezone.utc)
        used_at = rec.used_at if rec.used_at.tzinfo else rec.used_at.replace(tzinfo=timezone.utc)
        if (now - used_at).total_seconds() <= settings.paseto_refresh_grace_seconds:
            # grace 窗口内：网络抖动重试，返回轮换后的 RT 原文 + 新签 AT，不撤销族
            next_rec = (
                await refresh_token_store.get_refresh_token(db, rec.rotated_to)
                if rec.rotated_to
                else None
            )
            next_token = (
                await refresh_token_store.read_refresh_token_text(db, next_rec)
                if next_rec is not None
                else None
            )
            if next_rec is not None and not next_rec.revoked and next_token:
                fresh_access = create_token(db_user.id, db_user.role)
                await db.commit()
                return TokenResponse(
                    access_token=fresh_access,
                    token_type="Bearer",
                    refresh_token=next_token,
                    expires_in=settings.paseto_token_expire_minutes * 60,
                    user=UserResponse.model_validate(db_user),
                )
            # rotated_to 缺失/已撤销 → 降级走首次使用路径
        else:
            # 超 grace 仍使用旧 RT = 重放，撤销整个族
            await refresh_token_store.revoke_refresh_token_family(db, rec.family_id)
            await db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="检测到刷新令牌重放，已撤销整个令牌族",
            )

    # 首次有效使用：同族续签新对并持久化
    pair = create_token_pair(db_user.id, db_user.role, family_id=rec.family_id)
    await refresh_token_store.mark_refresh_token_used(
        db, jti, rotated_to=pair["refresh_jti"], used_at=datetime.now(timezone.utc)
    )
    await refresh_token_store.persist_refresh_token(db, pair, db_user.id)
    await db.commit()

    return _token_response(db_user, pair)


# ═══════════════════════════════════════════
#  生态 SSO（索克生活 suoke_life → 索克家居）
# ═══════════════════════════════════════════


@router.post(
    "/ecosystem/login",
    response_model=TokenResponse,
    summary="生态 SSO 登录（索克生活）",
    description="用索克生活签发的 v4.public access 令牌换取本系统令牌对（幂等建号，仅 homeowner）。",
    responses={
        200: {"description": "登录成功"},
        401: {"description": "生态令牌无效/过期/类型不符"},
        503: {"description": "生态公钥未配置"},
    },
    tags=["认证"],
)
async def ecosystem_login(
    data: EcosystemLoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """生态 SSO：验签索克生活令牌 → 幂等映射本系统用户 → 签发本系统令牌对。

    安全红线：仅映射 homeowner 角色、无任何项目归属；升权限须走本系统自身认证。
    """
    from app.auth.ecosystem import (
        EcosystemAuthError,
        get_or_create_ecosystem_user,
        verify_life_token,
    )
    from app.services.secret_manager import secret_manager

    public_paserk = await secret_manager.get_ecosystem_public_paserk()
    try:
        norm = verify_life_token(data.ecosystem_token, public_paserk)
    except EcosystemAuthError as e:
        raise HTTPException(status_code=e.http, detail=e.message)

    user = await get_or_create_ecosystem_user(db, norm)
    pair = await _issue_and_persist(db, user)

    await log_audit_event(
        db=db,
        user_id=user.id,
        action="ECOSYSTEM_LOGIN",
        resource_type="user",
        resource_id=user.id,
        details={"role": user.role, "source": "suoke-life", "iss": norm.get("iss", "")},
        request_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()

    return _token_response(user, pair)


# ═══════════════════════════════════════════
#  运营商一键登录（阿里云号码认证）
# ═══════════════════════════════════════════


async def _issue_token_for_phone(
    db: AsyncSession,
    request: Request,
    phone: str,
    channel: str,
) -> TokenResponse:
    """按手机号查找/创建用户，签发 PASETO Token 并写审计日志。"""
    user = await get_or_create_phone_user(db, phone)
    pair = await _issue_and_persist(db, user)

    await log_audit_event(
        db=db,
        user_id=user.id,
        action="ONECLICK_LOGIN",
        resource_type="user",
        resource_id=user.id,
        details={"role": user.role, "channel": channel, "phone_suffix": user.phone[-4:]},
        request_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()

    return _token_response(user, pair)


@router.post("/oneclick/login", response_model=TokenResponse)
async def oneclick_login(
    data: OneClickLoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """App 一键登录：用阿里云号码认证 SDK 的 access_token 换取本机手机号并登录。"""
    if not settings.phone_oneclick_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="一键登录功能已关闭")
    try:
        phone = await phone_number_auth_service.get_mobile(data.access_token)
    except phone_number_auth_service.PhoneAuthError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))
    return await _issue_token_for_phone(db, request, phone, channel="app")


@router.post("/oneclick/h5/auth-token")
async def oneclick_h5_auth_token():
    """H5 一键登录鉴权：返回 accessToken + jwtToken 供前端 JS SDK 拉起授权页。"""
    if not settings.phone_oneclick_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="一键登录功能已关闭")
    if not settings.aliyun_phone_auth_scene_code:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="H5 一键登录未配置认证方案")
    try:
        return await phone_number_auth_service.get_auth_token(
            settings.aliyun_phone_auth_scene_code,
            settings.aliyun_phone_auth_page_url,
            settings.aliyun_phone_auth_origin,
        )
    except phone_number_auth_service.PhoneAuthError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.post("/oneclick/h5/login", response_model=TokenResponse)
async def oneclick_h5_login(
    data: H5OneClickLoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """H5 一键登录：用 H5 JS SDK 的 sp_token 换取手机号并登录。"""
    if not settings.phone_oneclick_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="一键登录功能已关闭")
    try:
        phone = await phone_number_auth_service.get_phone_with_token(data.sp_token)
    except phone_number_auth_service.PhoneAuthError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))
    return await _issue_token_for_phone(db, request, phone, channel="h5")


# ═══════════════════════════════════════════
#  微信开放平台「网站应用」扫码登录（OAuth2 授权码）
# ═══════════════════════════════════════════


def _is_https(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


@router.get("/wechat/authorize-url")
async def wechat_authorize_url(request: Request, response: Response):
    """生成微信扫码授权链接，并把 state 绑定到本浏览器的 HttpOnly cookie（防登录 CSRF）。"""
    if not settings.wechat_oauth_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="微信登录功能已关闭")
    if not settings.wechat_app_id or not settings.wechat_redirect_uri:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="微信登录未配置 APPID/回调地址")
    state = wechat_oauth_service.create_oauth_state()
    secure = _is_https(request)
    response.set_cookie(
        wechat_oauth_service.state_cookie_name(secure),
        state,
        max_age=settings.wechat_state_expire_seconds,
        path="/",
        secure=secure,
        httponly=True,
        samesite="lax",
    )
    return {"url": wechat_oauth_service.build_authorize_url(state), "state": state}


@router.post("/wechat/login", response_model=TokenResponse)
async def wechat_login(
    data: WeChatLoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """微信扫码回调登录：校验并核销 state → code 换 openid → 建号/复用 → 签发 PASETO。

    state 必须与发起扫码时下发给本浏览器的 cookie 一致且未被使用过，否则不去微信换 code。
    账号策略：openid 首登自动注册（role=homeowner、无手机号无密码），后续可
    走 /wechat/bind-phone 绑定手机号；昵称/头像仅首登写入（best-effort）。
    """
    if not settings.wechat_oauth_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="微信登录功能已关闭")
    secure = _is_https(request)
    cookie_name = wechat_oauth_service.state_cookie_name(secure)
    if not await wechat_oauth_service.consume_oauth_state(db, data.state, request.cookies.get(cookie_name)):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="登录状态(state)校验失败或已过期，请重新扫码")
    response.delete_cookie(cookie_name, path="/", secure=secure, httponly=True, samesite="lax")

    try:
        token_info = await wechat_oauth_service.exchange_code(data.code)
    except wechat_oauth_service.WeChatOAuthError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))

    openid = token_info.get("openid")
    if not openid:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="微信未返回 openid，登录失败")

    unionid = token_info.get("unionid") or None
    access_token = token_info.get("access_token") or ""
    profile: dict = {}
    if access_token:
        profile = await wechat_oauth_service.fetch_userinfo(access_token, openid)  # best-effort
    nickname = wechat_oauth_service.sanitize_nickname(profile.get("nickname", ""))
    avatar_url = profile.get("headimgurl") or None

    user = await get_or_create_wechat_user(db, openid, unionid, nickname, avatar_url)
    pair = await _issue_and_persist(db, user)

    await log_audit_event(
        db=db,
        user_id=user.id,
        action="WECHAT_LOGIN",
        resource_type="user",
        resource_id=user.id,
        details={"role": user.role, "channel": "wechat", "bound_phone": user.phone is not None},
        request_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()

    return _token_response(user, pair)


@router.post("/wechat/bind-phone", response_model=UserResponse)
async def wechat_bind_phone(
    data: WeChatBindPhoneRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """微信账号绑定手机号：复用运营商 H5 一键登录 sp_token 链路验真（无需短信验证码基建）。"""
    if not settings.wechat_oauth_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="微信登录功能已关闭")
    # 预检以 DB 真实状态为准（current_user 可能为缓存 detached 对象）
    db_user = await db.get(User, current_user.id)
    if db_user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户不存在")
    if db_user.phone:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="当前账号已绑定手机号")
    try:
        phone = await phone_number_auth_service.get_phone_with_token(data.sp_token)
    except phone_number_auth_service.PhoneAuthError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))
    try:
        current_user = await bind_phone_to_user(db, db_user, phone)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return UserResponse.model_validate(current_user)


# ═══════════════════════════════════════════
#  WebAuthn / Passkey 注册
# ═══════════════════════════════════════════


@router.post("/webauthn/register/begin")
async def webauthn_register_start(
    body: WebAuthnRegisterBeginRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """生成 Passkey 注册挑战。返回 PublicKeyCredentialCreationOptions JSON。"""
    if not settings.webauthn_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="WebAuthn 功能已关闭")
    return await webauthn_register_begin(db, current_user, body.device_name)


@router.post("/webauthn/register/complete", response_model=WebAuthnRegisterCompleteResponse)
async def webauthn_register_finish(
    body: WebAuthnRegisterCompleteRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """完成 Passkey 注册。

    客户端调用 `navigator.credentials.create()` 后将完整的 credential JSON 提交至此端点。
    服务端验证 attestation，存储公钥和凭证 ID。
    """
    if not settings.webauthn_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="WebAuthn 功能已关闭")
    try:
        credential = await webauthn_register_complete(
            db,
            credential_json=body.credential,
            current_user=current_user,
            device_name=body.device_name,
            transports=body.transports,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    # 审计日志：记录 Passkey 注册事件
    await log_audit_event(
        db=db,
        user_id=current_user.id,
        action="PASSKEY_REGISTER",
        resource_type="webauthn_credential",
        resource_id=credential.id,
        details={
            "credential_id": credential.credential_id,
            "device_name": body.device_name or "未知设备",
            "credential_type": credential.credential_type,
        },
        request_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()

    return WebAuthnRegisterCompleteResponse(
        credential_id=credential.credential_id,
    )


# ═══════════════════════════════════════════
#  WebAuthn / Passkey 登录
# ═══════════════════════════════════════════


@router.post("/webauthn/login/begin")
async def webauthn_login_start(
    body: WebAuthnLoginBeginRequest,
    db: AsyncSession = Depends(get_db),
):
    """生成 Passkey 登录挑战。返回 PublicKeyCredentialRequestOptions JSON。"""
    if not settings.webauthn_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="WebAuthn 功能已关闭")
    return await webauthn_login_begin(db, phone=body.phone)


@router.post("/webauthn/login/complete", response_model=WebAuthnLoginCompleteResponse)
async def webauthn_login_finish(
    body: WebAuthnLoginCompleteRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """完成 Passkey 登录。

    客户端调用 `navigator.credentials.get()` 后将完整的 credential JSON 提交至此端点。
    服务端验证 assertion 签名后返回 PASETO Token。
    """
    if not settings.webauthn_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="WebAuthn 功能已关闭")
    try:
        user, credential = await webauthn_login_complete(
            db,
            credential_json=body.credential,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(e))

    pair = await _issue_and_persist(db, user)

    # 审计日志：记录 Passkey 登录事件
    await log_audit_event(
        db=db,
        user_id=user.id,
        action="PASSKEY_LOGIN",
        resource_type="user",
        resource_id=user.id,
        details={
            "role": user.role,
            "credential_id": credential.credential_id,
            "device_name": credential.device_name or "未知设备",
        },
        request_ip=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    await db.commit()

    return WebAuthnLoginCompleteResponse(
        access_token=pair["access_token"],
        token_type=pair["token_type"],
        refresh_token=pair["refresh_token"],
        expires_in=pair["expires_in"],
        user=UserResponse.model_validate(user).model_dump(),
    )


# ═══════════════════════════════════════════
#  凭证管理
# ═══════════════════════════════════════════


@router.get("/webauthn/credentials", response_model=list[WebAuthnCredentialResponse])
async def list_credentials(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """列出当前用户的所有 Passkey 凭证（用于管理多设备）。"""
    if not settings.webauthn_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="WebAuthn 功能已关闭")
    result = await db.execute(
        select(WebAuthnCredential)
        .where(WebAuthnCredential.user_id == current_user.id)
        .order_by(WebAuthnCredential.created_at.desc())
    )
    credentials = result.scalars().all()
    return [WebAuthnCredentialResponse.model_validate(c) for c in credentials]


@router.delete("/webauthn/credentials/{credential_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_credential(
    credential_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """删除（吊销）指定的 Passkey 凭证。

    凭证将被标记为 inactive（软删除），不会影响其他设备的 Passkey。
    """
    if not settings.webauthn_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="WebAuthn 功能已关闭")
    result = await db.execute(
        select(WebAuthnCredential).where(
            WebAuthnCredential.id == credential_id,
            WebAuthnCredential.user_id == current_user.id,
        )
    )
    credential = result.scalar_one_or_none()
    if not credential:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="未找到该凭证",
        )
    credential.is_active = False
    await db.commit()

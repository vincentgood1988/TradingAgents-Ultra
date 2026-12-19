"""运营端登录链路：图形验证码出图、口令 + 动态码登录、首登改密与 TOTP 绑定。

失败口径分三层：验证码（不计数）、凭据（计数并按阈值锁定）、锁定态（明确告知剩余时间）。
被锁定时回「账号已锁定，请 15 分钟后再试」，不回「账号或密码不正确」，避免用户反复试错。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from admin import accounts as accounts_store
from admin import profile_store
from admin import session_version
from admin import settings as settings_module
from admin import store
from admin.accounts import AdminAccount
from admin.billing_store import InvalidPayload
from admin.security import captcha as captcha_tool
from admin.security import totp as totp_tool
from api.admin.deps import require_admin
from api.services import auth_service

router = APIRouter(tags=["admin-auth"])

CAPTCHA_COOKIE = "ta_admin_cap"

BAD_CREDENTIAL_MESSAGE = "账号或密码不正确，请核对后重试"
TOTP_REQUIRED_MESSAGE = "动态码不正确，请重新输入"
LOCKED_MESSAGE = f"账号已锁定，请 {accounts_store.LOCK_MINUTES} 分钟后再试"
CAPTCHA_WRONG_MESSAGE = "验证码不正确，请重新输入"
CAPTCHA_STALE_MESSAGE = "验证码已失效，请点击刷新后重试"
CAPTCHA_REUSED_MESSAGE = "验证码已使用，请点击刷新后重试"

#: 该账号需要动态码时随 401 一起回的响应头：登录页据此亮出 6 位输入框，不必靠文案猜。
TOTP_REQUIRED_HEADER = "X-TA-Totp"
TOTP_REQUIRED_FLAG = "required"

#: 运营端二次验证的全局强制开关（单层全局 boolean，落 ``fusion_config`` 覆盖层，出厂 True）。
#: 关掉后运营端登录不再要求动态码，已绑定的账号也跳过；用户端鉴权路径不读这个键。
TOTP_REQUIRED_SWITCH = "FUSION_ADMIN_TOTP_REQUIRED"

DISABLE_MISSING_CREDENTIAL = "关闭动态验证器需要二次校验：请输入当前密码或 6 位动态码"
DISABLE_WRONG_CREDENTIAL = "二次校验未通过：当前密码或动态码不正确"
DISABLE_NOT_ENABLED = "动态验证器当前未启用，无需关闭"
TOTP_DISABLED_MESSAGE = "动态验证器已关闭，登录恢复为验证码 + 密码"


class LoginRequest(BaseModel):
    email: str = Field(..., description="运营账号邮箱")
    password: str = Field(..., description="登录口令")
    captcha: str = Field("", description="图形验证码")
    totp: Optional[str] = Field(None, description="动态口令，未绑定时可省略")


class PasswordChangeRequest(BaseModel):
    current_password: Optional[str] = Field(None, description="当前口令；首登改密可不填")
    new_password: str = Field(..., description="新口令")


class TotpBindRequest(BaseModel):
    secret: Optional[str] = Field(None, description="种子；为空表示申请一个新种子")
    code: Optional[str] = Field(None, description="6 位动态码；带上才真正启用")


class TotpDisableRequest(BaseModel):
    password: Optional[str] = Field(None, description="当前口令")
    code: Optional[str] = Field(None, description="6 位动态码；与口令二选一，两项都填则都要对")


def _client_ip(request: Request) -> Optional[str]:
    from api.main import _get_real_ip

    return _get_real_ip(request)


def _user_agent(request: Request) -> Optional[str]:
    return request.headers.get("user-agent")


def _is_expired(raw: Optional[str]) -> bool:
    if not raw:
        return True
    try:
        stamp = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return True
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp <= datetime.now(timezone.utc)


def consume_captcha(captcha_id: str, answer: str) -> Optional[str]:
    """校验并立刻置用；返回错误文案（``None`` 表示通过）。任何校验尝试都算一次消费。"""
    if not captcha_id:
        return CAPTCHA_STALE_MESSAGE
    row = store.get_captcha(captcha_id)
    if not row:
        return CAPTCHA_STALE_MESSAGE
    if int(row.get("used") or 0) == 1:
        return CAPTCHA_REUSED_MESSAGE
    if _is_expired(row.get("expires_at")):
        store.mark_captcha_used(captcha_id)
        return CAPTCHA_STALE_MESSAGE
    matched = captcha_tool.verify_answer(captcha_id, answer, str(row.get("answer") or ""))
    store.mark_captcha_used(captcha_id)
    return None if matched else CAPTCHA_WRONG_MESSAGE


@router.get("/login/captcha")
def login_captcha(request: Request) -> Response:
    """出图并下发一次性凭据 Cookie；答案只以加盐哈希入库。"""
    source = _client_ip(request) or "unknown"
    if not captcha_tool.throttle_ok(source):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="请求过于频繁，请稍后再试")

    captcha_id = captcha_tool.new_id()
    answer = captcha_tool.new_answer()
    expires_at = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() + captcha_tool.TTL_SEC, tz=timezone.utc
    ).isoformat()
    store.create_captcha(captcha_id, captcha_tool.hash_answer(captcha_id, answer), expires_at)
    image = captcha_tool.render_png(answer)

    response = Response(content=image, media_type="image/png")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.set_cookie(
        CAPTCHA_COOKIE,
        captcha_id,
        max_age=captcha_tool.TTL_SEC,
        path=f"/{settings_module.admin_path()}/api/login",
        httponly=True,
        samesite="strict",
    )
    return response


@router.post("/login")
def login(payload: LoginRequest, request: Request) -> Dict[str, Any]:
    email = auth_service.normalize_email(payload.email)
    ip = _client_ip(request)
    ua = _user_agent(request)

    code = (payload.totp or "").strip()
    account = accounts_store.load(email)
    # 第二步的动态码本身就是一次凭证：账号确实启用二次验证时，带非空 totp 的请求免图形验证码。
    # 未启用二验的账号即便塞了 totp 也照旧验验证码 —— 否则随便填一串就能绕过防爆破。
    totp_stage = bool(code) and account is not None and account.totp_enabled and totp_required_by_policy()

    if not totp_stage:
        captcha_error = consume_captcha(request.cookies.get(CAPTCHA_COOKIE, ""), payload.captcha)
        if captcha_error:
            store.write_login_log(email, "fail", "captcha", ip=ip, ua=ua)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=captcha_error)

    if account is not None and accounts_store.lock_seconds_left(account) > 0:
        store.write_login_log(email, "fail", accounts_store.REASON_LOCKED, ip=ip, ua=ua)
        raise HTTPException(status_code=status.HTTP_423_LOCKED, detail=LOCKED_MESSAGE)

    if account is None or email != account.email or not accounts_store.verify_password(
        payload.password, email=account.email
    ):
        _record_failure(email, ip, ua)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=BAD_CREDENTIAL_MESSAGE)

    if account.totp_enabled and totp_required_by_policy():
        if not code:
            # 阶段一：验证码与口令都已通过，这次只是没带动态码 —— 报「需要二次验证」，不验码也不记失败。
            # 空码不构成一次猜测：照旧记失败会让正常输一次口令的人凭空撞锁（5 次就锁 15 分钟）。
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=TOTP_REQUIRED_MESSAGE,
                headers={TOTP_REQUIRED_HEADER: TOTP_REQUIRED_FLAG},
            )
        # 阶段二：带了非空动态码才算一次验证，验不过才计一次失败。
        secret = accounts_store.totp_secret(email=account.email)
        if not secret or not totp_tool.verify(secret, code):
            _record_failure(email, ip, ua, reason="totp")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=TOTP_REQUIRED_MESSAGE,
                headers={TOTP_REQUIRED_HEADER: TOTP_REQUIRED_FLAG},
            )

    accounts_store.reset_failures(email=account.email)
    hours = settings_module.session_hours()
    token = auth_service.create_admin_token(
        account.email, account.email, hours, token_version=session_version.current(account.email)
    )
    store.write_login_log(email, "success", "", ip=ip, ua=ua)
    refreshed = accounts_store.load(account.email) or account
    return {
        "token": token,
        "token_type": "bearer",
        "expires_in": hours * 3600,
        "admin_path": settings_module.admin_path(),
        "account": refreshed.as_public(),
    }


def totp_required_by_policy() -> bool:
    """运营端登录是否强制二次验证：读全局单层开关，未落库时用声明的出厂值（True）。

    取值只走配置中心那一份声明（类型与出厂值登记在 ``fusion/config/registry.py``，
    运营端在这里读），不在本文件另写一份默认值——两处默认值早晚会分叉。
    """
    from admin import sysconfig

    return bool(sysconfig.nonsecret_value(TOTP_REQUIRED_SWITCH))


def _record_failure(email: str, ip: Optional[str], ua: Optional[str], reason: str = accounts_store.REASON_BAD_CREDENTIAL) -> None:
    """累计一次失败；跨过阈值时额外留一条「已锁定」记录，便于运营端排查。"""
    count, locked_until = accounts_store.register_failure(email=email)
    store.write_login_log(email, "fail", reason, ip=ip, ua=ua)
    if count >= accounts_store.MAX_FAILURES and locked_until:
        store.write_login_log(email, "fail", accounts_store.REASON_LOCKED, ip=ip, ua=ua)


@router.post("/logout")
def logout(request: Request, account: AdminAccount = Depends(require_admin)) -> Dict[str, Any]:
    store.write_audit(account.email, "admin.logout", target=account.email, ip=_client_ip(request))
    return {"ok": True}


@router.get("/me")
def me(account: AdminAccount = Depends(require_admin)) -> Dict[str, Any]:
    payload = account.as_public()
    payload["admin_path"] = settings_module.admin_path()
    payload["session_hours"] = settings_module.session_hours()
    payload["lock_seconds_left"] = accounts_store.lock_seconds_left(account)
    # 全局二次验证开关跟着账号状态一起下发：首登引导页据此决定「绑定验证器」这一步算不算完成。
    payload["totp_required"] = totp_required_by_policy()
    return payload


@router.post("/password")
def change_password(
    payload: PasswordChangeRequest,
    request: Request,
    account: AdminAccount = Depends(require_admin),
) -> Dict[str, Any]:
    """首登改密与个人中心共用同一套校验；改完递增会话版本并换发新令牌。"""
    try:
        result = profile_store.change_password(
            account,
            payload.current_password,
            payload.new_password,
            allow_empty_current=account.must_change_password,
        )
    except InvalidPayload as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    store.write_audit(
        account.email,
        "admin.password.change",
        target=account.email,
        before={"must_change_password": account.must_change_password},
        after={"must_change_password": False, "token_version": result["token_version"]},
        ip=_client_ip(request),
    )
    hours = settings_module.session_hours()
    return {
        "ok": True,
        "must_change_password": False,
        "token_version": result["token_version"],
        "token": auth_service.create_admin_token(
            account.email, account.email, hours, token_version=result["token_version"]
        ),
        "expires_in": hours * 3600,
    }


@router.post("/totp/bind")
def bind_totp(
    payload: TotpBindRequest,
    request: Request,
    account: AdminAccount = Depends(require_admin),
) -> Dict[str, Any]:
    """不带动态码时申请/刷新种子，带动态码时校验并启用。"""
    if not payload.code:
        secret = totp_tool.generate_secret()
        accounts_store.set_totp_secret(secret, enabled=False, actor=account.email, email=account.email)
        return {
            "secret": secret,
            "display_secret": totp_tool.display_secret(secret),
            "otpauth_uri": totp_tool.provisioning_uri(secret, account.email),
            "totp_enabled": False,
            "period": totp_tool.STEP_SEC,
        }

    secret = totp_tool.normalize_secret(
        payload.secret or accounts_store.totp_secret(email=account.email) or ""
    )
    if not totp_tool.is_valid_secret(secret):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="动态验证器种子无效，请刷新二维码后重新扫描")
    if not totp_tool.verify(secret, payload.code):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=TOTP_REQUIRED_MESSAGE)

    accounts_store.set_totp_secret(secret, enabled=True, actor=account.email, email=account.email)
    store.write_audit(
        account.email,
        "admin.totp.bind",
        target=account.email,
        after={"totp_enabled": True},
        ip=_client_ip(request),
    )
    return {"ok": True, "totp_enabled": True}


@router.post("/totp/disable")
def disable_totp(
    payload: TotpDisableRequest,
    request: Request,
    account: AdminAccount = Depends(require_admin),
) -> Dict[str, Any]:
    """关闭自己的动态验证器：二次校验通过后置未启用并清掉种子，写一条审计。

    二次校验接受「当前密码」或「当前动态码」，二选一：密码是最低频失效的那一项
    （换手机、丢验证器时仍能自救），动态码则是更强的在场证据；两项都填时必须都对。
    猜错与登录失败记在同一处：同一份失败计数、同一个阈值、同一段锁定时间。持令牌的人
    如果能无限次猜，第二因素就等于没有；锁定期间一律 423，连正确凭证也不放行。
    """
    if not account.totp_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=DISABLE_NOT_ENABLED)

    ip = _client_ip(request)
    ua = _user_agent(request)
    if accounts_store.lock_seconds_left(accounts_store.load(account.email)) > 0:
        store.write_login_log(account.email, "fail", accounts_store.REASON_LOCKED, ip=ip, ua=ua)
        raise HTTPException(status_code=status.HTTP_423_LOCKED, detail=LOCKED_MESSAGE)

    password = (payload.password or "").strip()
    code = (payload.code or "").strip()
    if not password and not code:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=DISABLE_MISSING_CREDENTIAL)

    wrong = False
    if password and not profile_store.verify_current(account.email, password):
        wrong = True
    if code:
        secret = accounts_store.totp_secret(email=account.email)
        if not secret or not totp_tool.verify(secret, code):
            wrong = True
    if wrong:
        _record_failure(account.email, ip, ua, reason=accounts_store.REASON_TOTP_DISABLE)
        if accounts_store.lock_seconds_left(accounts_store.load(account.email)) > 0:
            raise HTTPException(status_code=status.HTTP_423_LOCKED, detail=LOCKED_MESSAGE)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=DISABLE_WRONG_CREDENTIAL)

    accounts_store.reset_failures(email=account.email)
    accounts_store.clear_totp_secret(actor=account.email, email=account.email)
    store.write_audit(
        account.email,
        "admin.totp.disable",
        target=account.email,
        before={"totp_enabled": True},
        after={"totp_enabled": False, "secret_cleared": True},
        ip=_client_ip(request),
    )
    return {"ok": True, "message": TOTP_DISABLED_MESSAGE, "totp_enabled": False}


__all__ = [
    "BAD_CREDENTIAL_MESSAGE",
    "CAPTCHA_COOKIE",
    "CAPTCHA_REUSED_MESSAGE",
    "CAPTCHA_STALE_MESSAGE",
    "CAPTCHA_WRONG_MESSAGE",
    "DISABLE_MISSING_CREDENTIAL",
    "DISABLE_NOT_ENABLED",
    "DISABLE_WRONG_CREDENTIAL",
    "LOCKED_MESSAGE",
    "TOTP_DISABLED_MESSAGE",
    "TOTP_REQUIRED_FLAG",
    "TOTP_REQUIRED_HEADER",
    "TOTP_REQUIRED_MESSAGE",
    "TOTP_REQUIRED_SWITCH",
    "TotpDisableRequest",
    "consume_captcha",
    "router",
]

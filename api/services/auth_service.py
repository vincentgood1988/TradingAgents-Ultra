from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import smtplib
import threading
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any, Dict, Mapping, Optional
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
import jwt
from jwt.exceptions import PyJWTError as JWTError
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.database import EmailVerificationCodeDB, UserDB, UserLLMConfigDB


ALGORITHM = "HS256"
logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


_DEFAULT_SECRET = "TradingAgents-dev-secret"

#: 生产语义取值：``ENV`` 或 ``APP_ENV`` 任一命中即按生产处理。
_PRODUCTION_ENV_VALUES = {"prod", "production"}


def is_production() -> bool:
    """当前进程是否处于生产语义：``ENV`` 与 ``APP_ENV`` 任一为 prod/production。

    验证码回显开关与主密钥启动门禁共用这一条判定，不在两处各写一套。
    """
    return any(
        (os.getenv(name) or "").strip().lower() in _PRODUCTION_ENV_VALUES
        for name in ("ENV", "APP_ENV")
    )


def dev_code_echo_enabled() -> bool:
    """是否允许把验证码回给前端：显式开关打开且非生产，缺一不可。"""
    if is_production():
        return False
    return (os.getenv("TA_DEV_ECHO_CODE") or "").strip().lower() in {"1", "true", "yes", "on"}


def secret_key_is_default() -> bool:
    """当前生效密钥是否仍是内置默认值；未设置也按默认值算。"""
    key = (os.getenv("TA_APP_SECRET_KEY") or "").strip()
    return not key or key == _DEFAULT_SECRET


def production_secret_key_problem() -> Optional[str]:
    """生产语义下主密钥不可用的原因；可用时返回 ``None``。

    缺失与「显式设成内置默认值」都算不可用：设计文档要求检测到使用默认值即拒绝启动。
    """
    if not is_production():
        return None
    key = (os.getenv("TA_APP_SECRET_KEY") or "").strip()
    if not key:
        return (
            "TA_APP_SECRET_KEY is not set; refusing to start while ENV=prod or "
            "APP_ENV=production. This variable signs JWTs and derives the key that encrypts "
            "stored credentials, so the built-in development fallback would let anyone with a "
            "copy of this source forge tokens or decrypt user data. Generate a random value with "
            "`openssl rand -base64 32` and export it as TA_APP_SECRET_KEY before starting the service."
        )
    if key == _DEFAULT_SECRET:
        return (
            "TA_APP_SECRET_KEY is still set to the built-in development default; refusing to "
            "start while ENV=prod or APP_ENV=production. Generate a random value with "
            "`openssl rand -base64 32` and export it as TA_APP_SECRET_KEY before starting the service."
        )
    return None


def _secret_key() -> str:
    return os.getenv("TA_APP_SECRET_KEY") or _DEFAULT_SECRET


def _fernet_from_key(key: str) -> Fernet:
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _fernet() -> Fernet:
    return _fernet_from_key(_secret_key())


def is_custom_secret_configured() -> bool:
    return bool(os.getenv("TA_APP_SECRET_KEY"))


def app_secret_key() -> str:
    """当前应用的签名密钥（与令牌签名同一把）。

    运营端的凭据加密与实名 HMAC 索引都从这把密钥派生，不另外引入密钥来源；
    未配置 ``TA_APP_SECRET_KEY`` 时回落到开发默认值，与令牌签名口径一致。
    """
    return _secret_key()


def encrypt_secret(value: str) -> str:
    return _fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_secret(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        return _fernet().decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        return None


def decrypt_secret_with_fallback(value: Optional[str]) -> Optional[str]:
    """Decrypt trying current key first, then default key as fallback."""
    if not value:
        return None
    # Try current key
    try:
        return _fernet().decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        pass
    # Try default key (first-time migration: no key → custom key)
    if is_custom_secret_configured():
        try:
            return _fernet_from_key(_DEFAULT_SECRET).decrypt(value.encode("utf-8")).decode("utf-8")
        except InvalidToken:
            pass
    return None


def normalize_email(email: str) -> str:
    return email.strip().lower()


def generate_login_code() -> str:
    return f"{secrets.randbelow(1000000):06d}"


def hash_code(email: str, code: str) -> str:
    return hashlib.sha256(f"{normalize_email(email)}:{code}:{_secret_key()}".encode("utf-8")).hexdigest()


#: 会话版本声明：签发时写入，鉴权时与库里的当前值比对，不一致即失效。
TOKEN_VERSION_CLAIM = "tv"


def create_access_token(
    user: UserDB,
    expires_days: int = 30,
    audience: Optional[str] = None,
    token_version: Optional[int] = None,
) -> str:
    """签发用户端令牌；``audience`` 与 ``token_version`` 缺省时不写，旧令牌照旧可用。"""
    now = _utcnow()
    payload = {
        "sub": user.id,
        "email": user.email,
        "exp": now + timedelta(days=expires_days),
        "iat": now,
    }
    if audience:
        payload["aud"] = audience
    if token_version is not None:
        payload[TOKEN_VERSION_CLAIM] = int(token_version)
    return jwt.encode(payload, _secret_key(), algorithm=ALGORITHM)


def token_version_matches(payload: dict, user: Any) -> bool:
    """令牌里的会话版本是否仍是库里那一版；令牌不带该声明时一律放行。"""
    if TOKEN_VERSION_CLAIM not in payload:
        return True
    try:
        return int(payload.get(TOKEN_VERSION_CLAIM) or 0) == int(getattr(user, "token_version", 0) or 0)
    except (TypeError, ValueError):
        return False


def decode_access_token(token: str) -> dict:
    return jwt.decode(token, _secret_key(), algorithms=[ALGORITHM])


#: 运营端令牌的受众标记；解码时必须带上，缺失即拒。
ADMIN_AUDIENCE = "admin"


def create_admin_token(
    subject: str,
    email: str,
    expires_hours: int,
    token_version: Optional[int] = None,
) -> str:
    """签发运营端令牌：带 ``aud=admin``，与用户端令牌同一把密钥、互不通用。"""
    now = _utcnow()
    payload = {
        "sub": subject,
        "email": email,
        "aud": ADMIN_AUDIENCE,
        "exp": now + timedelta(hours=max(1, int(expires_hours))),
        "iat": now,
    }
    if token_version is not None:
        payload[TOKEN_VERSION_CLAIM] = int(token_version)
    return jwt.encode(payload, _secret_key(), algorithm=ALGORITHM)


def decode_admin_token(token: str) -> dict:
    """按 ``aud`` 校验运营端令牌；无 ``aud`` 或 ``aud="user"`` 会在此抛错。"""
    return jwt.decode(token, _secret_key(), algorithms=[ALGORITHM], audience=ADMIN_AUDIENCE)


def get_user_by_email(db: Session, email: str) -> Optional[UserDB]:
    return db.query(UserDB).filter(UserDB.email == normalize_email(email)).first()


def get_user_by_id(db: Session, user_id: str) -> Optional[UserDB]:
    return db.query(UserDB).filter(UserDB.id == user_id).first()


def upsert_login_code(db: Session, email: str, purpose: str = "login") -> str:
    email = normalize_email(email)
    code = generate_login_code()
    now = _utcnow()

    db.query(EmailVerificationCodeDB).filter(
        EmailVerificationCodeDB.email == email,
        EmailVerificationCodeDB.purpose == purpose,
        EmailVerificationCodeDB.consumed_at.is_(None),
    ).update({"consumed_at": now})

    row = EmailVerificationCodeDB(
        id=str(uuid4()),
        email=email,
        code_hash=hash_code(email, code),
        purpose=purpose,
        expires_at=now + timedelta(minutes=10),
        created_at=now,
    )
    db.add(row)
    db.commit()
    return code


def _provision_new_user(db: Session, user: UserDB, invite: Optional[str]) -> None:
    """首次登录建号后的两件事：发自己的邀请码；带有效邀请码时建立推广关系。

    两步都不允许挡登录：码生成或绑定失败只记日志，用户照常拿到账号。
    绑定复用 ``invite_store.bind``；重复绑定（并发或已存在）按已绑定处理。
    """
    from admin import invite_store
    from admin.billing_store import InvalidPayload

    engine = db.get_bind()
    try:
        invite_store.ensure_code(user.id, engine=engine)
    except Exception as exc:  # noqa: BLE001 - 邀请码生成失败不该让用户登不进来
        logger.warning("[auth] 新用户邀请码生成失败：%s", type(exc).__name__)

    code = str(invite or "").strip()
    if not code:
        return
    try:
        inviter_id = invite_store.resolve_inviter(code, engine=engine)
        if not inviter_id or inviter_id == user.id:
            return
        try:
            invite_store.bind(inviter_user_id=inviter_id, invitee_user_id=user.id, engine=engine)
        except InvalidPayload:
            return
        user.inviter_user_id = inviter_id
        db.commit()
    except Exception as exc:  # noqa: BLE001 - 邀请码无效 / 绑定异常都只影响关系，不影响登录
        db.rollback()
        logger.warning("[auth] 邀请关系绑定失败：%s", type(exc).__name__)


#: 用户验证码失败锁定的口径，与管理端登录一致（admin/accounts.py: MAX_FAILURES / LOCK_MINUTES）。
LOGIN_CODE_MAX_FAILURES = 5
LOGIN_CODE_LOCK_MINUTES = 15


class LoginCodeLocked(PermissionError):
    """该 email 的验证码尝试次数达到上限：锁定窗口内即使输对也拒绝。"""


def _login_lock_until(user: Optional[UserDB]) -> Optional[datetime]:
    """``users.locked_until`` 的 ISO 串转成带时区时间；空值或坏值按未锁定处理。"""
    raw = getattr(user, "locked_until", None) if user is not None else None
    if not raw:
        return None
    try:
        stamp = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _record_login_failure(db: Session, user: UserDB) -> None:
    """把一次错码记到 ``users`` 行：库端自增，并发失败各加一格，不丢计数。

    计数与锁定截止时间都落库，调度器 / API 重启后仍然生效；按 email 定位这一行，
    不因调用方换 IP 而清零（换 IP 只影响 ``last_login_ip`` 的观测值，不影响锁定）。
    """
    now = _utcnow()
    db.execute(
        update(UserDB)
        .where(UserDB.id == user.id)
        .values(failed_login_count=UserDB.failed_login_count + 1, updated_at=now)
    )
    db.commit()
    db.refresh(user)
    if int(user.failed_login_count or 0) >= LOGIN_CODE_MAX_FAILURES:
        user.locked_until = (now + timedelta(minutes=LOGIN_CODE_LOCK_MINUTES)).isoformat()
        db.commit()


def verify_login_code(db: Session, email: str, code: str, purpose: str = "login", client_ip: Optional[str] = None,
                      invite: Optional[str] = None) -> Optional[UserDB]:
    """校验登录验证码；连续错满阈值后锁定，窗口内即使码正确也拒绝。

    失败计数落在 ``users.failed_login_count`` / ``locked_until`` 两列（库内已有列），
    不依赖进程内状态；成功校验清零。锁定按 email 判定，与管理端 5 次 / 15 分钟对齐。
    """
    email = normalize_email(email)
    now = _utcnow()
    user = get_user_by_email(db, email)

    # 锁定判定先于比对：窗口内连正确码也不放行；窗口过后计数归零，重新从 0 起算。
    locked_until = _login_lock_until(user)
    if locked_until is not None:
        if locked_until > now:
            seconds_left = max(1, int((locked_until - now).total_seconds()))
            minutes_left = max(1, (seconds_left + 59) // 60)
            raise LoginCodeLocked(f"验证码错误次数过多，请 {minutes_left} 分钟后再试")
        user.failed_login_count = 0
        user.locked_until = None
        db.commit()

    code_row = (
        db.query(EmailVerificationCodeDB)
        .filter(
            EmailVerificationCodeDB.email == email,
            EmailVerificationCodeDB.purpose == purpose,
            EmailVerificationCodeDB.consumed_at.is_(None),
        )
        .order_by(EmailVerificationCodeDB.created_at.desc())
        .first()
    )
    expires_at = _as_utc(code_row.expires_at) if code_row else None
    if not code_row or not expires_at or expires_at < now:
        if user is not None:
            _record_login_failure(db, user)
        return None
    if code_row.code_hash != hash_code(email, code):
        if user is not None:
            _record_login_failure(db, user)
        return None

    code_row.consumed_at = now
    created = user is None
    if created:
        user = UserDB(
            id=str(uuid4()),
            email=email,
            is_active=True,
            created_at=now,
            updated_at=now,
            last_login_at=now,
            last_login_ip=client_ip,
        )
        db.add(user)
    else:
        user.last_login_at = now
        user.last_login_ip = client_ip
        user.updated_at = now
        user.failed_login_count = 0
        user.locked_until = None
    try:
        db.commit()
    except IntegrityError:
        # 并发首次登录：另一个请求先建了同邮箱用户，本请求按老用户登录处理。
        # 建号与绑定只由胜出的那一次完成，这里不重复绑定、也不返回 500。
        db.rollback()
        user = get_user_by_email(db, email)
        if user is None:
            raise
        created = False
        user.last_login_at = now
        user.last_login_ip = client_ip
        user.updated_at = now
        user.failed_login_count = 0
        user.locked_until = None
        db.commit()
    db.refresh(user)
    if created:
        _provision_new_user(db, user, invite)
    return user


def _mask_email(email: str) -> str:
    """日志里只留收件人域名与一个首字母：明文邮箱不落日志，6 位码更不落。"""
    local, _, domain = normalize_email(email).partition("@")
    if not domain:
        return "***"
    return f"{local[:1] or '*'}***@{domain}"


def send_login_code(email: str, code: str) -> Optional[str]:
    """发一封登录验证码；是否把码回给调用方由显式开关与生产语义共同决定。

    SMTP 六项一律走 ``admin.sysconfig.smtp_value``：运营端配置中心落库的值优先，
    库内密文读不到即未配置。此前这里直读 ``os.getenv``，页面存进去的值永远进不来。
    明文码不进日志/控制台：取不到出口或发送失败时，只在
    ``TA_DEV_ECHO_CODE=1`` 且非生产时把码作为返回值交给前端。
    """
    from admin.sysconfig import smtp_value

    smtp_host = smtp_value("host").strip()
    if not smtp_host:
        print(f"[auth] login code for {_mask_email(email)} generated; SMTP not configured")
        return code if dev_code_echo_enabled() else None

    smtp_port = int(smtp_value("port") or "587")
    smtp_user = smtp_value("user").strip()
    smtp_password = smtp_value("password").strip()
    smtp_from = smtp_value("sender", smtp_user or "noreply@example.com").strip()

    # 兼容旧版的逻辑
    smtp_starttls_str = smtp_value("starttls", "1").strip().lower()
    smtp_starttls = smtp_starttls_str not in ("0", "false", "off", "no")

    smtp_ssl_tls_str = smtp_value("ssl", "0").strip().lower()
    smtp_ssl_tls = smtp_ssl_tls_str in ("1", "true", "on", "yes")

    msg = EmailMessage()
    msg["Subject"] = "天枢·智研 登录验证码"
    msg["From"] = smtp_from
    msg["To"] = email
    msg.set_content(f"你的登录验证码是：{code}\n\n 十分钟内有效。")

    try:
        print(f"[auth] connecting to {smtp_host}:{smtp_port} (SSL: {smtp_ssl_tls}, STARTTLS: {smtp_starttls})")
        smtp_cls = smtplib.SMTP_SSL if smtp_ssl_tls else smtplib.SMTP
        with smtp_cls(smtp_host, smtp_port, timeout=20) as server:
            if smtp_starttls and not smtp_ssl_tls:
                server.starttls()
            if smtp_user:
                server.login(smtp_user, smtp_password)
            server.send_message(msg)
        return None
    except Exception as e:  # noqa: BLE001 - 发送失败按渠道回落，异常类型进日志、明文码不进
        print(f"[auth] failed to send email via {smtp_host}: {type(e).__name__}")
        print(f"[auth] falling back to console log for {_mask_email(email)} (code withheld)")
        return code if dev_code_echo_enabled() else None


#: LLM Key 指纹的派生命名空间：同一把应用密钥为不同用途派生不同摘要键。
LLM_KEY_NAMESPACE = "llm-key"

#: 上游 401/402 类报错的识别式：与 ``api/main.py`` 的错误翻译同一批关键词，
#: 但这里只做「是不是 Key 失效」的判定，不改写任何给用户的文案。
_LLM_KEY_FAILURE_PATTERN = re.compile(
    r"(\b40[12]\b|invalid.?authentication|authenticationerror|insufficient balance"
    r"|authorization failed|invalid.?api.?key)",
    re.IGNORECASE,
)


def llm_key_fingerprint(api_key: str) -> str:
    """LLM Key 的不可逆指纹：告警去重用，明文不落库、不进日志。"""
    text = str(api_key or "").strip()
    if not text:
        return ""
    material = f"{LLM_KEY_NAMESPACE}|{app_secret_key()}".encode("utf-8")
    return hmac.new(
        hashlib.sha256(material).digest(), text.encode("utf-8"), hashlib.sha256
    ).hexdigest()[:16]


def is_llm_key_failure(detail: str) -> bool:
    """上游报错是否属于 401/402 这类 Key 失效；网络与限流等其它错误不算。"""
    return bool(_LLM_KEY_FAILURE_PATTERN.search(str(detail or "")))


#: 用户级「自配 Key 失效」通知的 24 小时去重窗口（条9：同一 token 24 小时内只发一次）。
LLM_KEY_NOTICE_DEDUPE_SEC = 86400.0
#: ``send_user_message`` 按设计不发的两种原因：没地址 / 邮件未启用。24h 内再失败也一样
#: 发不出去，记窗口压住重复尝试；其它 ``dropped`` 是真实投递异常，要允许下次重试。
LLM_NOTICE_QUIET_REASONS = ("email_disabled", "no_address")
#: 真实投递失败后的重试退避：失败不写 24h 窗口，但同一 Key 15 分钟内不重复起线程。
LLM_KEY_NOTICE_RETRY_SEC = 900.0
_llm_key_notice_lock = threading.Lock()
#: 发送成功后的 24h 窗口；只有 ``send_user_message`` 报告 sent 才写入。
_llm_key_notice_sent: Dict[str, datetime] = {}
#: 真实投递失败后的下次可尝试时间。
_llm_key_notice_retry_at: Dict[str, datetime] = {}
#: 正在发送的键：防止同一 Key 的并发失败各起一个线程同时发。
_llm_key_notice_inflight: set[str] = set()


def reset_llm_key_notice_state() -> None:
    """清空用户级 Key 失效通知的去重记录；供测试在用例之间复位。"""
    with _llm_key_notice_lock:
        _llm_key_notice_sent.clear()
        _llm_key_notice_retry_at.clear()
        _llm_key_notice_inflight.clear()


def _claim_llm_key_notice(user_id: str, fingerprint: str, moment: datetime) -> Optional[str]:
    """同一用户同一 Key 指纹：可以尝试时返回去重键，24h 内已发或正在发时返回 ``None``。

    只有发送成功才写入 24h 窗口（见 :func:`_finish_llm_key_notice`）；发送失败或按规则
    丢弃会释放「在途」标记，下一次校验失败还能重试，不会出现「记了已发但用户没收到」。
    持锁时顺手清掉已过窗口的条目：Key 指纹由用户自填的 Key 派生，可以反复换非法 Key。
    """
    key = f"{user_id}:{fingerprint}"
    with _llm_key_notice_lock:
        expired = [
            item
            for item, at in _llm_key_notice_sent.items()
            if (moment - at).total_seconds() >= LLM_KEY_NOTICE_DEDUPE_SEC
        ]
        for item in expired:
            _llm_key_notice_sent.pop(item, None)
        for item, at in list(_llm_key_notice_retry_at.items()):
            if (moment - at).total_seconds() >= LLM_KEY_NOTICE_RETRY_SEC:
                _llm_key_notice_retry_at.pop(item, None)
        previous = _llm_key_notice_sent.get(key)
        if previous is not None and (moment - previous).total_seconds() < LLM_KEY_NOTICE_DEDUPE_SEC:
            return None
        retry_at = _llm_key_notice_retry_at.get(key)
        if retry_at is not None and (moment - retry_at).total_seconds() < LLM_KEY_NOTICE_RETRY_SEC:
            return None
        if key in _llm_key_notice_inflight:
            return None
        _llm_key_notice_inflight.add(key)
        return key


def _llm_notice_rests_window(result: Any) -> bool:
    """这次结果是否应压住 24h：发送成功，或按设计根本不发（没地址 / 邮件未启用）。"""
    if not isinstance(result, Mapping):
        return False
    if result.get("sent"):
        return True
    return bool(result.get("dropped")) and str(result.get("reason") or "") in LLM_NOTICE_QUIET_REASONS


def _finish_llm_key_notice(key: str, record_window: bool, moment: datetime) -> None:
    """一次发送尝试结束：释放在途标记；成功/按设计不发写 24h 窗口，真实失败写 15 分钟退避。"""
    with _llm_key_notice_lock:
        _llm_key_notice_inflight.discard(key)
        if record_window:
            _llm_key_notice_retry_at.pop(key, None)
            _llm_key_notice_sent[key] = moment
        else:
            _llm_key_notice_retry_at[key] = moment


def _notify_llm_key_invalid(key: str, user_id: str, title: str, body: str) -> None:
    """用户级 Key 失效提醒：后台线程发一条，不阻塞校验/保存请求，失败只留日志。"""
    def _run() -> None:
        record_window = False
        try:
            from api.fusion.notifications import send_user_message

            result = asyncio.run(send_user_message(user_id, title, body, "llm_key_invalid"))
            record_window = _llm_notice_rests_window(result)
        except Exception as exc:  # noqa: BLE001 - 通知失败不影响校验接口原本要返回的错误
            logger.warning("Key 失效用户通知发送失败 user=%s：%s: %s", user_id, type(exc).__name__, exc)
        finally:
            _finish_llm_key_notice(key, record_window, datetime.now(timezone.utc))

    try:
        threading.Thread(target=_run, daemon=True, name="user-notice-llm-key").start()
    except Exception as exc:  # noqa: BLE001 - 线程起不来也要释放占位，不能永久压制
        _finish_llm_key_notice(key, False, datetime.now(timezone.utc))
        logger.warning("Key 失效用户通知线程启动失败 user=%s：%s: %s", user_id, type(exc).__name__, exc)


def note_llm_key_failure(user_id: str, api_key: str, detail: str = "") -> None:
    """用户自配 LLM Key 校验失败时触发运营告警，并给用户本人发一条提醒。

    只有 401/402 这类「Key 失效」才触发，网络抖动 / 限流 / 模型名错误都不触发；
    运营侧 24 小时去重由 ``operator_alerts`` 负责，用户侧 24 小时窗口由本模块的
    ``_claim_llm_key_notice`` / ``_finish_llm_key_notice`` 负责（成功才记窗口）。
    两条链路的任何异常都在这里吞掉并记 warning：不能反向改变校验接口原本要返回的错误。
    """
    if not str(user_id or "").strip() or not str(api_key or "").strip():
        return
    if not is_llm_key_failure(detail):
        return
    try:
        from api.fusion import operator_alerts

        operator_alerts.trigger_llm_key_invalid(user_id, api_key, detail=detail)
    except Exception as exc:  # noqa: BLE001 - 告警失败不影响校验结果
        logger.warning("LLM Key 失效运营告警触发失败 user=%s：%s: %s", user_id, type(exc).__name__, exc)

    key = None
    try:
        fingerprint = llm_key_fingerprint(api_key)
        key = (
            _claim_llm_key_notice(str(user_id), fingerprint, datetime.now(timezone.utc))
            if fingerprint
            else None
        )
        if key:
            _notify_llm_key_invalid(
                key,
                str(user_id),
                "自配置模型 Key 已失效",
                "你配置的大模型 Key 校验失败（Key 无效或余额不足），请到「设置 → 模型接入」更新后再试。",
            )
    except Exception as exc:  # noqa: BLE001 - 用户通知失败不影响校验结果
        if key:
            # 已经占位但没能交给发送线程：释放，避免这个 Key 被永久压制。
            _finish_llm_key_notice(key, False, datetime.now(timezone.utc))
        logger.warning("Key 失效用户通知触发失败 user=%s：%s: %s", user_id, type(exc).__name__, exc)


def get_user_llm_config(db: Session, user_id: str) -> Optional[UserLLMConfigDB]:
    return db.query(UserLLMConfigDB).filter(UserLLMConfigDB.user_id == user_id).first()


def upsert_user_llm_config(
    db: Session,
    user_id: str,
    *,
    llm_provider: Optional[str] = None,
    backend_url: Optional[str] = None,
    quick_think_llm: Optional[str] = None,
    deep_think_llm: Optional[str] = None,
    max_debate_rounds: Optional[int] = None,
    max_risk_discuss_rounds: Optional[int] = None,
    api_key: Optional[str] = None,
    wecom_webhook_url: Optional[str] = None,
    clear_api_key: bool = False,
    clear_wecom_webhook: bool = False,
    default_analysts: Optional[list] = None,
    custom_prompt: Optional[str] = None,
) -> UserLLMConfigDB:
    row = get_user_llm_config(db, user_id)
    now = _utcnow()
    if not row:
        row = UserLLMConfigDB(user_id=user_id, created_at=now, updated_at=now)
        db.add(row)

    if llm_provider is not None:
        row.llm_provider = llm_provider
    if backend_url is not None:
        row.backend_url = backend_url
    if quick_think_llm is not None:
        row.quick_think_llm = quick_think_llm
    if deep_think_llm is not None:
        row.deep_think_llm = deep_think_llm
    if max_debate_rounds is not None:
        row.max_debate_rounds = max_debate_rounds
    if max_risk_discuss_rounds is not None:
        row.max_risk_discuss_rounds = max_risk_discuss_rounds

    if clear_api_key:
        row.api_key_encrypted = None
    elif api_key:
        row.api_key_encrypted = encrypt_secret(api_key)

    if clear_wecom_webhook:
        row.wecom_webhook_encrypted = None
    elif wecom_webhook_url:
        row.wecom_webhook_encrypted = encrypt_secret(wecom_webhook_url)

    if default_analysts is not None:
        import json
        row.default_analysts = json.dumps(default_analysts)

    # 传空串是「用户清空了提示框」：落成 NULL，回读与「从没设过」同一口径。
    if custom_prompt is not None:
        row.custom_prompt = custom_prompt.strip() or None

    row.updated_at = now
    db.commit()
    db.refresh(row)
    return row

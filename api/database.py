"""Database configuration and session management."""

import logging
import os
from datetime import datetime, timezone
from typing import Generator

from sqlalchemy import Boolean, Index, create_engine, Column, String, Text, Integer, Float, JSON, UniqueConstraint, inspect, text
# 时间列一律落微秒：同秒内连插的几行（失败明细、审计流水）靠 ``created_at`` 排序时，
# 精度只到秒就会全撞在一起，SQL 的 ``ORDER BY created_at`` 退化成不确定顺序。
from sqlalchemy.dialects.mysql import DATETIME
from sqlalchemy.orm import declarative_base, sessionmaker, Session

from api import db_url as db_url_module
from api.db_url import database_url

# 拼串的实现在 api.db_url（纯函数、无副作用）；这里原样再导出，老调用点不必改。
build_database_url = db_url_module.build_database_url

# 数据库连接串：生产默认 MySQL 8.x，账号、库名与地址全部由环境变量注入；拼装口径在
# api.db_url（纯函数、无副作用），这里只求值并建引擎。
DATABASE_URL = database_url()

# Create engine
# 引擎只有一条构造路径：数据库就是 MySQL 8.x，连接池按并发量放宽。
engine = create_engine(
    DATABASE_URL,
    echo=False,
    # 容量 = 64，与 ``main.py`` 里 ``ASYNCIO_DEFAULT_EXECUTOR_WORKERS`` 的默认 64 对齐：
    # 池小于执行器线程数时，多出来的线程只能挂在 ``pool_timeout`` 上干等，超时后抛错。
    pool_size=44,
    max_overflow=20,
    pool_timeout=30,
    pool_recycle=3600,
)

# Session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def pool_capacity() -> int:
    """连接池同时能给出的连接数：常驻 ``pool_size`` 加溢出 ``max_overflow``。"""
    pool = engine.pool
    return int(pool.size()) + int(pool._max_overflow)


#: AnyIO 同步端点线程上限的默认值；环境变量 ``ANYIO_THREAD_LIMIT`` 仍可覆盖。
#: 取连接池容量（``pool_size 44 + max_overflow 20`` = 64），与 ``main.py`` 里
#: ``ASYNCIO_DEFAULT_EXECUTOR_WORKERS`` 的默认 64 对齐：走 ``asyncio.to_thread`` 的请求
#: 最多压出 64 个线程，池小于 64 时多出来的线程拿不到连接只能挂在 ``pool_timeout=30``
#: 上干等，超时后抛错——那是配置造出来的排队，不是真实负载（线上实测历史峰值只用到
#: 6 条连接，MySQL ``max_connections`` 为 151，64 远低于上限）。
#: 这里直接取 ``pool_capacity()`` 而不是写字面量：池参数一改，线程上限自动跟着走，
#: 「线程上限 = 池容量」这条判据不必靠人肉同步。
ANYIO_THREAD_LIMIT_DEFAULT = str(pool_capacity())


def thread_limit_default() -> int:
    """AnyIO 同步端点线程上限的默认值；``ANYIO_THREAD_LIMIT`` 优先。

    与 ``pool_capacity()`` 放在一起，好让「上限 ≤ 容量」成为单测可直接断言的判据。
    """
    return int(os.getenv("ANYIO_THREAD_LIMIT", ANYIO_THREAD_LIMIT_DEFAULT))


# Base class for models
Base = declarative_base()
logger = logging.getLogger(__name__)


def get_db() -> Generator[Session, None, None]:
    """Get database session (for FastAPI Depends)."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class get_db_ctx:
    """Context manager for manual DB session usage.

    Usage:
        with get_db_ctx() as db:
            db.query(...)

    事务边界归调用方：正常退出**不做隐式提交**，只 rollback（异常时）与 close。
    需要落库的写入必须自己 ``db.commit()``，或经由内部已提交的 service 方法完成。
    """

    def __init__(self) -> None:
        self.db: Session | None = None

    def __enter__(self) -> Session:
        self.db = SessionLocal()
        return self.db

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.db is not None:
            if exc_type is not None:
                self.db.rollback()
            self.db.close()


def init_db() -> None:
    """Initialize database tables."""
    Base.metadata.create_all(bind=engine)
    # ``create_all`` 只建缺失的表，表已存在时不会动结构：模型后来加的列必须在这里
    # 逐列比对补上，否则线上就是「部署全绿、查这张表 1054」。
    ensure_model_columns()
    migrate_billing_tables()
    migrate_wallet_tables()
    migrate_realname_tables()
    migrate_ops_tables()
    ensure_user_fusion_prefs_schema()
    _migrate_tokens_to_hashed()
    _migrate_api_keys_reencrypt()


def migrate_billing_tables() -> None:
    """建订阅与支付三张表；建表失败直接抛出，不允许服务带着半套表启动。"""
    from admin.billing_schema import ensure_billing_schema

    result = ensure_billing_schema(engine)
    logger.info(
        "订阅与支付表就绪：新建 %s 张表、建 %s 个索引",
        len(result["created_tables"]),
        len(result["indexes_created"]),
    )


def migrate_wallet_tables() -> None:
    """建邀请、佣金、钱包与提现七张表；建表失败直接抛出，不允许服务带着半套表启动。"""
    from admin.wallet_schema import ensure_wallet_schema

    result = ensure_wallet_schema(engine)
    logger.info(
        "钱包与佣金表就绪：新建 %s 张表、建 %s 个索引",
        len(result["created_tables"]),
        len(result["indexes_created"]),
    )


def migrate_realname_tables() -> None:
    """建实名认证表与三条索引；建表失败直接抛出，不允许服务带着半套表启动。"""
    from admin.realname_schema import ensure_realname_schema

    result = ensure_realname_schema(engine)
    logger.info(
        "实名认证表就绪：新建 %s 张表、建 %s 个索引",
        len(result["created_tables"]),
        len(result["indexes_created"]),
    )


def migrate_ops_tables() -> None:
    """建运维四张表并补维护模式那一行；建表失败直接抛出，不允许半套表上线。"""
    from admin.ops_schema import ensure_ops_schema

    result = ensure_ops_schema(engine)
    logger.info(
        "运维四表就绪：新建 %s 张表、建 %s 个索引",
        len(result["created_tables"]),
        len(result["indexes_created"]),
    )


def _column_names(conn, table: str) -> set:
    """某张表的列名集合；走 SQLAlchemy 反射，与方言无关。"""
    try:
        return {str(item["name"]) for item in inspect(conn).get_columns(table)}
    except Exception:  # noqa: BLE001 - 表读不到就当作没有这一列，交给调用方决定
        return set()


class ModelSchemaError(RuntimeError):
    """模型声明的列补不上：启动自检不允许带着「一查这张表就 1054」的库继续跑。"""


def ensure_model_columns(db_engine=None) -> dict:
    """比对 ``Base.metadata`` 声明的列与实表列，把缺的列补上（幂等）。

    ``create_all`` 只建缺失的表，表已存在就不动结构：C5 给 ``users`` 加的
    ``commission_ratio_bp_override`` 因此在存量库上从来没落地，线上登录直接 1054。
    这里按模型声明的列名逐表比对，缺列就 ``ALTER TABLE ... ADD COLUMN``，类型由模型
    字段按当前方言编译得到；已存在的列一条语句都不发。

    只补列，不改已有列的类型与约束，也不带 ``NOT NULL``：存量行没法凭空得到满足约束
    的值，硬加只能编一个默认值冒充数据。表不存在时跳过——建表归 ``create_all``。
    补列失败抛 :class:`ModelSchemaError`，消息里带表名、列名与类型。
    """
    target = db_engine if db_engine is not None else engine
    quote = target.dialect.identifier_preparer.quote
    added: dict = {}
    with target.begin() as conn:
        inspector = inspect(conn)
        existing_tables = set(inspector.get_table_names())
        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                logger.warning("模型列自检跳过不存在的表 %s（建表归 create_all）", table.name)
                continue
            present = {str(item["name"]) for item in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in present:
                    continue
                column_type = column.type.compile(dialect=target.dialect)
                statement = (
                    f"ALTER TABLE {quote(table.name)} "
                    f"ADD COLUMN {quote(column.name)} {column_type}"
                )
                try:
                    conn.execute(text(statement))
                except Exception as exc:  # noqa: BLE001 - 补列失败必须点名是哪张表哪一列
                    raise ModelSchemaError(
                        f"{table.name}.{column.name}（{column_type}）补列失败"
                        f"（{type(exc).__name__}）：{exc}"
                    ) from exc
                added.setdefault(table.name, []).append(column.name)
                present.add(column.name)
                logger.info("模型列自检补齐 %s.%s（%s）", table.name, column.name, column_type)
    if added:
        logger.info(
            "模型列自检完成：补齐 %s 列 %s",
            sum(len(names) for names in added.values()),
            "、".join(f"{table}.{name}" for table, names in added.items() for name in names),
        )
    return added


def _migrate_tokens_to_hashed() -> None:
    """Migrate plaintext API tokens to HMAC-SHA256 hashed storage."""
    import hashlib, hmac
    try:
        with engine.begin() as conn:
            # Add token_hint column if missing
            token_cols = _column_names(conn, "user_tokens")
            if "token_hint" not in token_cols:
                conn.execute(text("ALTER TABLE user_tokens ADD COLUMN token_hint VARCHAR(8)"))

            # Detect un-migrated rows: plaintext tokens start with "ta-sk-"
            rows = conn.execute(text("SELECT id, token FROM user_tokens WHERE token LIKE 'ta-sk-%'")).fetchall()
            if not rows:
                return
            from api.services.auth_service import _secret_key
            key = _secret_key().encode("utf-8")
            for row_id, plaintext in rows:
                token_hash = hmac.new(key, plaintext.encode("utf-8"), hashlib.sha256).hexdigest()
                hint = plaintext[-4:]
                conn.execute(
                    text("UPDATE user_tokens SET token = :hash, token_hint = :hint WHERE id = :id"),
                    {"hash": token_hash, "hint": hint, "id": row_id},
                )
            logger.info("[security] Migrated %s API tokens from plaintext to hashed storage.", len(rows))
    except Exception as e:
        logger.error("Token hash migration failed: %s", e)


def _migrate_api_keys_reencrypt() -> None:
    """Re-encrypt user secrets when TA_APP_SECRET_KEY changes.

    On startup, if a custom secret is configured, tries to decrypt each secret
    with the current secret. If that fails, tries the default secret (old data).
    If the default key works, re-encrypts with the current key and writes back.
    """
    from api.services.auth_service import (
        is_custom_secret_configured, decrypt_secret,
        decrypt_secret_with_fallback, encrypt_secret,
    )
    if not is_custom_secret_configured():
        return
    try:
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT user_id, api_key_encrypted, wecom_webhook_encrypted
                    FROM user_llm_configs
                    WHERE api_key_encrypted IS NOT NULL OR wecom_webhook_encrypted IS NOT NULL
                    """
                )
            ).fetchall()
            if not rows:
                return
            # 逐行校验：能解密的跳过，解不开的用任一已知旧密钥兜底重加密。
            migrated = 0
            for user_id, encrypted_api_key, encrypted_wecom_webhook in rows:
                for column_name, encrypted_value in (
                    ("api_key_encrypted", encrypted_api_key),
                    ("wecom_webhook_encrypted", encrypted_wecom_webhook),
                ):
                    if not encrypted_value:
                        continue
                    if decrypt_secret(encrypted_value) is not None:
                        continue
                    plaintext = decrypt_secret_with_fallback(encrypted_value)
                    if plaintext is None:
                        logger.warning(
                            "[security] Cannot decrypt %s for user %s with any known key. Skipping.",
                            column_name,
                            user_id,
                        )
                        continue
                    new_encrypted = encrypt_secret(plaintext)
                    if column_name == "api_key_encrypted":
                        conn.execute(
                            text("UPDATE user_llm_configs SET api_key_encrypted = :enc WHERE user_id = :uid"),
                            {"enc": new_encrypted, "uid": user_id},
                        )
                    elif column_name == "wecom_webhook_encrypted":
                        conn.execute(
                            text("UPDATE user_llm_configs SET wecom_webhook_encrypted = :enc WHERE user_id = :uid"),
                            {"enc": new_encrypted, "uid": user_id},
                        )
                    migrated += 1
            if migrated:
                logger.info("[security] Re-encrypted %s user secret(s) with new TA_APP_SECRET_KEY.", migrated)
    except Exception as e:
        logger.error("User secret re-encryption migration failed: %s", e)


# Report Model
class ReportDB(Base):
    """Report database model."""
    
    __tablename__ = "reports"
    
    id = Column(String(36), primary_key=True, index=True)
    user_id = Column(String(64), index=True, nullable=True)  # For future multi-user support
    symbol = Column(String(20), index=True, nullable=False)
    trade_date = Column(String(10), nullable=False)
    
    # Task lifecycle info
    status = Column(String(20), default="completed", index=True)  # pending, running, completed, failed
    error = Column(Text, nullable=True)
    
    # Decision info
    decision = Column(String(50), nullable=True)  # BUY, SELL, HOLD, etc.
    direction = Column(String(50), nullable=True)  # 看多、偏多、中性、偏空、看空
    confidence = Column(Integer, nullable=True)  # 0-100
    target_price = Column(Float, nullable=True)
    stop_loss_price = Column(Float, nullable=True)
    
    # Full analysis results stored as JSON
    result_data = Column(JSON, nullable=True)

    # LLM-extracted structured data
    risk_items = Column(JSON, nullable=True)   # [{"name": "...", "level": "high|medium|low", "description": "..."}]
    key_metrics = Column(JSON, nullable=True)  # [{"name": "...", "value": "...", "status": "good|neutral|bad"}]
    analyst_traces = Column(JSON, nullable=True) # [{"agent": "...", "verdict": "...", "key_finding": "..."}]

    # Individual reports (for quick access)
    market_report = Column(Text, nullable=True)
    sentiment_report = Column(Text, nullable=True)
    news_report = Column(Text, nullable=True)
    fundamentals_report = Column(Text, nullable=True)
    macro_report = Column(Text, nullable=True)
    smart_money_report = Column(Text, nullable=True)
    volume_price_report = Column(Text, nullable=True)
    game_theory_report = Column(Text, nullable=True)
    investment_plan = Column(Text, nullable=True)
    trader_investment_plan = Column(Text, nullable=True)
    final_trade_decision = Column(Text, nullable=True)
    
    # Metadata
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    
    def to_dict(self) -> dict:
        """Convert to dictionary."""
        return {
            "id": self.id,
            "user_id": self.user_id,
            "symbol": self.symbol,
            "trade_date": self.trade_date,
            "decision": self.decision,
            "direction": self.direction,
            "confidence": self.confidence,
            "target_price": self.target_price,
            "stop_loss_price": self.stop_loss_price,
            "result_data": self.result_data,
            "risk_items": self.risk_items,
            "key_metrics": self.key_metrics,
            "analyst_traces": self.analyst_traces,
            "market_report": self.market_report,
            "sentiment_report": self.sentiment_report,
            "news_report": self.news_report,
            "fundamentals_report": self.fundamentals_report,
            "macro_report": self.macro_report,
            "smart_money_report": self.smart_money_report,
            "volume_price_report": self.volume_price_report,
            "game_theory_report": self.game_theory_report,
            "investment_plan": self.investment_plan,
            "trader_investment_plan": self.trader_investment_plan,
            "final_trade_decision": self.final_trade_decision,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class UserDB(Base):
    __tablename__ = "users"
    #: 邀请与角色相关的四条索引：写在表定义里，建表即建索引（``sql/init.sql`` 由这里导出）。
    __table_args__ = (
        Index("uk_users_phone", "phone", unique=True),
        Index("uk_users_invite_code", "invite_code", unique=True),
        Index("idx_users_inviter", "inviter_user_id"),
        Index("idx_users_role", "role", "is_active", "is_deleted"),
    )

    id = Column(String(36), primary_key=True, index=True)
    email = Column(String(255), unique=True, index=True, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    last_login_at = Column(DATETIME(fsp=6), nullable=True)
    last_login_ip = Column(String(45), nullable=True)
    email_report_enabled = Column(Boolean, default=True, nullable=False, server_default="1")
    wecom_report_enabled = Column(Boolean, default=True, nullable=False, server_default="1")
    phone = Column(String(32), nullable=True)
    nickname = Column(String(64), nullable=True)
    role = Column(String(20), nullable=False, default="user", server_default="user")
    permissions = Column(Text, nullable=True)
    is_deleted = Column(Boolean, nullable=False, default=False, server_default="0")
    password_hash = Column(String(255), nullable=True)
    password_updated_at = Column(Text, nullable=True)
    must_change_password = Column(Boolean, nullable=False, default=False, server_default="0")
    failed_login_count = Column(Integer, nullable=False, default=0, server_default="0")
    locked_until = Column(Text, nullable=True)
    totp_secret_encrypted = Column(Text, nullable=True)
    totp_enabled = Column(Boolean, nullable=False, default=False, server_default="0")
    token_version = Column(Integer, nullable=False, default=0, server_default="0")
    invite_code = Column(String(16), nullable=True)
    inviter_user_id = Column(String(36), nullable=True)
    registered_at = Column(Text, nullable=True)
    register_channel = Column(String(20), nullable=True)
    #: 用户级佣金比例覆盖（万分点）：NULL 走分档，0–5000 表示 0%–50%。
    commission_ratio_bp_override = Column(Integer, nullable=True)


class EmailVerificationCodeDB(Base):
    __tablename__ = "email_verification_codes"

    id = Column(String(36), primary_key=True, index=True)
    email = Column(String(255), index=True, nullable=False)
    code_hash = Column(String(255), nullable=False)
    purpose = Column(String(50), default="login", nullable=False)
    expires_at = Column(DATETIME(fsp=6), nullable=False)
    consumed_at = Column(DATETIME(fsp=6), nullable=True)
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc))


class UserLLMConfigDB(Base):
    __tablename__ = "user_llm_configs"

    user_id = Column(String(36), primary_key=True, index=True)
    llm_provider = Column(String(50), nullable=True)
    backend_url = Column(String(500), nullable=True)
    quick_think_llm = Column(String(255), nullable=True)
    deep_think_llm = Column(String(255), nullable=True)
    max_debate_rounds = Column(Integer, nullable=True)
    max_risk_discuss_rounds = Column(Integer, nullable=True)
    api_key_encrypted = Column(Text, nullable=True)
    wecom_webhook_encrypted = Column(Text, nullable=True)
    # 钉钉 / 飞书机器人地址：与企业微信同一条加密路径（用户级凭据，不落明文）
    dingtalk_webhook_encrypted = Column(Text, nullable=True)
    feishu_webhook_encrypted = Column(Text, nullable=True)
    default_analysts = Column(Text, nullable=True)  # JSON list, e.g. '["market","social",...]'
    custom_prompt = Column(Text, nullable=True)  # 自定义分析提示原文，全部分析入口由后端注入
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class UserTokenDB(Base):
    __tablename__ = "user_tokens"

    id = Column(String(36), primary_key=True, index=True)
    user_id = Column(String(36), index=True, nullable=False)
    name = Column(String(50), nullable=False)
    token = Column(String(128), unique=True, index=True, nullable=False)
    token_hint = Column(String(8), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    last_used_at = Column(DATETIME(fsp=6), nullable=True)
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc))


class VersionStatsDB(Base):
    __tablename__ = "version_stats"

    id = Column(Integer, primary_key=True, autoincrement=True)
    version = Column(String(50), nullable=True)
    nonce = Column(String(64), nullable=True)
    remote_ip = Column(String(45), nullable=True, index=True)
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc))


class WatchlistItemDB(Base):
    """User watchlist items."""
    __tablename__ = "watchlist_items"

    id = Column(String(36), primary_key=True)
    user_id = Column(String(64), index=True, nullable=False)
    symbol = Column(String(20), nullable=False)
    sort_order = Column(Integer, default=0)
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc))

    __table_args__ = (UniqueConstraint('user_id', 'symbol', name='uq_watchlist_user_symbol'),)


class ScheduledAnalysisDB(Base):
    """Scheduled daily analysis tasks."""
    __tablename__ = "scheduled_analyses"

    id = Column(String(36), primary_key=True)
    user_id = Column(String(64), index=True, nullable=False)
    symbol = Column(String(20), nullable=False)
    horizon = Column(String(10), default="short")
    trigger_time = Column(String(5), default="20:00")
    is_active = Column(Boolean, default=True)
    last_run_date = Column(String(10), nullable=True)
    last_run_status = Column(String(10), nullable=True)
    last_report_id = Column(String(36), nullable=True)
    consecutive_failures = Column(Integer, default=0)
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    __table_args__ = (UniqueConstraint('user_id', 'symbol', name='uq_scheduled_user_symbol'),)


class PortfolioAnalysisRunDB(Base):
    """两条定时分析路径的当日认领台账：一份持仓一份分析。

    主键之外用 ``(user_id, symbol, trade_date)`` 唯一键把「同一用户、同一标的、同一交易日」
    收敛成一行；谁先写入谁执行，另一条路径读到已有行后按「已被覆盖」记录说明，不再重复跑。
    状态取值见 ``api.services.portfolio_run_claim``；表只服务去重，不承载报告内容。
    """

    __tablename__ = "portfolio_analysis_runs"

    id = Column(String(36), primary_key=True)
    user_id = Column(String(64), nullable=False)
    symbol = Column(String(20), nullable=False)
    trade_date = Column(String(10), nullable=False)
    source = Column(String(16), nullable=False)
    status = Column(String(16), nullable=False, default="claimed")
    job_id = Column(String(36), nullable=True)
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        UniqueConstraint("user_id", "symbol", "trade_date", name="uq_portfolio_run_user_symbol_date"),
    )


class SponsorDB(Base):
    """Sponsor records managed by admin project."""
    __tablename__ = "sponsors"

    id = Column(String(36), primary_key=True, index=True)
    sponsor_type = Column(String(20), nullable=False, index=True)  # money | token
    name = Column(String(100), nullable=False)
    github = Column(String(100), nullable=True)
    avatar = Column(String(500), nullable=True)
    email = Column(String(255), nullable=True)
    provider = Column(String(100), nullable=True)       # token sponsor: provider name
    amount = Column(Float, nullable=True)                # admin-only, NOT exposed in public API
    date = Column(String(10), nullable=False)
    sort_order = Column(Integer, default=0)
    is_visible = Column(Boolean, default=True, nullable=False)
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class FeedbackDB(Base):
    """User feedback / message board."""
    __tablename__ = "feedbacks"

    id = Column(String(36), primary_key=True, index=True)
    user_id = Column(String(64), index=True, nullable=False)
    user_email = Column(String(255), nullable=False)
    subject = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    admin_reply = Column(Text, nullable=True)
    replied_at = Column(DATETIME(fsp=6), nullable=True)
    is_read = Column(Boolean, default=False, nullable=False)
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class ImportedPortfolioPositionDB(Base):
    """Imported current holdings snapshot plus recent trade points for a symbol."""

    __tablename__ = "imported_portfolio_positions"

    id = Column(String(36), primary_key=True)
    user_id = Column(String(64), index=True, nullable=False)
    source = Column(String(32), default="manual", nullable=False)
    symbol = Column(String(20), nullable=False)
    security_name = Column(String(80), nullable=True)
    current_position = Column(Float, nullable=True)
    available_position = Column(Float, nullable=True)
    average_cost = Column(Float, nullable=True)
    market_value = Column(Float, nullable=True)
    current_position_pct = Column(Float, nullable=True)
    trade_points_json = Column(JSON, nullable=True)
    trade_points_count = Column(Integer, default=0, nullable=False)
    latest_trade_at = Column(String(32), nullable=True)
    latest_trade_action = Column(String(16), nullable=True)
    last_imported_at = Column(DATETIME(fsp=6), nullable=True)
    created_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DATETIME(fsp=6), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        UniqueConstraint('user_id', 'source', 'symbol', name='uq_imported_portfolio_user_source_symbol'),
    )


class PickerSnapshotDB(Base):
    """选股精算快照：一个交易日、一只股票一行，覆盖默认策略用到的全部过滤字段。

    每次同步按 ``trade_date`` 整体替换（先删该日、再批量插入），重跑幂等；
    取不到的列落 ``NULL``，由同步服务在执行结果里点名，不在这里补默认值。
    """

    __tablename__ = "fusion_picker_snapshot"

    id = Column(Integer, primary_key=True, autoincrement=True)
    trade_date = Column(String(10), nullable=False)
    symbol = Column(String(10), nullable=False)
    name = Column(String(80), nullable=True)
    industry = Column(Text, nullable=True)
    price = Column(Float, nullable=True)
    pe = Column(Float, nullable=True)
    pb = Column(Float, nullable=True)
    market_cap = Column(Float, nullable=True)
    amount = Column(Float, nullable=True)
    pct_chg_5d = Column(Float, nullable=True)
    is_st = Column(Boolean, nullable=False, default=False)
    is_star = Column(Boolean, nullable=False, default=False)
    is_bse = Column(Boolean, nullable=False, default=False)
    revenue_yoy = Column(Float, nullable=True)
    profit_yoy = Column(Float, nullable=True)
    debt_ratio = Column(Float, nullable=True)
    dividend_yield = Column(Float, nullable=True)
    fund_flow = Column(Float, nullable=True)
    created_at = Column(DATETIME(fsp=6), nullable=False, default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        UniqueConstraint('symbol', 'trade_date', name='uq_picker_snapshot_symbol_day'),
        Index('idx_picker_snapshot_day', 'trade_date'),
    )


# ─── 用户层功能开关（开关双层模型）─────────────────────────────────────────
# 运营层在 ``fusion_config``（全局单例，决定功能是否上线）；
# 用户层在本表（按 user_id 独立，决定该用户是否启用）。
# 本表只存开关状态，不存技术参数与凭据；新表无数据迁移，存量数据为空即视为全关。
#: 建表语句按 MySQL 口径写：``key`` 是 MySQL 保留字，必须加反引号；
#: 键列用 ``VARCHAR(191)`` 而不是 ``TEXT``，MySQL 不允许 TEXT 列直接进键（error 1170）。
#: 这两点与 ``sql/init.sql`` 里同一张表的写法完全一致，运行期与建库脚本不会各盖一套。
USER_FUSION_PREFS_DDL = """
CREATE TABLE IF NOT EXISTS user_fusion_prefs (
    user_id    VARCHAR(191) NOT NULL,
    `key`      VARCHAR(191) NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMP(6),
    PRIMARY KEY (user_id, `key`)
)
"""


def ensure_user_fusion_prefs_schema(db_engine=None) -> None:
    """建用户层功能开关表（幂等）。

    默认落在底座引擎；测试或独立进程可传入自己的引擎，避免污染开发库。
    """
    target = db_engine if db_engine is not None else engine
    with target.begin() as conn:
        conn.execute(text(USER_FUSION_PREFS_DDL))



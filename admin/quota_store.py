"""免费期每日配额：判定顺序、计数落库与超限文案的唯一实现。

定稿口径（Boss 2026-11-07）：只限制「走系统兜底 Key」的调用。

判定顺序固定，调用点不许另排一遍：

1. 用户自己配了模型 Key（``user_llm_configs.api_key_encrypted`` 非空）→ 放行，**不计次**；
2. 不在免费期（``users.registered_at`` 起 N 天之外）→ 放行，这一段沿用既有的订阅/只读引导，本模块不管；
3. 已订阅（``user_subscription`` 里有生效中的一行）→ 放行，**不计次**：限频口径是「免费期内 **且** 未订阅」；
4. 免费期内、未订阅、走系统兜底 Key：先判本小时、再判当日，任一触顶 → 429 并给出固定文案，
   否则两张表各计一次并放行。

计数日期按北京时间（UTC+8）自然日，00:00 自然归零：``usage_date`` 存 ``YYYY-MM-DD``，
次日读的是另一行，不需要任何清零任务。小时桶按北京时间整点切：``usage_hour`` 存
``YYYY-MM-DDTHH``，下一个整点读的也是另一行。

四处读不到的状态一律按「不拦」处理（自带 Key、免费期、订阅、以及计次写入），与订阅闸
（``api/fusion/subscription_gate.py``）、维护闸（``admin/maintenance_guard.py``）同一取舍：
配额不是付费闸门，宁可少拦一次，也不因为一次读库失败把所有人的分析挡在门外。判定函数的
返回值是显式三态（``True`` / ``False`` / ``None``），只有明确的 ``False`` 才走到 429。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from fusion import db as fusion_db

LOGGER = logging.getLogger(__name__)

TABLE = "fusion_usage_daily"
TABLE_HOURLY = "fusion_usage_hourly"
TABLE_USERS = "users"
TABLE_LLM_CONFIG = "user_llm_configs"

#: 两个额度各算各的：分析（批量分析提交）与选股（执行一次选股）。
KIND_ANALYSIS = "analysis"
KIND_PICKER = "picker"
KINDS = (KIND_ANALYSIS, KIND_PICKER)
KIND_LABELS: Dict[str, str] = {KIND_ANALYSIS: "分析", KIND_PICKER: "选股"}
LIMIT_KEYS: Dict[str, str] = {
    KIND_ANALYSIS: "FUSION_FREE_ANALYSIS_DAILY",
    KIND_PICKER: "FUSION_FREE_PICKER_DAILY",
}
#: 小时口径的配置键：与日口径一一对应，两个桶各读各的键。
HOURLY_LIMIT_KEYS: Dict[str, str] = {
    KIND_ANALYSIS: "FUSION_FREE_ANALYSIS_HOURLY",
    KIND_PICKER: "FUSION_FREE_PICKER_HOURLY",
}

TRIAL_DAYS_KEY = "FUSION_FREE_TRIAL_DAYS"
DEFAULT_TRIAL_DAYS = 7
DEFAULT_DAILY_LIMIT = 5
DEFAULT_HOURLY_LIMIT = 1

#: 超限状态码：429 表示「这一轮没开始，明天再来」，与 403（权限不足）区分开。
STATUS_QUOTA_EXCEEDED = 429

#: 北京时间没有夏令时，固定 +08:00 即可；用固定偏移避免依赖系统 tzdata。
BEIJING = timezone(timedelta(hours=8))

#: 建表语句（MySQL 8 口径，语句原样下发）。
#: 不另设代理主键：``uk_usage`` 就是这张表的身份，冲突判定交给库。
#: 小时桶是另一张表、不是旧表加列：旧表的身份是「一个 (user, 日期, 额度) 一行」，
#: 把小时塞进唯一键要重写 4 处 SQL 并重新定义跨整点的退款语义。
#: ``usage_hour`` 是 ``YYYY-MM-DDTHH`` 共 13 个字符（``2026-11-14T09``），列宽按实际长度给。
DDL: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_usage_daily (
        user_id    VARCHAR(36) NOT NULL,
        usage_date VARCHAR(10) NOT NULL,
        kind       VARCHAR(16) NOT NULL,
        used       INTEGER     NOT NULL DEFAULT 0,
        CONSTRAINT uk_usage UNIQUE (user_id, usage_date, kind)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fusion_usage_hourly (
        user_id    VARCHAR(36) NOT NULL,
        usage_hour VARCHAR(13) NOT NULL,
        kind       VARCHAR(16) NOT NULL,
        used       INTEGER     NOT NULL DEFAULT 0,
        CONSTRAINT uk_usage_hour UNIQUE (user_id, usage_hour, kind)
    )
    """,
)

_lock = threading.Lock()
#: 已经建过表的那个引擎本体（不是 ``id()``）：对象地址会被回收再分配，
#: 拿地址当身份会在换库之后误判成「已经建过」，于是新库上一直没有这张表。
_ready_engine: Any = None


def reset_ready() -> None:
    """测试换库时清掉「已建表」标记。"""
    global _ready_engine
    with _lock:
        _ready_engine = None


def ensure(engine: Any = None) -> Any:
    """同一引擎只建一次表；注入新引擎后自动重来。"""
    global _ready_engine
    target = engine if engine is not None else fusion_db.get_engine()
    with _lock:
        if _ready_engine is target:
            return target
    fusion_db.ensure_schema(DDL, target)
    with _lock:
        _ready_engine = target
    return target


def user_id_of(user: Any) -> str:
    """接受登录用户对象，也接受用户 ID 字符串。"""
    if isinstance(user, str):
        return user.strip()
    return str(getattr(user, "id", "") or "").strip()


# ── 时间：北京自然日 ──────────────────────────────────────────


def _as_utc(moment: Optional[datetime] = None) -> datetime:
    """把一个时刻归一到 UTC；不带时区的按 UTC 理解（库里存的就是 UTC）。

    时长一律在 UTC 上比：两个带时区的时刻相减本来就是同一个时长，跟显示时区无关，
    换成北京时间再等比只会让读者怀疑是不是多算了 8 小时。北京只用于切自然日。
    """
    if moment is None:
        return datetime.now(timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _to_beijing(moment: Optional[datetime] = None) -> datetime:
    """把一个时刻换算到北京时间；不带时区的按 UTC 理解。"""
    return _as_utc(moment).astimezone(BEIJING)


def usage_date(moment: Optional[datetime] = None) -> str:
    """计数用的日期键：北京时间的 ``YYYY-MM-DD``。"""
    return _to_beijing(moment).strftime("%Y-%m-%d")


def usage_hour(moment: Optional[datetime] = None) -> str:
    """计数用的小时键：北京时间的 ``YYYY-MM-DDTHH``，下一个整点换行。"""
    return _to_beijing(moment).strftime("%Y-%m-%dT%H")


def _parse_stamp(raw: Any) -> Optional[datetime]:
    """库里的注册/创建时间 → 带时区的时刻；空值与解析不了的值答 ``None``。"""
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    raw_text = str(raw or "").strip()
    if not raw_text:
        return None
    try:
        parsed = datetime.fromisoformat(raw_text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


# ── 配置读数：每次现读，运营端保存后即生效 ──────────────────────


def trial_days() -> int:
    """免费期天数；未配置或写成空串时回落声明默认值。"""
    from fusion.config import get_config

    return max(0, get_config().get_int(TRIAL_DAYS_KEY, DEFAULT_TRIAL_DAYS))


def limit_of(kind: str) -> int:
    """该类的每日配额；未登记的 kind 按通用默认值，不抛错。"""
    from fusion.config import get_config

    key = LIMIT_KEYS.get(str(kind), "")
    if not key:
        return DEFAULT_DAILY_LIMIT
    return max(0, get_config().get_int(key, DEFAULT_DAILY_LIMIT))


def hourly_limit_of(kind: str) -> int:
    """该类的每小时配额；未登记的 kind 按通用默认值，不抛错。"""
    from fusion.config import get_config

    key = HOURLY_LIMIT_KEYS.get(str(kind), "")
    if not key:
        return DEFAULT_HOURLY_LIMIT
    return max(0, get_config().get_int(key, DEFAULT_HOURLY_LIMIT))


# ── 三态读数 ────────────────────────────────────────────────


def own_key_configured(user_id: str, engine: Any = None) -> Optional[bool]:
    """用户是否自己配了模型 Key：``True`` 有 / ``False`` 没有 / ``None`` 读不到。

    ``has_api_key`` 的唯一真源就是这一列（``api/main.py`` 拼 ``has_api_key`` 时用的是同一列），
    所以这里读库而不是读环境变量：自带 Key 的用户完全不受次数限制。
    """
    if not user_id:
        return None
    try:
        row = fusion_db.fetch_one(
            f"SELECT api_key_encrypted FROM {TABLE_LLM_CONFIG} WHERE user_id = :user_id",
            {"user_id": user_id},
            engine=ensure(engine),
        )
    except Exception as exc:  # noqa: BLE001 - 读不到就当未判定，交给调用方放行
        LOGGER.warning("用户模型 Key 状态读取失败，本次不判配额：%s", type(exc).__name__)
        return None
    return bool(str((row or {}).get("api_key_encrypted") or "").strip())


def registered_at(user_id: str, engine: Any = None) -> Optional[datetime]:
    """用户注册时刻：优先 ``registered_at``，为空时回落 ``created_at``（与运营端用户列表同口径）。"""
    if not user_id:
        return None
    try:
        row = fusion_db.fetch_one(
            f"SELECT registered_at, created_at FROM {TABLE_USERS} WHERE id = :user_id",
            {"user_id": user_id},
            engine=ensure(engine),
        )
    except Exception as exc:  # noqa: BLE001 - 同上：读不到注册时间就判不了免费期
        LOGGER.warning("用户注册时间读取失败，本次不判配额：%s", type(exc).__name__)
        return None
    row = row or {}
    return _parse_stamp(row.get("registered_at")) or _parse_stamp(row.get("created_at"))


def in_trial(user_id: str, *, now: Optional[datetime] = None, engine: Any = None) -> Optional[bool]:
    """是否还在免费期：``True`` 在 / ``False`` 不在 / ``None`` 读不到。

    「N 天内」按注册时刻起算的整段 ``N * 24`` 小时，不按自然日切：
    注册当天算第 1 天，第 N+1 天起不再限次。
    """
    days = trial_days()
    if days <= 0:
        # 0 天 = 免费期关掉（运营端可以这么配）：任何人都不在免费期，
        # 不靠 ``delta < 0`` 这种写法去隐含它——注册时间在前时那条比较是 False，
        # 注册时间因时钟偏差落在未来时又会变成 True，等于把「关掉」变成了「偶发限次」。
        return False
    start = registered_at(user_id, engine=engine)
    if start is None:
        return None
    return _as_utc(now) - _as_utc(start) < timedelta(days=days)


def subscribed(user_id: str, engine: Any = None) -> Optional[bool]:
    """是否已订阅（生效中）：``True`` 有 / ``False`` 没有 / ``None`` 读不到。

    订阅口径不在这里另排一遍：状态、到期判定与「取哪一行」的取舍都在
    ``api.fusion.subscription_gate.subscription_summary``（订阅状态的唯一一份读法），
    本函数只取它的 ``status``——已到期、已撤销都不算「已订阅」，回到限频里。

    读不到与另外两处同一取舍：答 ``None``、由 :func:`ensure_quota` 放行。付费用户的订阅行
    读不到时给 429，是让一次读库抖动变成一张投诉工单；放开这小时的限次代价小得多。
    """
    if not user_id:
        return False
    from api.fusion import subscription_gate

    # 引擎按配额表那一台解析：订阅行与计数行必须在同一台库上判，换库之后不会一边读新库、
    # 一边读旧库（``None`` 时 ``ensure`` 给的是计数用的那台引擎）。
    try:
        summary = subscription_gate.subscription_summary(user_id, ensure(engine))
    except Exception as exc:  # noqa: BLE001 - 读不到订阅状态，本次不判配额
        LOGGER.warning("订阅状态读取失败，本次不判配额：%s", type(exc).__name__)
        return None
    return str((summary or {}).get("status") or "") == subscription_gate.STATUS_ACTIVE


def used_today(user_id: str, kind: str, *, now: Optional[datetime] = None, engine: Any = None) -> int:
    """今日已用次数（读库，供页面与用例核对）。"""
    row = fusion_db.fetch_one(
        f"SELECT used FROM {TABLE} WHERE user_id = :user_id AND usage_date = :usage_date AND kind = :kind",
        {"user_id": user_id, "usage_date": usage_date(now), "kind": str(kind)},
        engine=ensure(engine),
    )
    return int((row or {}).get("used") or 0)


def used_in_hour(user_id: str, kind: str, *, now: Optional[datetime] = None, engine: Any = None) -> int:
    """本小时已用次数（读库，供页面与用例核对）。"""
    row = fusion_db.fetch_one(
        f"SELECT used FROM {TABLE_HOURLY} WHERE user_id = :user_id AND usage_hour = :usage_hour AND kind = :kind",
        {"user_id": user_id, "usage_hour": usage_hour(now), "kind": str(kind)},
        engine=ensure(engine),
    )
    return int((row or {}).get("used") or 0)


# ── 计次 ────────────────────────────────────────────────────


def _bump(conn: Any, params: Dict[str, Any], limit: int) -> bool:
    """没到上限就加一：先按条件改，改不到再判「今天还没有行」。

    条件写在 ``UPDATE`` 的 ``WHERE`` 上（``used < :limit``），不是为了好看：先读后写会让
    两个并发请求同时读到 4，一起加到 6，用户凭空多出一次额度。行数 0 只有两种可能——
    被上限挡住，或者今天还没有这一行，由随后的存在性判断分开。
    """
    bumped = conn.execute(
        text(
            f"UPDATE {TABLE} SET used = used + 1 "
            "WHERE user_id = :user_id AND usage_date = :usage_date AND kind = :kind "
            "AND used < :limit"
        ),
        {**params, "limit": int(limit)},
    ).rowcount
    if bumped:
        return True
    existing = conn.execute(
        text(
            f"SELECT used FROM {TABLE} "
            "WHERE user_id = :user_id AND usage_date = :usage_date AND kind = :kind"
        ),
        params,
    ).first()
    if existing is not None:
        return False
    conn.execute(
        text(
            f"INSERT INTO {TABLE} (user_id, usage_date, kind, used) "
            "VALUES (:user_id, :usage_date, :kind, 1)"
        ),
        params,
    )
    return True


def consume(
    user_id: str,
    kind: str,
    limit: int,
    *,
    now: Optional[datetime] = None,
    engine: Any = None,
) -> Optional[bool]:
    """今日计一次：``True`` 记上了 / ``False`` 已达上限 / ``None`` 写不进去。日桶的计次入口；小时桶见 :func:`consume_hour`。"""
    if limit <= 0:
        return False
    target = ensure(engine)
    params = {
        "user_id": user_id,
        "usage_date": usage_date(now),
        "kind": str(kind),
    }
    try:
        with target.begin() as conn:
            return _bump(conn, params, limit)
    except IntegrityError:
        # 两个请求同时判定「今天还没有行」：插入输给唯一键的那一个改走加一，
        # 结果与正常路径一致（第二次改动时 used 已经是 1）。
        try:
            with target.begin() as conn:
                return _bump(conn, params, limit)
        except Exception as exc:  # noqa: BLE001 - 计数写不进去也放行，只在日志里点名
            LOGGER.warning("配额计数写入失败，本次放行：%s", type(exc).__name__)
            return None
    except Exception as exc:  # noqa: BLE001 - 同上
        LOGGER.warning("配额计数写入失败，本次放行：%s", type(exc).__name__)
        return None


def _bump_hour(conn: Any, params: Dict[str, Any], limit: int) -> bool:
    """小时版 :func:`_bump`：没到上限就加一，改不到再判「本小时还没有行」。

    条件同样写在 ``UPDATE`` 的 ``WHERE`` 上（``used < :limit``）：先读后写会让同一小时的
    两个并发请求一起加到 2，用户凭空多出一次额度。行数 0 只有两种可能——被上限挡住，
    或者这一小时还没有这一行，由随后的存在性判断分开。
    """
    bumped = conn.execute(
        text(
            f"UPDATE {TABLE_HOURLY} SET used = used + 1 "
            "WHERE user_id = :user_id AND usage_hour = :usage_hour AND kind = :kind "
            "AND used < :limit"
        ),
        {**params, "limit": int(limit)},
    ).rowcount
    if bumped:
        return True
    existing = conn.execute(
        text(
            f"SELECT used FROM {TABLE_HOURLY} "
            "WHERE user_id = :user_id AND usage_hour = :usage_hour AND kind = :kind"
        ),
        params,
    ).first()
    if existing is not None:
        return False
    conn.execute(
        text(
            f"INSERT INTO {TABLE_HOURLY} (user_id, usage_hour, kind, used) "
            "VALUES (:user_id, :usage_hour, :kind, 1)"
        ),
        params,
    )
    return True


def consume_hour(
    user_id: str,
    kind: str,
    limit: int,
    *,
    now: Optional[datetime] = None,
    engine: Any = None,
) -> Optional[bool]:
    """本小时计一次：``True`` 记上了 / ``False`` 已达上限 / ``None`` 写不进去。"""
    if limit <= 0:
        return False
    target = ensure(engine)
    params = {
        "user_id": user_id,
        "usage_hour": usage_hour(now),
        "kind": str(kind),
    }
    try:
        with target.begin() as conn:
            return _bump_hour(conn, params, limit)
    except IntegrityError:
        # 同一小时的两个请求同时判定「还没有行」：插入输给唯一键的那一个改走加一，
        # 结果与正常路径一致（第二次改动时 used 已经是 1）。
        try:
            with target.begin() as conn:
                return _bump_hour(conn, params, limit)
        except Exception as exc:  # noqa: BLE001 - 计数写不进去也放行，只在日志里点名
            LOGGER.warning("配额计数写入失败，本次放行：%s", type(exc).__name__)
            return None
    except Exception as exc:  # noqa: BLE001 - 同上
        LOGGER.warning("配额计数写入失败，本次放行：%s", type(exc).__name__)
        return None


def _give_back(conn: Any, params: Dict[str, Any]) -> bool:
    """把已经记上的那一次减回去：只朝 ``used > 0`` 的行下手，减不到 0 以下。

    条件写在 ``WHERE`` 上而不是先读后写，理由与 :func:`_bump` 同一条：先读 ``used``
    再写回，两个请求同时退就会把别人刚记上的那一次一起退掉。没有这一行时改不到任何行，
    答 ``False``——自带 Key、已过免费期、压根没计过次的用户本来就没有可退的对象，
    不需要在这些人的身份上再分支一遍。
    """
    given_back = conn.execute(
        text(
            f"UPDATE {TABLE} SET used = used - 1 "
            "WHERE user_id = :user_id AND usage_date = :usage_date AND kind = :kind "
            "AND used > 0"
        ),
        params,
    ).rowcount
    return bool(given_back)


def _give_back_hour(conn: Any, params: Dict[str, Any]) -> bool:
    """小时版 :func:`_give_back`：只朝 ``used > 0`` 的行下手，减不到 0 以下。

    条件同样写在 ``WHERE`` 上而不是先读后写：先读 ``used`` 再写回，同一小时的两个请求
    同时退就会把别人刚记上的那一次一起退掉。没有这一行时改不到任何行，答 ``False``。
    """
    given_back = conn.execute(
        text(
            f"UPDATE {TABLE_HOURLY} SET used = used - 1 "
            "WHERE user_id = :user_id AND usage_hour = :usage_hour AND kind = :kind "
            "AND used > 0"
        ),
        params,
    ).rowcount
    return bool(given_back)


def refund_quota(
    user: Any,
    kind: str,
    *,
    now: Optional[datetime] = None,
    engine: Any = None,
) -> Optional[bool]:
    """两个桶各退一次（当日 + 本小时），返回值说的是「两个桶合起来的结果」。

    三态，语义就是下面这三句，没有别的含义：

    - ``True``：全退成功——两个桶都处理到位（退掉了，或者本来就没有可退的行）；
    - ``False``：两个桶都没有可退的行（空操作，例如自带 Key 的用户根本没记过次）；
    - ``None``：没退全——至少一个桶写库失败，可能是部分失败（一个退了一个没退），
      也可能是全失败。调用方不许把 ``None`` 当成「退完了」。

    ``now`` 必须是**这一次计次用的那个时刻**（:func:`ensure_quota` 的返回值），不是退款时的
    墙钟：跨整点时按墙钟重算，10 点扣的那一次会被退到 11 点的行上，10 点那格永远挂着一次
    没用掉的额度、11 点那格被凭空减一。不传 ``now`` 时按当前墙钟算，只适用于「计次与退款
    在同一瞬间」的老调用点。

    与 :func:`consume` / :func:`consume_hour` 是对称的：那边加一、没有行就插一行，
    这边减一、没有行就什么也不做。三个键（``user_id`` / 日期或小时 / ``kind``）全等才动，
    所以退不到别人头上，也不会把昨日的行、别的小时的行、另一个额度的行碰掉。

    只减不删：退到 0 的那一行留着，第二天（下一个整点）读的是另一行，不需要清零任务。
    """
    user_id = user_id_of(user)
    if not user_id:
        return False
    target = ensure(engine)
    params = {
        "user_id": user_id,
        "usage_date": usage_date(now),
        "kind": str(kind),
    }
    try:
        with target.begin() as conn:
            given_back: Optional[bool] = _give_back(conn, params)
    except Exception as exc:  # noqa: BLE001 - 退不回去也不改业务结论，只在日志里点名
        LOGGER.warning("配额退款写入失败，本次不退：%s", type(exc).__name__)
        given_back = None
    # 小时桶同样要退，而且结果不能丢：计次时两个桶各加一次，漏退那边等于白扣一小时，
    # 而写库失败答 ``None``——只看日桶就会把「小时没退成」说成「退完了」。
    hourly_given_back = refund_hour(user_id, kind, now=now, engine=engine)
    if given_back is None or hourly_given_back is None:
        return None
    return given_back or hourly_given_back


def refund_hour(
    user: Any,
    kind: str,
    *,
    now: Optional[datetime] = None,
    engine: Any = None,
) -> Optional[bool]:
    """本小时退一次：``True`` 退掉了 / ``False`` 本来就没记过（空操作）/ ``None`` 写不进去。

    ``now`` 同 :func:`refund_quota`：要传「这次计次用的那个时刻」，不能重新取钟，
    否则跨整点时退到的是下一个小时那一行。
    与 :func:`consume_hour` 对称：那边加一、没有行就插一行，这边减一、没有行就什么也不做。
    :func:`ensure_quota` 先记小时、再判当日，当日把这一次挡住时用它把这小时退回去——
    否则被日限挡下的请求照样吃掉本小时的额度，一小时里一次都跑不成。
    """
    user_id = user_id_of(user)
    if not user_id:
        return False
    target = ensure(engine)
    params = {
        "user_id": user_id,
        "usage_hour": usage_hour(now),
        "kind": str(kind),
    }
    try:
        with target.begin() as conn:
            return _give_back_hour(conn, params)
    except Exception as exc:  # noqa: BLE001 - 退不回去也不改业务结论，只在日志里点名
        LOGGER.warning("配额退款写入失败，本次不退：%s", type(exc).__name__)
        return None


def quota_message(kind: str, limit: int) -> str:
    """超限文案（原文固定）：次数写实际配额，默认 5 时就是「5/5」。"""
    label = KIND_LABELS.get(str(kind), str(kind))
    return f"今日{label}次数已用完（{limit}/{limit}），明日 00:00 重置；配置自己的模型 Key 可解除限制"


def hourly_message(kind: str, limit: int) -> str:
    """小时桶的超限文案：与日口径分开，「本小时」四个字是用户区分两个桶的唯一线索。"""
    label = KIND_LABELS.get(str(kind), str(kind))
    return f"本小时{label}次数已用完（{limit}/{limit}），下个整点重置；配置自己的模型 Key 可解除限制"


def ensure_quota(
    user: Any,
    kind: str,
    engine: Any = None,
    *,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """配额闸：超限抛 429（文案见 :func:`quota_message`），放行时已计一次。

    返回值是**这一次计次用的时刻**（``None`` = 这次没计次：自带 Key、免费期外、已订阅、
    或计次写不进去）。它必须在失败时原样交给 :func:`refund_quota` 的 ``now``：退款要退的是
    「这次扣掉的那一格」，自己重新取钟就会在跨整点时退到隔壁那行上去。

    整次判定只取一次钟（``now`` 缺省时在入口取一次当前时刻），本小时桶与当日桶、以及
    任何退款都用这同一个时刻——一次请求内的小时键只能算一次。

    调用点固定在「真正开始干活之前」：批量分析在标的校验通过之后、作业落库之前，
    选股在进入策略执行之前。计次必须在执行之前——放到执行之后，超限请求会先真跑一遍，
    额度就形同虚设。选股的策略解析在服务内部、排在这次计次之后，所以 400（策略或参数
    不合法）与 503（上游取数不可用）这两种「还没出结果就失败」的调用点要用
    :func:`refund_quota` 把这一次退回去，而不在接口层另抄一份解析口径。
    500（策略执行期抛出的未预期异常）不退：那是服务端自己的错，这一次照常算数。

    两个桶（本小时 / 当日）以「任一触顶即拦」为准，判定顺序是小时在前、当日在后：
    小时口径更紧，先判它才能让「本小时已用完」这句文案落到该落的地方。小时记上了而当日
    挡住时，那一次小时必须退回去——两张表要么都记、要么都不记。
    """
    user_id = user_id_of(user)
    if not user_id:
        return None
    counted_at = _as_utc(now)
    if own_key_configured(user_id, engine) is not False:
        return None
    if in_trial(user_id, now=counted_at, engine=engine) is not True:
        return None
    if subscribed(user_id, engine) is not False:
        return None
    hourly = hourly_limit_of(kind)
    hour_counted = consume_hour(user_id, kind, hourly, now=counted_at, engine=engine)
    if hour_counted is False:
        raise HTTPException(status_code=STATUS_QUOTA_EXCEEDED, detail=hourly_message(kind, hourly))
    if hour_counted is None:
        return None
    limit = limit_of(kind)
    if consume(user_id, kind, limit, now=counted_at, engine=engine) is not False:
        return counted_at
    # 日桶把这一次挡住时，上一步刚记上的那一小时要退回去：不退的话，被日限挡下的请求
    # 照样吃掉本小时的额度，用户在这个小时里一次都跑不成。退的是 `counted_at` 那一格。
    refund_hour(user_id, kind, now=counted_at, engine=engine)
    raise HTTPException(status_code=STATUS_QUOTA_EXCEEDED, detail=quota_message(kind, limit))


__all__ = [
    "BEIJING",
    "DEFAULT_DAILY_LIMIT",
    "DEFAULT_HOURLY_LIMIT",
    "DEFAULT_TRIAL_DAYS",
    "DDL",
    "HOURLY_LIMIT_KEYS",
    "KINDS",
    "KIND_ANALYSIS",
    "KIND_LABELS",
    "KIND_PICKER",
    "LIMIT_KEYS",
    "STATUS_QUOTA_EXCEEDED",
    "TABLE",
    "TABLE_HOURLY",
    "TRIAL_DAYS_KEY",
    "consume",
    "consume_hour",
    "ensure",
    "ensure_quota",
    "hourly_limit_of",
    "hourly_message",
    "in_trial",
    "limit_of",
    "own_key_configured",
    "quota_message",
    "refund_hour",
    "refund_quota",
    "registered_at",
    "reset_ready",
    "subscribed",
    "trial_days",
    "usage_date",
    "usage_hour",
    "used_in_hour",
    "used_today",
    "user_id_of",
]

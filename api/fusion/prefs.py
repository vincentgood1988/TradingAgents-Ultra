"""用户层功能开关端点：``GET /v1/fusion/prefs`` 读双层合并结果，``POST`` 写用户层。

开关双层模型（第 6.6 条）：

- **运营层**：``fusion_config``（全局单例，键仍在 ``fusion/config/registry.py`` 登记），
  决定该功能是否上线。运营层为关时功能整块不可见，用户层的「开」一律被忽略。
- **用户层**：``user_fusion_prefs``（按 ``user_id`` 独立），决定该用户是否启用。
  用户关闭只影响自己，不改动运营层，也不影响其他用户。
- **未配置语义**：两层都是「未设置即开启」，只有显式写成关才算关。当前没有运营端界面
  能设置这 9 个键，若按「未设置即关闭」取值，全新部署会把这些功能整块藏起来。
- **生效判定**：``effective = operator_enabled and user_enabled``（表达式不变，变的是
  两层「未设置」时的取值：由关改为开）。

同一张表里还有一组**通知开关**（``NOTIFY_EMAIL`` / ``NOTIFY_WECOM`` / ``NOTIFY_DINGTALK`` /
``NOTIFY_FEISHU``）：与 9 个功能键同表不同组，按通道分别开，关掉只影响推送、不影响事件落库。
通知键的运营层就是该通道「运营是否开放」（与 ``NotificationRouter.channel_states`` 同一份判定），
所以运营端关掉某通道后，用户层的「开」同样无效。

本文件只读写上面两层，**不碰** ``registry.frontend_visible``（维持 ``False``）。

:func:`merged_prefs` 是合并口径的**唯一出处**，消费方有两处：本文件的端点、放行门
``api/fusion/deps.py`` 的 ``ensure_module_effective``（用户层为关时 403）。
两处都读这份结果，前端只展示 ``effective``，谁都不再自行推导「运营 and 用户」。

拒绝口径（逐条实现，不静默）：

1. ``key`` 不在 :data:`PREF_KEYS`（9 个双层键 + 4 个通知键）白名单内 → 400；
2. 运营层为关 → 403，两类键的口径不同：
   功能键（9 个双层键）运营层为关时任何写入都 403（提示语含「运营端未开启该功能」）；
   通知键只拦「开」，关（``enabled`` 为假）永远放行，运营未开放该通道时「开」回 403
   （提示语说「未开放该通道」，不说「功能」）；
3. 未登录 → 401（沿用 ``require_user``，与其它 fusion 端点同一套依赖）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from api.database import ensure_user_fusion_prefs_schema
from fusion import db as fusion_db
from fusion.config import get_config

from .deps import require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/prefs", tags=["fusion-prefs"])

TABLE = "user_fusion_prefs"

#: 用户层读列：``key`` 是 MySQL 保留字，拼语句前一律加反引号。
USER_LAYER_COLUMNS = fusion_db.quote_columns(("key", "enabled"))

#: 同上，谓词里那一列（单列，走 ``quote_ident``）。
KEY_COLUMN = fusion_db.quote_ident("key")

#: 9 个双层键（7 个功能上线开关 + 闸门内 2 个）。顺序即前端展示顺序。
DOUBLE_LAYER_KEYS: tuple = (
    "FUSION_ENABLE_PICKER",
    "FUSION_ENABLE_LONGHUBANG",
    "FUSION_ENABLE_SECTOR",
    "FUSION_ENABLE_MACRO",
    "FUSION_ENABLE_NEWSFLOW",
    "FUSION_ENABLE_MONITOR",
    "FUSION_ENABLE_BATCH",
    "FUSION_ENABLE_TRADING",
    "FUSION_AUTO_EXECUTE",
)

#: 4 个用户通知开关：四个通道各一个独立开关，与 9 个功能双层键同表不同组。
#: 「按通道分别开」就是这四行：关掉邮件不影响企业微信，关掉一个不影响其它三个。
NOTIFY_KEYS: tuple = (
    "NOTIFY_EMAIL",
    "NOTIFY_WECOM",
    "NOTIFY_DINGTALK",
    "NOTIFY_FEISHU",
)

#: 通知键 → 通知通道（通道名与 ``fusion.adapters.notify_router.CHANNELS`` 同一套）。
NOTIFY_CHANNEL: Dict[str, str] = {
    "NOTIFY_EMAIL": "email",
    "NOTIFY_WECOM": "wecom",
    "NOTIFY_DINGTALK": "dingtalk",
    "NOTIFY_FEISHU": "feishu",
}

#: 用户偏好表接受的键全集：9 个功能双层键 + 4 个通知键。
PREF_KEYS: tuple = DOUBLE_LAYER_KEYS + NOTIFY_KEYS

#: key 非法时的拒绝口径（400，不静默忽略）。
KEY_POLICY = (
    "key 只接受 9 个双层开关（7 个功能上线开关 + 实盘交易通道 + 自动执行）"
    "与 4 个通知开关（邮件 / 企业微信 / 钉钉 / 飞书）"
)

#: 功能键运营层为关时的拒绝口径（403）；「运营端未开启」字样由前端直接上屏。
OPERATOR_POLICY = "运营端未开启该功能，用户层无法自行打开"

#: 通知键运营层为关（该通道运营未开放）时「开」的拒绝口径（403）。
#: 这里说「通道未开放」而不是「功能未开启」：两种键是两种东西，共用一句话会让人以为
#: 是功能开关没上线，而实际要等的是运营方把这个通道打开。
NOTIFY_OPERATOR_POLICY = "运营端未开放该通道，用户层无法自行打开"


class PrefUpdateRequest(BaseModel):
    """一次用户层写入；``key`` / ``enabled`` 故意声明为 Any，便于统一回 400 而非 422。"""

    key: Any = Field(default=None, description="开关键，必须是 9 个双层键或 4 个通知键之一")
    enabled: Any = Field(default=None, description="目标状态，布尔值")


def _ensure_schema(engine: Any = None) -> None:
    """按需建表；引擎默认取融合层当前引擎（测试可注入独立引擎）。"""
    ensure_user_fusion_prefs_schema(engine if engine is not None else fusion_db.get_engine())


def _operator_enabled(key: str) -> bool:
    """功能键的运营层取值：读运行期配置（覆盖层 + 声明式默认值，未配置即开启）。"""
    return bool(get_config().get_bool(key, True))


def _user_layer(user_id: str, engine: Any = None) -> Dict[str, bool]:
    """该用户的用户层开关；没有记录视为开（新表空数据即全开，不需要迁移）。"""
    _ensure_schema(engine)
    rows = fusion_db.fetch_all(
        f"SELECT {USER_LAYER_COLUMNS} FROM {TABLE} WHERE user_id = :user_id",
        {"user_id": str(user_id)},
        engine=engine,
    )
    return {str(row["key"]): bool(int(row["enabled"] or 0)) for row in rows}


def _notify_operator_enabled(key: str) -> bool:
    """通知键的运营层：该通道「运营是否开放」（与通知路由同一份判定）。"""
    from fusion.adapters.notify_router import NotificationRouter, channel_switched_on

    adapter = NotificationRouter.adapters[NOTIFY_CHANNEL[key]]
    return channel_switched_on(adapter.name, adapter.enable_key, get_config())


def _operator_layer(key: str) -> bool:
    """运营层取值：功能键读功能开关，通知键读该通道是否开放。"""
    if key in NOTIFY_KEYS:
        return _notify_operator_enabled(key)
    return _operator_enabled(key)


def _entry(key: str, user_layer: Dict[str, bool]) -> Dict[str, Any]:
    """单条合并结果：运营层 / 用户层 / 生效值三列并列，前端不再自行推导。"""
    operator = _operator_layer(key)
    user = bool(user_layer.get(key, True))
    return {
        "key": key,
        "operator_enabled": operator,
        "user_enabled": user,
        "effective": bool(operator and user),
    }


def merged_prefs(user_id: str, engine: Any = None) -> List[Dict[str, Any]]:
    """13 条合并结果：9 个功能双层键在前、4 个通知键在后（同表不同组，顺序固定）。"""
    user_layer = _user_layer(user_id, engine=engine)
    return [_entry(key, user_layer) for key in PREF_KEYS]


def write_user_pref(user_id: str, key: str, enabled: bool, engine: Any = None) -> Dict[str, Any]:
    """用户层 upsert；重复写同一键不报错，只更新状态与时间戳。"""
    _ensure_schema(engine)
    fusion_db.execute(
        fusion_db.upsert_sql(
            TABLE,
            ("user_id", "key", "enabled", "updated_at"),
            conflict_columns=("user_id", "key"),
            update_columns=("enabled", "updated_at"),
        ),
        {
            "user_id": str(user_id),
            "key": str(key),
            "enabled": 1 if enabled else 0,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
        engine=engine,
    )
    return _entry(key, _user_layer(user_id, engine=engine))


def _user_id(current_user: Any) -> str:
    return str(getattr(current_user, "id", "") or "")


@router.get("")
def read_prefs(current_user: Any = Depends(require_user)) -> List[Dict[str, Any]]:
    """当前用户的双层合并结果（恰好 13 条：9 个功能键 + 4 个通知键）。"""
    return merged_prefs(_user_id(current_user))


@router.post("")
def update_pref(
    request: PrefUpdateRequest,
    current_user: Any = Depends(require_user),
) -> Dict[str, Any]:
    """写用户层：白名单外 400，运营层不许的写入 403，写入成功后回读该条。"""
    key = request.key if isinstance(request.key, str) else None
    if key not in PREF_KEYS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=KEY_POLICY)
    if not isinstance(request.enabled, bool):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="enabled 只接受布尔值 true / false",
        )
    if key in NOTIFY_KEYS:
        # 通知键判的是「该通道运营是否开放」，与功能开关是两回事：关（enabled 为假）永远放行
        # ——运营没开这个通道时，用户对它的「关」本来无害且更安全，拦住只会让人关不掉一个
        # 从没开过的通道；开（enabled 为真）才需要该通道已开放。
        if request.enabled and not _notify_operator_enabled(key):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NOTIFY_OPERATOR_POLICY)
    elif not _operator_enabled(key):
        # 功能键的既有判定维持不变：运营层为关时用户层任何写入都 403（含关）。
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=OPERATOR_POLICY)
    return write_user_pref(_user_id(current_user), key, request.enabled)


def reset_user_pref(user_id: str, key: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    """删除一条用户层记录（回到「未设置 = 开」）；供测试与后续批次复用。"""
    _ensure_schema(engine)
    fusion_db.execute(
        f"DELETE FROM {TABLE} WHERE user_id = :user_id AND {KEY_COLUMN} = :key",
        {"user_id": str(user_id), "key": str(key)},
        engine=engine,
    )
    return _entry(key, _user_layer(user_id, engine=engine))


def _user_email(user_id: str, engine: Any = None) -> Optional[str]:
    """用户自己的登录邮箱；取不到返回 ``None``（读不到用户表也按取不到处理）。

    邮件告警「私发触发者本人」的收件人就是这一列，不是运营端那个全局收件箱。
    """
    try:
        rows = fusion_db.fetch_all(
            "SELECT email FROM users WHERE id = :user_id",
            {"user_id": str(user_id)},
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001 - 读不到用户资料不阻断告警落库
        logger.warning("读取用户邮箱失败，本轮按无个人收件人处理：%s", type(exc).__name__)
        return None
    if not rows:
        return None
    email = str(rows[0].get("email") or "").strip()
    return email or None


#: 用户级机器人地址所在列：与企业微信同一条加密路径（``user_llm_configs``）。
USER_WEBHOOK_COLUMNS: Dict[str, str] = {
    "dingtalk": "dingtalk_webhook_encrypted",
    "feishu": "feishu_webhook_encrypted",
}


def _user_webhook(user_id: str, channel: str, engine: Any = None) -> Optional[str]:
    """该用户自己的钉钉 / 飞书地址（解密后）；没填或读不到返回 ``None``。

    与 :func:`_user_email` 同一写法的原因一样：这是「私发触发者本人」的地址，空值必须
    变成「本次没有地址」，不能落成「没传覆盖」再回落到运营端。
    """
    column = USER_WEBHOOK_COLUMNS.get(channel)
    if not column:
        return None
    try:
        rows = fusion_db.fetch_all(
            f"SELECT {fusion_db.quote_ident(column)} FROM user_llm_configs WHERE user_id = :user_id",
            {"user_id": str(user_id)},
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001 - 读不到用户资料不阻断告警落库
        logger.warning(
            "读取用户 %s 机器人地址失败，本轮按未填写处理：%s", channel, type(exc).__name__
        )
        return None
    if not rows:
        return None
    encrypted = str(rows[0].get(column) or "").strip()
    if not encrypted:
        return None
    from api.services.auth_service import decrypt_secret_with_fallback

    # 用带默认密钥回退的版本：这两列可能在 TA_APP_SECRET_KEY 上线前就已加密，
    # 严格版会把老密文判成 None，进而无声回落到运营层地址。
    address = str(decrypt_secret_with_fallback(encrypted) or "").strip()
    return address or None


def notify_targets(user_id: str, engine: Any = None) -> Dict[str, Optional[str]]:
    """该用户本轮可以推送的通道 → 收件人 / 地址覆盖；一个通道都没开时返回空字典。

    只回答「这个人接受哪些通道、发给谁」：运营端是否上线该通道由通知路由自己判
    （``channel_states``），这里重复判一遍就等于把同一件事写两份。

    - 邮件：返回该用户自己的登录邮箱；没填就不收进结果（空值会回落运营端全局收件人）。
    - 钉钉 / 飞书：返回该用户自己的解密机器人地址（与本文件邮件同一写法）；没填时返回
      ``None`` —— 通知路由把 ``None`` 当「没传覆盖」，回落运营层地址。
    - 企业微信：仍是运营层地址，返回 ``None``。
    """
    user_layer = _user_layer(user_id, engine=engine)
    targets: Dict[str, Optional[str]] = {}
    for key in NOTIFY_KEYS:
        if not bool(user_layer.get(key, True)):
            continue
        channel = NOTIFY_CHANNEL[key]
        if channel == "email":
            email = _user_email(user_id, engine=engine)
            if email:
                targets[channel] = email
            continue
        if channel in USER_WEBHOOK_COLUMNS:
            targets[channel] = _user_webhook(user_id, channel, engine=engine)
            continue
        targets[channel] = None
    return targets

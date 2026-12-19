"""下单与审计落库：闸门判定 → 通道调用 → ``fusion_trade_log`` / ``fusion_position``。

三层职责固定分层，便于逐层替换：

1. :mod:`fusion.trading.gates` 出判定（纯函数，不碰库、不碰通道）；
2. :mod:`fusion.trading.broker` 出通道（模拟盘 / MiniQMT，9 方法一致）；
3. 本文件负责编排：取当日台账 → 判闸门 → 下委托 → 落审计 → 同步持仓。

铁律（四条）：

- 任何拒单都落 ``fusion_trade_log``（``status='rejected'`` + 写明闸门 + 闸门快照），不静默放行；
- 默认配置（``FUSION_ENABLE_TRADING=true``）下闸门放行，实际的真实委托还受运行模式（``FUSION_TRADE_MODE``）约束；
- 实盘依赖缺失时由 :func:`broker.build_broker` 降级模拟盘，并把原因放到 ``notice`` 里；
- 实盘依赖在、券商却连不上时不降级：``notice.code == broker_connect_failed`` 时账户快照、下单、
  撤单三个入口都如实报 503「实盘不可用」，不下单也不假装通道接受；
- 用哪家券商、它的客户端目录只认运营端配置（:func:`broker_choice`），下单路径不另抄一份默认值。
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional

from fastapi import HTTPException, status as http_status

from fusion.config import runtime as fusion_runtime
from fusion.monitor.watch import base_positions, normalize_symbol
from fusion.portfolio import job as portfolio_job

from . import audit
from .broker import (
    BROKER_CONNECT_FAILED,
    BROKERS,
    DEFAULT_BROKER,
    BrokerError,
    OPEN_STATUSES,
    SIM_INITIAL_CASH,
    STATUS_FILLED,
    STATUS_PARTIAL,
    build_broker,
)
from .gates import LOT_SIZE, describe, evaluate, state_from_config

logger = logging.getLogger(__name__)

#: 委托列表默认与最大条数。
DEFAULT_TRADE_LIMIT = 50
MAX_TRADE_LIMIT = 200

#: 委托有效期与交易时段（仅展示，实际撮合由券商通道决定）。
ORDER_VALIDITY = "当日有效"
TRADING_SESSIONS = "09:30-11:30 / 13:00-15:00"

#: 买卖方向与价格类型白名单。
SIDES = ("buy", "sell")
PRICE_TYPES = ("limit", "market")

#: 市价单取实时价的通道：与跟踪看板同一个底座方法，不新接数据源。
REALTIME_QUOTE_METHOD = "get_realtime_quotes"

#: 运营端「券商通道」两项（``admin/sysconfig.py`` 里登记的键）：用哪家券商、它的客户端数据目录。
BROKER_NAME_KEY = "BROKER_NAME"
BROKER_BASE_URL_KEY = "BROKER_BASE_URL"

#: 复盘因果键（``report_id`` / ``pool_id``）的后端反查时间窗，单位自然日。
#: §13.1 D-7 定稿：前端不传因果键，下单成功时后端按 ``user_id + symbol`` 反查最近一条分析
#: 报告补上（见 :func:`_fill_causal_keys`）。窗口取 7 天：既覆盖「看完报告隔几日才手动下单」
#: 的真实链路，又不至于把早已过期的旧报告错认成本单来源——因果键指错比指空更有害，复盘会
#: 把错误的论据算进归因。窗口写死为常量、不做成可配置：同一笔单在任何配置下溯源口径一致。
CAUSAL_LOOKBACK_DAYS = 7

#: 分析报告表（底座表）与候选池表（选股写入）。这里各声明一份真实表名而不从复盘 / 选股模块
#: 导入：复盘模块反向依赖本模块（``fusion.review.snapshot`` 导入 ``trading.audit``），
#: 本模块不能再反向导入它，否则成环；选股模块也未在本模块的依赖里。
REPORT_TABLE = "reports"
POOL_TABLE = "fusion_stock_pool"


def broker_choice() -> Dict[str, str]:
    """运营端配的券商与客户端目录：账户、下单、撤单三条路都从这里取，全仓只有这一处口径。

    读的是运行期配置入口 :func:`fusion.config.runtime.runtime_value`（四层回落：运营端落库值 →
    ``fusion_config`` 覆盖层 → 环境变量 → 这里的默认值），结果进 TTL 缓存：同一进程里连续下单
    命中缓存，不在每笔委托的路径上重新打一次库；运营端保存后 ``invalidate_cache`` 立即作废，
    下一笔委托就按新值走。

    ``allow_empty=True`` 是这里的关键：空串算**显式取值**，不再被当成「没配」。三种情形因此分开：

    - 从没配过 → 出厂券商与它声明的默认目录（与配置页回显的那一项一致）；
    - 运营把券商清空 → 空串原样交出去，``build_broker`` 据此降级 ``broker_unknown``；
      这一格不能用 ``or DEFAULT_BROKER`` 兜底，兜底会把「没选」静默变成「选了出厂那家」；
    - 配了别家 / 自定义目录 → 那一家、那个目录。
    """
    name = fusion_runtime.runtime_value((BROKER_NAME_KEY,), DEFAULT_BROKER, allow_empty=True)
    base_url = fusion_runtime.runtime_value(
        (BROKER_BASE_URL_KEY,), BROKERS[DEFAULT_BROKER]["base_url"], allow_empty=True
    )
    return {"broker_name": name, "base_url": base_url}


#: 模拟盘初始资金的合法口径：正的有限数。0、负数、NaN、±inf 一律不接。
_SIM_CAPITAL_REASON = "模拟盘初始资金必须是大于 0 的有限数（元）"


def _unprocessable(detail: str) -> HTTPException:
    """写入值本身不合法：422 而不是 400 —— 400 留给「这单参数不对」的下单路径。"""
    return HTTPException(status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _as_float(value: Any) -> float:
    """数值归一：非数字、NaN、正负无穷一律落成 ``0.0``，绝不让非有限值往下游走。

    非有限值是「取不到值」的一种：``float("nan")`` / ``float("inf")`` 都能通过 ``float()``，
    而它们一旦进了风控金额或审计行，pymysql 会拒绝绑定（``nan can not be used with MySQL``），
    拒单审计整条写不进去。这里统一按「没有值 / 0」处理，与 ``_has_protection_price`` 的
    有限性口径一致，调用方不必各自再判一次。
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _as_int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _quote_code(symbol: Any) -> str:
    """行情字典的键归一：按 6 位代码比对，兼容 ``600519`` / ``600519.SH`` / ``SH600519``。"""
    text = str(symbol or "").strip().upper()
    digits = "".join(ch for ch in text if ch.isdigit())
    return digits[:6] if len(digits) >= 6 else text


def realtime_price(symbol: str) -> Optional[float]:
    """取该标的实时价作市价单的风控参考价；取不到就返回 ``None``，绝不回落到任何默认价。

    通道与跟踪看板同一处（``route_to_vendor("get_realtime_quotes", symbols)``），
    行情字段同为 ``price``；任何异常（通道不可用、返回非 JSON、标的缺席）都算取不到。
    """
    code = normalize_symbol(symbol) or str(symbol or "").strip()
    if not code:
        return None
    from tradingagents.dataflows.interface import route_to_vendor

    try:
        payload = route_to_vendor(REALTIME_QUOTE_METHOD, [code])
    except Exception as exc:  # 通道不可用即「取不到」，交给调用方拒单
        logger.warning("市价单取 %s 实时价失败：%s", code, type(exc).__name__)
        return None
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "ignore")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            logger.warning("市价单取 %s 实时价的返回不是 JSON，按取不到处理", code)
            return None
    if not isinstance(payload, Mapping):
        return None
    quote = payload.get(code)
    if quote is None:
        for key, value in payload.items():
            if _quote_code(key) == _quote_code(code):
                quote = value
                break
    if not isinstance(quote, Mapping):
        return None
    price = _as_float(quote.get("price"))
    return price if price > 0 else None


def _is_market_order(order: Mapping[str, Any]) -> bool:
    """价格类型按市价判定的唯一口径：大小写与两侧空格都不影响。"""
    return str(order.get("price_type") or "limit").strip().lower() == "market"


def _risk_price(order: Mapping[str, Any]) -> float:
    """计价用哪一档价：市价单只认实时参考价 ``risk_price``，限价单按委托价。"""
    if _is_market_order(order):
        return _as_float(order.get("risk_price"))
    return _as_float(order.get("price"))


#: 市价单无保护价时的拒单文案：说清是保护价缺失，不读成行情不可用。
_PROTECTION_PRICE_MISSING = (
    "市价单保护价缺失：未取得大于 0 的有限风控参考价（空值、0 或非数字），已拒单，"
    "不向撮合通道送出 0 价委托"
)


def _has_protection_price(price: float) -> bool:
    """保护价必须是大于 0 的有限数：0、负数、NaN、无穷大都不算。"""
    return math.isfinite(price) and price > 0


def _snapshot(decision: Any = None) -> str:
    from fusion import db as fusion_db

    return fusion_db.dump_json(decision.as_dict() if decision is not None else {})


def _token_or_none(raw: Any) -> Optional[str]:
    """二次确认令牌归一：没传、空串、全空白都落成 ``NULL``，只有真填了才留令牌。

    唯一索引不约束 ``NULL``、却约束空串：缺省令牌落成空串时，第二条没有令牌的委托
    （自动单、前端未传 token 的拒单行）就撞 1062，那一行审计整条写不进去。
    ``token_used`` 对空值的口径不变（空即「没用过」），调用方不必跟着改。
    """
    text = str(raw or "").strip()
    return text or None


def _draft_order(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """按请求原样取值：参数不合法时，记录里也要能看出用户提交的是什么。"""
    return {
        "symbol": normalize_symbol(payload.get("symbol")) or str(payload.get("symbol") or "").strip(),
        "side": str(payload.get("side") or "").strip().lower(),
        "qty": _as_int(payload.get("qty")),
        "price": _as_float(payload.get("price")),
        "price_type": str(payload.get("price_type") or "limit").strip().lower(),
        "source": str(payload.get("source") or "manual").strip().lower(),
        "confirm_token": _token_or_none(payload.get("confirm_token")),
        "watch_id": payload.get("watch_id"),
        "event_id": payload.get("event_id"),
        "report_id": payload.get("report_id"),
        "pool_id": payload.get("pool_id"),
    }


def _lookback_start() -> datetime:
    """反查时间窗的起点：当前 UTC 时刻往前 :data:`CAUSAL_LOOKBACK_DAYS` 天。

    ``reports.created_at`` 是 ``DATETIME(6)``，写入方（``api.services.report_service``）落的是
    UTC 墙上时间；这里给一个去时区的 UTC 时刻，与它同一口径比较。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=CAUSAL_LOOKBACK_DAYS)


def _safe_lookup(sql: str, params: Mapping[str, Any], engine: Any) -> Optional[Dict[str, Any]]:
    """读一张可能尚不存在的表：缺表 / 缺列按「查不到」处理，返回 ``None``，不抛异常。

    反查只是补因果键的兜底，绝不能因为底座报告表还没建就让一笔正常委托下不出去
    （只建了交易表的部署与测试库就是这样）。
    """
    from fusion import db as fusion_db

    try:
        return fusion_db.fetch_one(sql, params, engine=engine)
    except Exception as exc:  # 表未建、列缺失都退化为「查不到」，不阻断下单
        logger.warning("因果键反查跳过（%s）：%s", type(exc).__name__, sql.split(" WHERE ")[0][:80])
        return None


def _recent_report_id(user_id: str, symbol: str, engine: Any) -> Optional[str]:
    """按 ``user_id + symbol`` 反查时间窗内最近一条分析报告的 id；查不到返回 ``None``。"""
    row = _safe_lookup(
        f"SELECT id FROM {REPORT_TABLE} WHERE user_id = :user_id AND symbol = :symbol "
        f"AND created_at >= :start ORDER BY created_at DESC LIMIT 1",
        {"user_id": str(user_id), "symbol": symbol, "start": _lookback_start()},
        engine,
    )
    report_id = (row or {}).get("id")
    return str(report_id) if report_id is not None else None


def _recent_pool_id(symbol: str, engine: Any) -> Optional[int]:
    """按 ``symbol`` 反查时间窗内最近一条候选池记录的自增 id；查不到返回 ``None``。

    候选池表（``fusion_stock_pool``）没有 ``user_id`` 列——它是全用户共享的策略产出，
    所以这一格只按标的与时间窗取，用户维度不参与。
    """
    row = _safe_lookup(
        f"SELECT id FROM {POOL_TABLE} WHERE symbol = :symbol AND created_at >= :start "
        f"ORDER BY id DESC LIMIT 1",
        {"symbol": symbol, "start": _lookback_start()},
        engine,
    )
    pool_id = (row or {}).get("id")
    return int(pool_id) if pool_id is not None else None


def _fill_causal_keys(user_id: str, order: Dict[str, Any], engine: Any) -> None:
    """下单成功时补齐复盘因果键：payload 传了就以 payload 为准，没传才按时间窗反查兜底。

    就地改写 ``order``，且只补两格为 ``None`` 的值：① 已有 payload 传值的优先（向后兼容，
    将来前端真带上时不会被反查覆盖）；② 反查不到时保持 ``None``，绝不拿「最像的一条」顶替——
    因果键是复盘归因的论据来源，指错比指空更有害。口径见 §13.1 D-7。
    """
    symbol = str(order.get("symbol") or "")
    if order.get("report_id") is None:
        order["report_id"] = _recent_report_id(user_id, symbol, engine)
    if order.get("pool_id") is None:
        order["pool_id"] = _recent_pool_id(symbol, engine)


def _position_name(symbol: str, engine: Any) -> Optional[str]:
    """成交落 ``fusion_position`` 前按代码反查名称；查不到返回 ``None``，绝不阻断下单。

    反查只读本地快照表（与持仓同步共用 :func:`api.services.portfolio_import_service.lookup_security_names`）；
    该函数自己吞掉查库异常并记日志，这里再兜一层导入失败，保证名称问题不影响成交事实。
    """
    try:
        from api.services.portfolio_import_service import lookup_security_names

        names = lookup_security_names([symbol], db=engine)
    except Exception as exc:  # 名称是补充信息，不能把成交变成失败
        logger.warning("成交后反查标的名称失败：symbol=%s %s: %s", symbol, type(exc).__name__, exc)
        return None
    return names.get(normalize_symbol(symbol))


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=detail)


def _forbidden(detail: str) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=detail)


def _unavailable(detail: str) -> HTTPException:
    """实盘不可用：503 而不是 400，前端据此显示「通道不可用」而不是「这单参数不对」。"""
    return HTTPException(status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)


def _trade_channel_mode(is_sim: Any) -> str:
    """审计行的 ``is_sim`` → 通道模式：真值（含空值）走模拟盘，只有显式假值才走实盘。

    ``is_sim`` 是数据库里的 ``INTEGER`` 0/1，也允许为空（老行没写这一列）：空值按模拟盘处理，
    与建表默认值一致。判据必须是真值，不是 ``is False`` 身份比较——``0`` 与 ``False`` 在真值上
    同类，但身份比较只认 ``False`` 这个单例，库里读出的 ``0`` 会被错判成「不是实盘」。
    """
    if is_sim is None or is_sim == "":
        return "sim"
    return "sim" if bool(is_sim) else "live"


def _connect_failed_reason(notice: Mapping[str, Any]) -> str:
    """``notice`` 说「实盘连不上」时返回要上屏的原因，否则返回空串。

    账户、下单、撤单三个入口共用这一处判定：只认 ``degraded`` + ``broker_connect_failed``
    这一个组合，其余降级码（``broker_unknown`` / ``xtquant_unavailable``）仍走模拟盘。
    """
    if notice.get("degraded") and notice.get("code") == BROKER_CONNECT_FAILED:
        return str(notice.get("message") or "券商连接失败，实盘不可用")
    return ""


class TradingService:
    """交易通道编排：账户快照、下单、撤单；引擎可注入，测试用临时库。"""

    def __init__(self, engine: Any = None) -> None:
        self.engine = engine

    # ---------------------------------------------------------------- 模拟盘资金

    def sim_capital(self, user_id: str) -> Dict[str, Any]:
        """当前用户的模拟盘初始资金；没设置过就答出厂默认值，且 ``is_default=True``。

        读不到行**不是**错误：新用户第一次进交易页就在这一态，接口要回 200 + 默认值，
        让页面直接把「出厂 100 万」显示出来并允许改，而不是先给一个 404 让人以为功能坏了。

        SQL 只按 ``user_id`` 取，且 ``user_id`` 只来自当前登录用户（调用方从
        ``require_user`` 取），不从请求体、不从查询参数取 —— 少一条过滤就是「全局模拟账户」。
        """
        audit.ensure_schema(self.engine)
        from fusion import db as fusion_db

        row = fusion_db.fetch_one(
            f"SELECT initial_cash FROM {audit.SIM_ACCOUNT_TABLE} WHERE user_id = :user_id",
            {"user_id": str(user_id)},
            engine=self.engine,
        )
        stored = (row or {}).get("initial_cash")
        if row is None or stored is None:
            return {"initial_cash": SIM_INITIAL_CASH, "is_default": True}
        return {"initial_cash": float(stored), "is_default": False}

    def save_sim_capital(self, user_id: str, initial_cash: Any) -> Dict[str, Any]:
        """写入该用户的模拟盘初始资金，再回读同一份（调用方据此回显，不信本地值）。

        冲突判定列就是主键 ``user_id``：同一用户重复保存只改那一行，不会长出新行，也不会
        碰到别人的行。非法值（非数字、0、负数、NaN、±inf）在这里拦下并答 422：
        落一个非有限的资金进库，后面每次算可用资金都会变成 NaN，页面显示与风控金额一起坏掉。
        """
        value = _as_float(initial_cash)
        # 口径与「保护价」无关，只管本表的资金：正的有限数。``_as_float`` 已把非数字与
        # NaN/±inf 折成 0，这里再判一次有限性是为了不依赖那一步的实现细节。
        if not math.isfinite(value) or value <= 0:
            raise _unprocessable(_SIM_CAPITAL_REASON)
        audit.ensure_schema(self.engine)
        from fusion import db as fusion_db

        fusion_db.execute(
            fusion_db.upsert_sql(
                audit.SIM_ACCOUNT_TABLE,
                audit.SIM_ACCOUNT_COLUMNS,
                conflict_columns=("user_id",),
                update_columns=("initial_cash", "updated_at"),
            ),
            {
                "user_id": str(user_id),
                "initial_cash": value,
                "updated_at": fusion_db.now_iso(),
            },
            engine=self.engine,
        )
        return self.sim_capital(user_id)

    # ---------------------------------------------------------------- 台账读取

    def _cash(self, user_id: str) -> float:
        """模拟盘可用资金：该用户的初始资金 - 成交买入 + 成交卖出（真实资金只在券商侧）。

        初始资金取 :meth:`sim_capital`（用户在交易页自己设的那份，未设置即出厂默认），
        所以三个 ``build_broker(cash=...)`` 调用点拿到的都是本用户的钱，不是全局常量。
        """
        initial = float(self.sim_capital(user_id)["initial_cash"])
        audit.ensure_schema(self.engine)
        from fusion import db as fusion_db

        row = fusion_db.fetch_one(
            "SELECT COALESCE(SUM(CASE WHEN side = 'buy' THEN amount ELSE -amount END), 0) AS net "
            "FROM fusion_trade_log WHERE user_id = :user_id AND is_sim = 1 "
            "AND status IN ('filled', 'partially_filled')",
            {"user_id": str(user_id)},
            engine=self.engine,
        )
        return round(initial - float((row or {}).get("net") or 0.0), 2)

    def _positions(self, user_id: str) -> List[Dict[str, Any]]:
        rows = portfolio_job.list_positions(user_id, status="holding", engine=self.engine)
        items: List[Dict[str, Any]] = []
        for row in rows:
            quantity = _as_int(row.get("quantity"))
            if quantity <= 0:
                continue
            cost = _as_float(row.get("cost_price"))
            items.append(
                {
                    "symbol": row.get("symbol"),
                    "quantity": quantity,
                    "can_sell": _as_int(row.get("can_sell")),
                    "cost_price": cost,
                    "last_price": _as_float(row.get("current_price")) or cost,
                    "market_value": round(quantity * (_as_float(row.get("current_price")) or cost), 2),
                }
            )
        return items

    def _total_assets(
        self, user_id: str, positions: Optional[List[Dict[str, Any]]] = None
    ) -> float:
        """总资产 = 现金 + 持仓市值；``positions`` 传入现成快照时不再重复读持仓。"""
        cash = self._cash(user_id)
        items = self._positions(user_id) if positions is None else positions
        market_value = sum(item["market_value"] for item in items)
        return round(cash + market_value, 2)

    def _sellable(self, user_id: str, symbol: str) -> int:
        """可卖数量：融合持仓按 T+1 刷新，底座导入持仓按 ``available_position`` 取大者。"""
        code = normalize_symbol(symbol)
        sellable = 0
        row = portfolio_job.position(user_id, code, engine=self.engine)
        if row:
            quantity = _as_int(row.get("quantity"))
            can_sell = _as_int(row.get("can_sell"))
            bought_on = str(row.get("buy_date") or "")
            if bought_on and bought_on < audit.market_day():
                can_sell = quantity
            sellable = max(sellable, can_sell)
        for item in base_positions(user_id, engine=self.engine):
            if normalize_symbol(item.get("symbol")) == code:
                sellable = max(sellable, _as_int(item.get("available_position")))
        return sellable

    # ---------------------------------------------------------------- 账户快照

    def account(self, user_id: str, limit: int = DEFAULT_TRADE_LIMIT) -> Dict[str, Any]:
        """账户快照 + 九道闸门状态 + 当日台账 + 最近委托；页面一次请求渲染整页。"""
        state = state_from_config()
        totals = audit.day_totals(user_id, engine=self.engine)
        positions = self._positions(user_id)
        holdings = {item["symbol"]: {"symbol": item["symbol"], "quantity": item["quantity"],
                                     "cost_price": item["cost_price"], "last_price": item["last_price"]}
                    for item in positions}
        chosen = broker_choice()
        built = build_broker(
            "live" if state["mode"] == "live" and state["live_enabled"] else "sim",
            account_id=str(user_id),
            cash=self._cash(user_id),
            positions=holdings,
            broker_name=chosen["broker_name"],
            base_url=chosen["base_url"],
        )
        unreachable = _connect_failed_reason(built["notice"])
        if unreachable:
            # 账户快照读的是券商侧真实资金：连不上就没有真实数字可给。如实报不可用，
            # 不拿 0 值顶（那会把「不知道」画成「没钱」），也不让通用 500 盖掉这句原因。
            raise _unavailable(unreachable)
        account_info = built["broker"].get_account_info()
        account_info["market_value"] = round(sum(item["market_value"] for item in positions), 2)
        account_info["total_assets"] = round(account_info["cash"] + account_info["market_value"], 2)
        account_info["position_count"] = len(positions)
        trades = audit.list_trades(
            user_id, limit=max(1, min(int(limit), MAX_TRADE_LIMIT)), engine=self.engine
        )
        auto_limit = int(state["daily_order_limit"])
        return {
            "status": "success",
            "user_id": str(user_id),
            "module_enabled": bool(state["live_enabled"]),
            "auto_enabled": bool(state["auto_execute"]),
            "live_enabled": bool(state["live_enabled"]),
            "mode": built["mode"],
            "is_sim": bool(built["is_sim"]),
            "account": account_info,
            "positions": positions,
            "limits": {
                "max_order": float(state["max_order"]),
                "max_daily": float(state["max_daily"]),
                "position_pct_max": float(state["position_pct_max"]),
                "daily_order_limit": auto_limit,
                "auto_orders_used": totals["auto_orders"],
                "auto_orders_left": max(0, auto_limit - totals["auto_orders"]),
                "today_amount": totals["amount"],
                "today_orders": totals["total"],
            },
            "gates": describe(state),
            "notice": built["notice"],
            "order_validity": ORDER_VALIDITY,
            "sessions": TRADING_SESSIONS,
            "trades": trades,
            "count": len(trades),
        }

    # ---------------------------------------------------------------- 下单

    def submit(self, user_id: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """下单：先做参数与台账准备，再过九道闸门，最后落审计并同步持仓。"""
        order = self._normalize_order(user_id, payload)
        state = state_from_config()
        totals = audit.day_totals(user_id, engine=self.engine)
        # 一次下单只取一次持仓快照：闸门算总资产与构造下单上下文共用它，两次读之间的
        # TOCTOU 窗口因此不存在（两者看到的是同一批持仓）。
        positions = self._positions(user_id)
        context = {
            "today_amount": totals["amount"],
            "auto_orders_today": totals["auto_orders"],
            "total_assets": self._total_assets(user_id, positions=positions),
            "watch_auto_execute": payload.get("watch_auto_execute", True),
            "confirm_token_used": audit.token_used(str(order.get("confirm_token") or ""), engine=self.engine),
        }
        decision = evaluate(order, state, context)
        if not decision.allowed:
            self._reject(user_id, order, decision, decision.reason)
            raise _forbidden(decision.reason)

        if order["side"] == "sell":
            sellable = self._sellable(user_id, order["symbol"])
            if sellable < decision.qty:
                reason = "T+1 限制：可卖数量为 {} 股，本次卖出 {} 股".format(sellable, decision.qty)
                self._reject(user_id, order, decision, reason)
                raise _bad_request(reason)

        chosen = broker_choice()
        built = build_broker(
            decision.mode,
            account_id=str(user_id),
            cash=self._cash(user_id),
            positions={item["symbol"]: item for item in positions},
            broker_name=chosen["broker_name"],
            base_url=chosen["base_url"],
        )
        unavailable = _connect_failed_reason(built["notice"])
        if unavailable:
            # 券商连不上：不降模拟盘、不换通道，也不把委托送进这个通道——先拒单留痕再报不可用。
            self._reject(user_id, order, decision, unavailable)
            raise _unavailable(unavailable)
        channel = built["broker"]
        try:
            result = self._place(user_id, channel, order, decision.qty)
        except BrokerError as exc:
            self._reject(user_id, order, decision, "通道拒单：{}".format(exc))
            raise _bad_request("通道拒单：{}".format(exc)) from exc

        status = str(result.get("status") or "submitted")
        filled = status in (STATUS_FILLED, STATUS_PARTIAL)
        amount = round(decision.qty * _risk_price(order), 2)
        # §13.1 D-7：前端不传因果键，下单成功时后端按 user_id + symbol + 时间窗反查兜底，
        # 让 fusion_trade_log 的 report_id / pool_id 有生产者（此前恒空）。
        # 反查只是补因果键的兜底：走到这里单已经发出去（可能已成交），这一步失败不能让
        # 审计落库缺席、把用户看到的成功变成 500。异常留 warning 后按「查不到」继续，
        # 因果键恢复成调用前的值（payload 传了的保留、没传的仍是 None），不拿猜的值顶替。
        report_id_before = order.get("report_id")
        pool_id_before = order.get("pool_id")
        try:
            _fill_causal_keys(str(user_id), order, self.engine)
        except Exception as exc:  # noqa: BLE001 - 已成交的单不能因反查失败丢审计
            order["report_id"] = report_id_before
            order["pool_id"] = pool_id_before
            logger.warning(
                "因果键反查失败，按未查到落库：user_id=%s symbol=%s %s: %s",
                user_id,
                order.get("symbol"),
                type(exc).__name__,
                exc,
            )
        trade_id = audit.record(
            {
                "user_id": str(user_id),
                "symbol": order["symbol"],
                "side": order["side"],
                "qty": decision.qty,
                # 委托价按用户原样落库（市价单就是 0 或空），风控参考价另记在闸门快照里
                "price": float(order["price"]),
                "price_type": order.get("price_type"),
                "amount": amount,
                "status": status,
                "order_id": result.get("order_id"),
                "is_sim": bool(built["is_sim"]),
                "watch_id": order.get("watch_id"),
                "event_id": order.get("event_id"),
                "source": order["source"],
                "report_id": order.get("report_id"),
                "pool_id": order.get("pool_id"),
                "confirm_token": order.get("confirm_token"),
                "gate_snapshot": _snapshot(decision),
                "error_msg": None,
            },
            engine=self.engine,
        )
        if filled:
            self._apply_fill(user_id, order, decision.qty, _risk_price(order))
        return {
            "status": "success",
            "trade": audit.get_trade(trade_id, user_id, engine=self.engine),
            "gate": decision.as_dict(),
            "notice": built["notice"],
        }

    def submit_from_event(
        self,
        user_id: str,
        event: Mapping[str, Any],
        watch: Mapping[str, Any],
        price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """盯盘事件 → 自动单：按闸门⑦ 折算股数，再走与人工单同一套 ⑤~⑨ 判定。

        买入按「单标的仓位上限」折算（标的 ``position_size_pct`` 与全局上限取小），
        卖出按当日可卖数量下单；自动开关关闭时这里只会得到一次拒单审计，不发委托。
        """
        symbol = normalize_symbol(event.get("symbol") or watch.get("symbol"))
        if not symbol:
            raise _bad_request("自动单缺少标的")
        trigger_price = price if price is not None else event.get("price")
        price_value = _as_float(trigger_price)
        if price_value <= 0:
            raise _bad_request("自动单缺少有效的触发价格")
        trigger = str(event.get("trigger_type") or "").strip().lower()
        side = "sell" if trigger in ("take_profit", "stop_loss") else "buy"
        state = state_from_config()
        watch_pct = _as_float(watch.get("position_size_pct")) or float(state["position_pct_max"])
        pct = min(watch_pct, float(state["position_pct_max"]))
        if side == "buy":
            budget = self._total_assets(user_id) * pct / 100.0
            qty = int(budget / price_value / LOT_SIZE) * LOT_SIZE
        else:
            qty = self._sellable(user_id, symbol)
        if qty <= 0:
            raise _bad_request("自动单可下单股数为 0（仓位上限或可卖数量不足）")
        return self.submit(
            user_id,
            {
                "symbol": symbol,
                "side": side,
                "qty": qty,
                "price": price_value,
                "price_type": "limit",
                "source": "auto",
                "watch_id": watch.get("id"),
                "event_id": event.get("id"),
                "watch_auto_execute": bool(watch.get("auto_execute")),
            },
        )

    def _place(
        self,
        user_id: str,
        channel: Any,
        order: Mapping[str, Any],
        qty: int,
    ) -> Dict[str, Any]:
        """市价单也带价给通道：A 股撮合需要保护价，这里用刚取到的实时参考价。

        出口处的保护价判断是**出服务前的最后一道安全网**，且对**所有价格类型**判定，不是主判据：
        正常路径上 :meth:`_normalize_order` 已保证市价单必然带大于 0 的 ``risk_price``
        （``realtime_price`` 取不到就在那里拒单）、限价单必然带大于 0 的委托价，
        所以当前调用链上这里不会触发。
        保留它是因为交易链路不允许 0 价委托出现在任何路径上：将来新增的调用点
        （自动单、批量单、外部对接）一旦绕开校验，0 价、NaN 价或无穷价委托也到不了撮合通道——别当死代码删掉。

        触发时与其余参数校验同一口径：走 :meth:`_invalid` 拒单，本次拒单同样留一条
        ``status='rejected'`` 审计，``buy_stock`` / ``sell_stock`` 一次都不调用。
        """
        price = _risk_price(order)
        price_type = str(order.get("price_type") or "limit")
        if not _has_protection_price(price):
            raise self._invalid(user_id, order, _PROTECTION_PRICE_MISSING)
        if order["side"] == "buy":
            return channel.buy_stock(order["symbol"], qty, price, price_type=price_type)
        return channel.sell_stock(order["symbol"], qty, price, price_type=price_type)

    def _invalid(self, user_id: str, order: Mapping[str, Any], detail: str) -> HTTPException:
        """参数校验失败同样留一条拒单，再抛原来的 400。"""
        self._reject(user_id, order, None, detail)
        return _bad_request(detail)

    def _normalize_order(self, user_id: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        order = _draft_order(payload)
        if not order["symbol"]:
            raise self._invalid(user_id, order, "标的不能为空")
        if order["side"] not in SIDES:
            raise self._invalid(user_id, order, "方向只能是买入或卖出")
        if order["qty"] <= 0:
            raise self._invalid(user_id, order, "数量必须大于 0")
        if order["qty"] % LOT_SIZE:
            raise self._invalid(user_id, order, "数量需为 {} 股的整数倍".format(LOT_SIZE))
        # 限价单的价格口径与保护价同一份实现：必须「有限且大于 0」。
        # NaN / 无穷大在这里就要被拒——NaN 与 0 比较恒为假，放过去会一路连累风控金额。
        if order["price_type"] != "market" and not _has_protection_price(order["price"]):
            raise self._invalid(user_id, order, "价格必须大于 0")
        if order["price_type"] not in PRICE_TYPES:
            raise self._invalid(user_id, order, "价格类型只能是限价或市价")
        if order["price_type"] == "market":
            reference = realtime_price(order["symbol"])
            if reference is None:
                raise self._invalid(
                    user_id,
                    order,
                    "市价单实时行情不可用，无法取得该标的的实时价来计算风控金额，已拒单"
                    "（不按 0、上次价或昨收价兜底）",
                )
            order["risk_price"] = reference
        if order["source"] not in ("manual", "auto"):
            raise self._invalid(user_id, order, "委托来源只能是手动或自动")
        return order

    def _reject(self, user_id: str, order: Mapping[str, Any], decision: Any, reason: str) -> None:
        """拒单同样落审计：状态 ``rejected`` + 拒单原因 + 完整闸门快照。"""
        try:
            audit.record(
                {
                    "user_id": str(user_id),
                    "symbol": order.get("symbol"),
                    "side": order.get("side"),
                    "qty": _as_int(order.get("qty")),
                    "price": _as_float(order.get("price")),
                    "price_type": order.get("price_type"),
                    "amount": round(_as_int(order.get("qty")) * _risk_price(order), 2),
                    "status": "rejected",
                    "order_id": None,
                    "is_sim": True,
                    "watch_id": order.get("watch_id"),
                    "event_id": order.get("event_id"),
                    "source": order.get("source") or "manual",
                    "report_id": order.get("report_id"),
                    "pool_id": order.get("pool_id"),
                    "confirm_token": order.get("confirm_token"),
                    "gate_snapshot": _snapshot(decision),
                    "error_msg": reason,
                },
                engine=self.engine,
            )
        except Exception as exc:  # 审计写失败不能把拒单变成 500
            logger.warning("拒单审计落库失败：%s: %s", type(exc).__name__, exc)

    def _apply_fill(self, user_id: str, order: Mapping[str, Any], qty: int, price: float) -> None:
        """成交后同步 ``fusion_position``：买入加权成本记可卖 0（T+1），卖出回写盈亏。"""
        symbol = str(order["symbol"])
        try:
            if order["side"] == "buy":
                values: Dict[str, Any] = {
                    "symbol": symbol,
                    "quantity": qty,
                    "price": price,
                    "can_sell": 0,
                    "buy_date": audit.market_day(),
                    "watch_id": order.get("watch_id"),
                }
                name = _position_name(symbol, self.engine)
                if name:
                    values["name"] = name
                portfolio_job.upsert_position(user_id, values, engine=self.engine)
                return
            current = portfolio_job.position(user_id, symbol, engine=self.engine)
            if not current:
                return
            held = _as_int(current.get("quantity"))
            cost = _as_float(current.get("cost_price"))
            remaining = max(0, held - qty)
            from fusion import db as fusion_db

            values: Dict[str, Any] = {
                "current_price": price,
                "can_sell": max(0, _as_int(current.get("can_sell")) - qty),
                "profit_loss": round((price - cost) * qty, 2) if cost else None,
                "profit_loss_pct": round((price - cost) / cost * 100, 2) if cost else None,
                "updated_at": fusion_db.now_iso(),
            }
            if remaining:
                values["quantity"] = remaining
                fusion_db.update_row(
                    portfolio_job.POSITION_TABLE, values, {"id": current["id"]}, engine=self.engine
                )
            else:
                portfolio_job.close_position(user_id, symbol, engine=self.engine)
        except Exception as exc:  # 持仓同步失败不撤单，委托事实以审计表为准
            logger.warning("成交后持仓同步失败：%s: %s", type(exc).__name__, exc)

    # ---------------------------------------------------------------- 撤单

    def cancel(self, user_id: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """撤单：只对未成交的挂单生效；撤单结果回写审计表状态。"""
        order_id = str(payload.get("order_id") or "").strip()
        if not order_id:
            raise _bad_request("缺少委托单号")
        trade = audit.find_by_order(order_id, user_id, engine=self.engine)
        if trade is None:
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="未找到该委托")
        if trade["status"] not in OPEN_STATUSES:
            raise _bad_request("该委托当前状态为「{}」，不能撤单".format(trade["status_label"]))

        chosen = broker_choice()
        # 通道模式只看审计行这一处真值判定；下面「模拟通道丢单」的处理复用它，不另写一套。
        mode = _trade_channel_mode(trade.get("is_sim"))
        built = build_broker(
            mode,
            account_id=str(user_id),
            cash=self._cash(user_id),
            positions={item["symbol"]: item for item in self._positions(user_id)},
            broker_name=chosen["broker_name"],
            base_url=chosen["base_url"],
        )
        unavailable = _connect_failed_reason(built["notice"])
        if unavailable:
            # 实盘连不上时撤单同样走不到券商侧：报不可用，不谎称「通道未接受撤单」。
            raise _unavailable(unavailable)
        notice = dict(built["notice"])
        if not built["broker"].cancel_order(order_id):
            if mode != "sim":
                raise _bad_request("通道未接受撤单，请稍后重试")
            # 模拟盘挂单只活在进程内存里，容器重启即清空；审计表里这张单已经无法再回到通道。
            # 此时按审计表撤回是唯一诚实的结果，不能把「内存丢单」说成「通道拒绝撤单」。
            notice["message"] = "该单已不在模拟通道内存中（模拟盘挂单只在进程内，重启即清空），按审计表标记撤单"
        audit.update_trade(trade["id"], {"status": "cancelled"}, engine=self.engine)
        return {
            "status": "success",
            "cancelled": True,
            "order_id": order_id,
            "trade": audit.get_trade(trade["id"], user_id, engine=self.engine),
            "notice": notice,
        }


__all__ = [
    "CAUSAL_LOOKBACK_DAYS",
    "DEFAULT_TRADE_LIMIT",
    "MAX_TRADE_LIMIT",
    "ORDER_VALIDITY",
    "PRICE_TYPES",
    "SIDES",
    "TRADING_SESSIONS",
    "TradingService",
]

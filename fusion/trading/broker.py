"""交易通道抽象：模拟盘与 MiniQMT 两套实现，9 个方法签名完全一致。

``SimulatorBroker`` 的存在意义是「没有券商环境也能全链路联调」：模拟盘在本地撮合，限价单
与市价单一律下单即成交（``filled``），成交价用下单层传进来的风控参考价；撤单只对未成交的
挂单生效（模拟盘正常路径不会再产生挂单）。

MiniQMT 走可选依赖：``xtquant`` 只支持 Windows，缺依赖时**不抛异常打断页面**，
由 :func:`build_broker` 降级成模拟盘并在 ``notice`` 里写明原因。
"""

from __future__ import annotations

import importlib
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Protocol, Tuple, runtime_checkable

#: 通道返回的状态码，与审计表状态列同一套取值。
STATUS_SUBMITTED = "submitted"
STATUS_FILLED = "filled"
STATUS_PARTIAL = "partially_filled"
STATUS_CANCELLED = "cancelled"
STATUS_REJECTED = "rejected"

#: 未成交、可撤单的状态集合。
OPEN_STATUSES: Tuple[str, ...] = (STATUS_SUBMITTED, STATUS_PARTIAL)

#: 模拟盘初始资金（只在展示账户时用，真实资金一律来自券商）。
SIM_INITIAL_CASH = 1000000.0

#: 券商枚举：键集合就是运营端「券商」下拉的全部选项（固定枚举，没有「其它（手填）」）。
#:
#: ``base_url`` 是这个券商**客户端数据目录**，不是 HTTP 地址：实盘走本地 ``xtquant``，
#: 全仓没有 ``BROKER_BASE_URL`` 的 HTTP 端点，xtquant 的 ``XtQuantTrader`` 要的是一个目录
#: （MiniQMT 安装目录下的 ``userdata_mini``）。填一个假的 URL 占位只会让人以为有网关可连。
#:
#: 出厂值是空串，不是 ``userdata_mini``：这一格的出厂语义是「没配就交给客户端自己的默认目录」，
#: 而 ``userdata_mini`` 是**相对路径**——真当目录传下去会被拼到进程的工作目录上，落到哪台机器
#: 上都不一样。典型目录那句提示由 ``description`` 承担（文案说清目录通常在哪、留空是什么意思），
#: 不进 ``base_url``，于是运营没表态时它也不会被写进配置值。
BROKERS: Dict[str, Dict[str, str]] = {
    "miniqmt": {
        "label": "MiniQMT（迅投）",
        "base_url": "",
        "description": (
            "MiniQMT 客户端的用户数据目录（迅投安装目录下的 userdata_mini），不是 HTTP 地址；"
            "留空按客户端默认目录查找。"
        ),
    },
}

#: 出厂券商：运营端「券商」下拉的默认取值，也是 ``build_broker`` 的默认券商。
DEFAULT_BROKER = "miniqmt"


class BrokerError(RuntimeError):
    """通道调用失败（参数不合法、通道不可用等）。"""


class BrokerUnavailable(BrokerError):
    """通道依赖缺失或未接通；调用方应如实报实盘不可用，不得静默降级为模拟盘。"""


@runtime_checkable
class BrokerProvider(Protocol):
    """券商通道统一接口（九方法），模拟盘与实盘实现必须签名一致。"""

    def connect(self, account_id: str) -> bool: ...

    def disconnect(self) -> bool: ...

    def get_account_info(self) -> Dict[str, Any]: ...

    def get_position(self, code: str) -> Optional[Dict[str, Any]]: ...

    def get_all_positions(self) -> List[Dict[str, Any]]: ...

    def buy_stock(
        self, code: str, qty: int, price: float, price_type: str = "limit"
    ) -> Dict[str, Any]: ...

    def sell_stock(
        self, code: str, qty: int, price: float, price_type: str = "limit"
    ) -> Dict[str, Any]: ...

    def cancel_order(self, order_id: str) -> bool: ...

    def get_orders(self, code: Optional[str] = None) -> List[Dict[str, Any]]: ...


def _lot(qty: Any) -> int:
    return int(float(qty))


@dataclass
class SimulatorBroker:
    """模拟盘通道：内存撮合，不触达任何真实券商接口。"""

    account_id: str = "SIM"
    cash: float = SIM_INITIAL_CASH
    positions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    connected: bool = False
    orders: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    _lock: Any = field(default_factory=lambda: __import__("threading").Lock(), repr=False)

    @property
    def kind(self) -> str:
        return "simulator"

    @property
    def is_sim(self) -> bool:
        return True

    def connect(self, account_id: str) -> bool:
        self.account_id = str(account_id or self.account_id)
        self.connected = True
        return True

    def disconnect(self) -> bool:
        self.connected = False
        return True

    def _market_value(self) -> float:
        total = 0.0
        for item in self.positions.values():
            total += float(item.get("quantity") or 0) * float(item.get("last_price") or item.get("cost_price") or 0.0)
        return round(total, 2)

    def get_account_info(self) -> Dict[str, Any]:
        market_value = self._market_value()
        return {
            "account_id": self.account_id,
            "account_type": "sim",
            "account_label": "模拟盘",
            "broker": self.kind,
            "connected": self.connected,
            "cash": round(float(self.cash), 2),
            "available": round(float(self.cash), 2),
            "market_value": market_value,
            "total_assets": round(float(self.cash) + market_value, 2),
            "position_count": len(self.positions),
        }

    def get_position(self, code: str) -> Optional[Dict[str, Any]]:
        item = self.positions.get(str(code))
        return dict(item) if item else None

    def get_all_positions(self) -> List[Dict[str, Any]]:
        return [dict(item) for item in self.positions.values()]

    def _record(self, side: str, code: str, qty: int, price: float, price_type: str) -> Dict[str, Any]:
        if qty <= 0:
            raise BrokerError("委托数量必须大于 0")
        if price <= 0:
            raise BrokerError("委托价格必须大于 0")
        # 本机撮合没有对手盘可等：限价与市价一律按「下单即成交」处理，成交价就是下单层
        # 传进来的风控参考价（限价单即委托价，市价单即实时参考价），不另编一个行情价。
        status = STATUS_FILLED
        # 单号必须跨进程重启不重复：模拟盘挂单只在内存里，进程内的自增序号一重启就从 1
        # 重新发号，会与审计表里留存的旧单号撞车。前缀保持 ``SIM``，后面接随机段。
        order_id = "SIM" + uuid.uuid4().hex[:20]
        with self._lock:
            self.orders[order_id] = {
                "order_id": order_id,
                "symbol": str(code),
                "side": side,
                "qty": qty,
                "price": round(float(price), 3),
                "price_type": price_type,
                "status": status,
                "filled_qty": qty,
                "is_sim": True,
            }
            self._apply_fill(side, str(code), qty, float(price))
        return dict(self.orders[order_id])

    def _apply_fill(self, side: str, code: str, qty: int, price: float) -> None:
        amount = round(qty * price, 2)
        item = self.positions.setdefault(
            code, {"symbol": code, "quantity": 0, "cost_price": 0.0, "last_price": price}
        )
        if side == "buy":
            self.cash = round(float(self.cash) - amount, 2)
            held = int(item.get("quantity") or 0)
            cost = float(item.get("cost_price") or 0.0)
            total_qty = held + qty
            item["cost_price"] = round((held * cost + qty * price) / total_qty, 4) if total_qty else price
            item["quantity"] = total_qty
        else:
            self.cash = round(float(self.cash) + amount, 2)
            item["quantity"] = max(0, int(item.get("quantity") or 0) - qty)
        item["last_price"] = price

    def buy_stock(self, code: str, qty: int, price: float, price_type: str = "limit") -> Dict[str, Any]:
        return self._record("buy", code, _lot(qty), float(price), str(price_type or "limit"))

    def sell_stock(self, code: str, qty: int, price: float, price_type: str = "limit") -> Dict[str, Any]:
        return self._record("sell", code, _lot(qty), float(price), str(price_type or "limit"))

    def cancel_order(self, order_id: str) -> bool:
        item = self.orders.get(str(order_id))
        if not item or item.get("status") not in OPEN_STATUSES:
            return False
        item["status"] = STATUS_CANCELLED
        return True

    def get_orders(self, code: Optional[str] = None) -> List[Dict[str, Any]]:
        items = [dict(item) for item in self.orders.values()]
        if code:
            items = [item for item in items if item.get("symbol") == str(code)]
        return items


@dataclass
class MiniQMTBroker:
    """实盘通道（MiniQMT / xtquant）。依赖缺失时由 :func:`build_broker` 拦下并降级。"""

    account_id: str = ""
    #: 客户端数据目录（``BROKERS["miniqmt"]["base_url"]``，不是 HTTP 地址）；空串按客户端默认目录。
    client_dir: str = ""
    connected: bool = False

    @property
    def kind(self) -> str:
        return "miniqmt"

    def _client_hint(self) -> str:
        """降级说明里的目录提示：配了就说配的，没配就明说按客户端默认目录。"""
        return self.client_dir or "客户端默认目录"

    @property
    def is_sim(self) -> bool:
        return False

    @staticmethod
    def probe() -> Dict[str, Any]:
        """探测 xtquant 是否可用；不可用时给出可直接展示的原因。"""
        try:
            importlib.import_module("xtquant.xttrader")
        except Exception as exc:  # 依赖缺失 / 非 Windows 平台都会走到这里
            return {
                "available": False,
                "reason": "xtquant 不可用（{}）：MiniQMT 仅支持 Windows 且需安装迅投客户端".format(
                    type(exc).__name__
                ),
            }
        return {"available": True, "reason": "xtquant 可用"}

    def connect(self, account_id: str) -> bool:
        probe = self.probe()
        if not probe["available"]:
            raise BrokerUnavailable(probe["reason"])
        raise BrokerUnavailable(
            "实盘通道尚未接通券商客户端（XtQuantTrader 数据目录：{}），当前只提供模拟盘".format(
                self._client_hint()
            )
        )

    def disconnect(self) -> bool:
        self.connected = False
        return True

    def _unavailable(self) -> Dict[str, Any]:
        raise BrokerUnavailable(
            "实盘通道未接通（{}）：请先在 Windows 机器运行 MiniQMT 并通过内网对接，"
            "XtQuantTrader 数据目录：{}".format(self.kind, self._client_hint())
        )

    def get_account_info(self) -> Dict[str, Any]:
        return self._unavailable()

    def get_position(self, code: str) -> Optional[Dict[str, Any]]:
        return self._unavailable()

    def get_all_positions(self) -> List[Dict[str, Any]]:
        return self._unavailable()

    def buy_stock(
        self, code: str, qty: int, price: float, price_type: str = "limit"
    ) -> Dict[str, Any]:
        return self._unavailable()

    def sell_stock(
        self, code: str, qty: int, price: float, price_type: str = "limit"
    ) -> Dict[str, Any]:
        return self._unavailable()

    def cancel_order(self, order_id: str) -> bool:
        return self._unavailable()

    def get_orders(self, code: Optional[str] = None) -> List[Dict[str, Any]]:
        return self._unavailable()


#: 进程级模拟盘通道缓存：同一账户复用同一通道，挂单与撤单才看得见彼此。
_SIM_CHANNELS: Dict[str, SimulatorBroker] = {}
_SIM_LOCK = threading.Lock()


def sim_channel(
    account_id: str,
    cash: float = SIM_INITIAL_CASH,
    positions: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> SimulatorBroker:
    """取该账户的模拟盘通道（无则建）；资金与持仓每次按台账刷新。"""
    key = str(account_id or "SIM")
    holdings = {str(code): dict(item) for code, item in (positions or {}).items()}
    with _SIM_LOCK:
        channel = _SIM_CHANNELS.get(key)
        if channel is None:
            channel = SimulatorBroker(account_id=key, cash=float(cash), positions=holdings)
            channel.connect(key)
            _SIM_CHANNELS[key] = channel
        else:
            channel.cash = float(cash)
            channel.positions = holdings
        return channel


def reset_sim_channels() -> None:
    """清空模拟盘通道缓存（测试与切换账户时使用）。"""
    with _SIM_LOCK:
        _SIM_CHANNELS.clear()


def sim_notice(reason: str = "", code: str = "xtquant_unavailable") -> Dict[str, Any]:
    """降级说明；页面据此显示「当前账户：模拟盘」并解释原因。

    ``code`` 说明降级原因归哪一类（依赖缺失 / 券商不在名单），只在有原因时才带出去。
    """
    return {
        "degraded": bool(reason),
        "code": code if reason else "",
        "message": reason
        or "模拟盘撮合：未连接真实券商，委托只在本地模拟成交，不产生任何资金变动。",
    }


def broker_spec(broker_name: str) -> Optional[Dict[str, str]]:
    """按名字取券商声明；空名与不在固定枚举里都答 ``None``。

    空名不是「没配置，用出厂那家」：运营端把这一项留空的语义就是「未选择」，拿
    :data:`DEFAULT_BROKER` 顶上会静默连到一家运营没选的券商（实盘模式下还会照常发单），
    与本函数的调用方承诺的「不静默当成默认券商」相反。默认券商只在调用方自己用
    ``broker_name=DEFAULT_BROKER`` 时生效，不由这里替人补。
    """
    name = str(broker_name or "").strip().lower()
    if not name:
        return None
    return BROKERS.get(name)


def _unknown_broker_reason(broker_name: str) -> str:
    """降级说明：空名说「未选择」，其余说「不在名单里」，两种都带上后果。

    两者都落到 ``broker_unknown``，但页面读到的第一句必须能分清是「运营没选」还是
    「填了一家没对接的」——降级以后还在连实盘的错觉，正是这一句要挡掉的东西。
    """
    name = str(broker_name or "").strip()
    if not name:
        return "未选择券商；已降级为模拟盘，委托不会发往真实券商"
    return "券商 {} 不在已对接名单（{}）内；已降级为模拟盘，委托不会发往真实券商".format(
        name, "、".join(BROKERS)
    )


#: ``build_broker`` 的说明码之一，含义与降级码相反：券商连不上时**不降级**，如实报实盘不可用。
#: 调用方见到 ``notice.degraded`` 且 ``notice.code`` 是这个值，必须拒绝下单。
BROKER_CONNECT_FAILED = "broker_connect_failed"


def build_broker(
    mode: str = "sim",
    account_id: str = "SIM",
    cash: float = SIM_INITIAL_CASH,
    positions: Optional[Mapping[str, Mapping[str, Any]]] = None,
    broker_name: str = DEFAULT_BROKER,
    base_url: Optional[str] = None,
) -> Dict[str, Any]:
    """按运行模式与券商构建通道；请求实盘但券商未选择 / 不在名单 / 依赖缺失时降级模拟盘并说明。

    实盘依赖在、``connect()`` 却失败的这一态**不降级**：仍返回该实盘通道实例、``mode`` 仍是
    ``live``、``is_sim`` 仍是 ``False``，只在 ``notice`` 里写明不可用（``degraded=True`` 且
    ``code=BROKER_CONNECT_FAILED``）——降级成模拟盘会把「一单都发不出去」说成「在模拟撮合」。

    ``broker_name`` 只认 :data:`BROKERS` 的键（固定枚举，没有「其它（手填）」），空串按
    「运营未选择」降级，不顶成 :data:`DEFAULT_BROKER`（那是本函数自己的默认参数，不是空值的语义）。

    ``base_url`` 是该券商的客户端数据目录，三种取值三个意思，空串不同时表示「没传」：

    - ``None``：调用方没表态，取 :data:`BROKERS` 里声明的目录。出厂声明是空串，所以这一态与
      下一态落到同一个目录（客户端默认目录），但两者在入参上仍然分开：判据就是
      ``base_url is None``，全函数没有一处把 ``None`` 改写成空串、也没有一处把空串顶回声明；
    - ``""``：调用方显式留空，**原样透传**给 :class:`MiniQMTBroker`，按客户端自己的默认目录
      （运营端「留空按客户端默认目录查找」就是这一态）；
    - 其余：用给的那个目录。
    """
    holdings: Dict[str, Dict[str, Any]] = {
        str(code): dict(item) for code, item in (positions or {}).items()
    }
    spec = broker_spec(broker_name)
    if str(mode).strip().lower() != "live":
        channel = sim_channel(account_id, cash=cash, positions=holdings)
        return {"broker": channel, "mode": "sim", "is_sim": True, "notice": sim_notice("")}

    if spec is None:
        fallback = sim_channel(account_id, cash=cash, positions=holdings)
        return {
            "broker": fallback,
            "mode": "sim",
            "is_sim": True,
            "notice": sim_notice(_unknown_broker_reason(broker_name), "broker_unknown"),
        }

    probe = MiniQMTBroker.probe()
    if probe["available"]:
        client_dir = str(spec["base_url"]) if base_url is None else str(base_url)
        broker = MiniQMTBroker(account_id=account_id, client_dir=client_dir)
        try:
            broker.connect(account_id)
        except BrokerUnavailable as exc:
            # 连不上就如实报不可用：不换模拟盘实例、不把 mode / is_sim 说成模拟撮合，
            # 前端与下单路径只凭这份 notice 就能拦住「以为在实盘、其实一单都发不出去」。
            return {
                "broker": broker,
                "mode": "live",
                "is_sim": False,
                "notice": {
                    "degraded": True,
                    "code": BROKER_CONNECT_FAILED,
                    "message": "券商连接失败，实盘不可用：{}".format(exc),
                },
            }
        return {
            "broker": broker,
            "mode": "live",
            "is_sim": False,
            "notice": {"degraded": False, "code": "", "message": "已连接券商 MiniQMT，委托将发往真实券商"},
        }

    fallback = sim_channel(account_id, cash=cash, positions=holdings)
    return {
        "broker": fallback,
        "mode": "sim",
        "is_sim": True,
        "notice": sim_notice("{}；已降级为模拟盘，委托不会发往真实券商".format(probe["reason"])),
    }


def new_client_order_id() -> str:
    """本地幂等号：同一次提交重试时复用，避免券商侧重复报单。"""
    return "FX" + uuid.uuid4().hex[:20]


__all__ = [
    "BROKERS",
    "BROKER_CONNECT_FAILED",
    "BrokerError",
    "BrokerProvider",
    "BrokerUnavailable",
    "DEFAULT_BROKER",
    "MiniQMTBroker",
    "OPEN_STATUSES",
    "SIM_INITIAL_CASH",
    "STATUS_CANCELLED",
    "STATUS_FILLED",
    "STATUS_PARTIAL",
    "STATUS_REJECTED",
    "STATUS_SUBMITTED",
    "SimulatorBroker",
    "broker_spec",
    "build_broker",
    "new_client_order_id",
    "reset_sim_channels",
    "sim_channel",
    "sim_notice",
]

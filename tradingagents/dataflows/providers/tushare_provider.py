"""Tushare 备用行情 provider：日线行情与由日线派生的技术指标。

定位：底座 ``cn_akshare`` 之后的**行情备选源**。只承担历史日线与由日线衍生的技术指标；
基本面 / 新闻 / 内部人交易不在本 provider 内实现，直接 ``NotImplementedError``
让 ``route_to_vendor()`` 立刻换源，不做无意义的重试。

配置（由运营端配置中心启动时注入；默认空 = 未启用，进程内不发任何网络请求）：

- ``FUSION_TUSHARE_TOKEN``：Tushare token

可选依赖：``tushare``（设计文档 §4.1.2 列为**可选**，未安装时本 provider 自动失效）。

字段与单位换算取自补强源 ``data_source_manager.py`` 的 tushare 分支：
``trade_date → date``、``vol`` 手 → 股（×100）、``amount`` 千元 → 元（×1000）。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd

from .base import BaseMarketDataProvider
from .tdx_provider import retry_on_failure  # 复用 W1 内部重试实现（不另建文件）

logger = logging.getLogger(__name__)

#: 与 ``cn_akshare`` 一致的指标白名单（stockstats 列名）。
INDICATOR_DESCRIPTIONS: Dict[str, str] = {
    "close_50_sma": "50 日均线（SMA）：中期趋势指标。",
    "close_200_sma": "200 日均线（SMA）：长期趋势基准。",
    "close_10_ema": "10 日指数均线（EMA）：短期动量参考。",
    "macd": "MACD：趋势与动量综合指标。",
    "macds": "MACD 信号线（Signal）。",
    "macdh": "MACD 柱状图（Histogram）。",
    "rsi": "RSI：衡量超买/超卖的动量指标。",
    "boll": "布林中轨（20 日均线）。",
    "boll_ub": "布林上轨。",
    "boll_lb": "布林下轨。",
    "atr": "ATR：真实波动幅度均值，用于波动与风控。",
    "vwma": "VWMA：成交量加权均线。",
    "mfi": "MFI：资金流量指标。",
}


def _env_str(name: str, default: str = "") -> str:
    """历史名字保留：现在只读上层注入的凭据，不再读环境变量。"""
    from .registry import read_credential

    return read_credential(name, default)


class TushareProvider(BaseMarketDataProvider):
    """Tushare 行情备选源（日线 + 由日线派生的技术指标）。"""

    PRIORITY = 20

    def __init__(self, token: Optional[str] = None, max_retries: int = 3) -> None:
        self._token_override = token
        self.max_retries = max(1, int(max_retries))
        self._api: Any = None

    # ── 基础属性 ──

    @property
    def name(self) -> str:
        return "tushare"

    @property
    def priority(self) -> int:
        return self.PRIORITY

    @property
    def token(self) -> str:
        raw = self._token_override
        if raw is None:
            raw = _env_str("FUSION_TUSHARE_TOKEN")
        return (raw or "").strip()

    @property
    def configured(self) -> bool:
        return bool(self.token)

    def health_check(self) -> bool:
        """配置齐全且 SDK 可用即视为健康；不做网络探测（token 有积分门槛）。"""
        if not self.configured:
            return False
        try:
            import tushare  # noqa: F401
        except ImportError:
            return False
        return True

    # ── 内部工具 ──

    def _pro(self) -> Any:
        if not self.configured:
            raise NotImplementedError("tushare 未配置 FUSION_TUSHARE_TOKEN，本 provider 不参与取数")
        if self._api is not None:
            return self._api
        try:
            import tushare as ts  # type: ignore
        except ImportError as exc:
            raise NotImplementedError(
                "tushare 未安装（可选依赖，见设计文档 §4.1.2）：uv pip install tushare"
            ) from exc
        ts.set_token(self.token)
        self._api = ts.pro_api()
        return self._api

    @staticmethod
    def _ts_code(symbol: str) -> str:
        raw = str(symbol or "").strip().upper()
        if "." in raw:
            code, market = raw.split(".", 1)
            return f"{code}.{market}"
        code = "".join(ch for ch in raw if ch.isdigit())
        if len(code) != 6:
            raise NotImplementedError(f"tushare 仅支持 A 股 6 位代码，收到：{symbol}")
        market = "SH" if code.startswith(("5", "6", "9")) else "BJ" if code.startswith(("4", "8")) else "SZ"
        return f"{code}.{market}"

    def _fetch_daily(self, symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
        api = self._pro()
        frame = api.daily(
            ts_code=self._ts_code(symbol),
            start_date=str(start_date).replace("-", ""),
            end_date=str(end_date).replace("-", ""),
        )
        if frame is None or frame.empty:
            return pd.DataFrame()
        out = frame.rename(
            columns={"trade_date": "Date", "open": "Open", "high": "High", "low": "Low",
                     "close": "Close", "vol": "Volume", "amount": "Amount"}
        )
        out["Date"] = pd.to_datetime(out["Date"], format="%Y%m%d", errors="coerce")
        out["Volume"] = pd.to_numeric(out["Volume"], errors="coerce") * 100      # 手 → 股
        out["Amount"] = pd.to_numeric(out["Amount"], errors="coerce") * 1000    # 千元 → 元
        keep = ["Date", "Open", "High", "Low", "Close", "Volume", "Amount"]
        out = out[[column for column in keep if column in out.columns]]
        return out.dropna(subset=["Date"]).sort_values("Date").reset_index(drop=True)

    # ── 底座抽象方法 ──

    def get_stock_data(self, symbol: str, start_date: str, end_date: str) -> str:
        frame = retry_on_failure(max_retries=self.max_retries, base_delay=0.5)(
            self._fetch_daily
        )(symbol, start_date, end_date)
        if frame.empty:
            raise NotImplementedError(
                f"tushare 未返回 {symbol} 在 {start_date}~{end_date} 的日线，交给 vendor 链下一源"
            )
        out = frame.copy()
        out["Dividends"] = 0.0
        out["Stock Splits"] = 0.0
        out["Date"] = pd.to_datetime(out["Date"]).dt.strftime("%Y-%m-%d")
        header = f"# Stock data for {symbol} from {start_date} to {end_date}\n"
        header += f"# Total records: {len(out)}\n"
        header += f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
        return header + out.to_csv(index=False)

    def get_indicators(
        self, symbol: str, indicator: str, curr_date: str, look_back_days: int
    ) -> str:
        if indicator not in INDICATOR_DESCRIPTIONS:
            raise ValueError(
                f"Indicator {indicator} is not supported. "
                f"Please choose from: {list(INDICATOR_DESCRIPTIONS)}"
            )
        from stockstats import wrap

        curr_dt = datetime.strptime(curr_date, "%Y-%m-%d")
        start_dt = curr_dt - pd.Timedelta(days=max(look_back_days, 260))
        frame = retry_on_failure(max_retries=self.max_retries, base_delay=0.5)(
            self._fetch_daily
        )(symbol, start_dt.strftime("%Y-%m-%d"), curr_date)
        if frame.empty:
            raise NotImplementedError(f"tushare 未返回 {symbol} 的日线，无法计算 {indicator}")

        ind_frame = frame.rename(columns={"Date": "date", "Open": "open", "High": "high",
                                         "Low": "low", "Close": "close", "Volume": "volume"})
        ind_frame = ind_frame[["date", "open", "high", "low", "close", "volume"]].copy()
        ind_frame = ind_frame.sort_values("date").reset_index(drop=True)
        series = wrap(ind_frame)[indicator]

        values: Dict[str, str] = {}
        for index, value in enumerate(series):
            key = pd.to_datetime(ind_frame["date"].iloc[index]).strftime("%Y-%m-%d")
            values[key] = "N/A" if pd.isna(value) else str(value)

        lines: List[str] = []
        begin = curr_dt - pd.Timedelta(days=look_back_days)
        cursor = curr_dt
        while cursor >= begin:
            key = cursor.strftime("%Y-%m-%d")
            lines.append(f"{key}: {values.get(key, 'N/A')}")
            cursor -= pd.Timedelta(days=1)
        return (
            f"## {indicator} 指标值（{begin.strftime('%Y-%m-%d')} 至 {curr_date}）：\n\n"
            + "\n".join(lines)
            + "\n\n"
            + INDICATOR_DESCRIPTIONS[indicator]
        )

    def get_fundamentals(self, ticker: str, curr_date: str = None) -> str:
        self._pro()
        raise NotImplementedError("tushare 备选源不承载基本面，由 vendor 链下一源承接")

    def get_balance_sheet(
        self, ticker: str, freq: str = "quarterly", curr_date: str = None
    ) -> str:
        self._pro()
        raise NotImplementedError("tushare 备选源不承载资产负债表，由 vendor 链下一源承接")

    def get_cashflow(self, ticker: str, freq: str = "quarterly", curr_date: str = None) -> str:
        self._pro()
        raise NotImplementedError("tushare 备选源不承载现金流量表，由 vendor 链下一源承接")

    def get_income_statement(
        self, ticker: str, freq: str = "quarterly", curr_date: str = None
    ) -> str:
        self._pro()
        raise NotImplementedError("tushare 备选源不承载利润表，由 vendor 链下一源承接")

    def get_news(self, ticker: str, start_date: str, end_date: str) -> str:
        self._pro()
        raise NotImplementedError("tushare 备选源不承载新闻，由 vendor 链下一源承接")

    def get_global_news(self, curr_date: str, look_back_days: int = 7, limit: int = 50) -> str:
        self._pro()
        raise NotImplementedError("tushare 备选源不承载全球新闻，由 vendor 链下一源承接")

    def get_insider_transactions(self, symbol: str, curr_date: str = None) -> str:
        self._pro()
        raise NotImplementedError("tushare 备选源不承载内部人交易，由 vendor 链下一源承接")

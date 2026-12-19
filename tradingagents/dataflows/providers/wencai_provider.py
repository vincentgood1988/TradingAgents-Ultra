"""问财（iWencai）选股 provider：自然语言选股查询，供选股引擎直接调用。

定位：底座没有自然语言选股能力，本 provider 把补强源的问财通道
（``utils/pywencai_helper.py`` + ``utils/iwencai_browser.py`` 的登录态口径）
收成一个 provider，由 M1 的选股引擎直接调用；行情类目由 ``route_to_vendor()``
按 vendor 链走，不在本 provider 内另建降级。

配置（由运营端配置中心启动时注入；默认空 = 未启用，进程内不发任何网络请求）：

- ``FUSION_WENCAI_COOKIE``：问财登录态 Cookie（设计文档 §7.4 标注「可选，无则匿名」，
  本 provider 以「显式配置才算启用」为准，避免默认对第三方站点发请求）

可选依赖：``pywencai``（设计文档 §4.1.2 列为 M1 必需，随 M1 落地安装）。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

import requests

from .base import BaseMarketDataProvider
from .tdx_provider import patch_requests, retry_on_failure  # 复用 W1 内部实现（不另建文件）

logger = logging.getLogger(__name__)


def _env_str(name: str, default: str = "") -> str:
    """历史名字保留：现在只读上层注入的凭据，不再读环境变量。"""
    from .registry import read_credential

    return read_credential(name, default)


class WencaiProvider(BaseMarketDataProvider):
    """问财自然语言选股通道；只承载选股查询，行情/基本面/新闻一律快速失败。"""

    PRIORITY = 30
    DEFAULT_LIMIT = 50

    def __init__(self, cookie: Optional[str] = None, max_retries: int = 2, timeout: float = 30.0) -> None:
        self._cookie_override = cookie
        self.max_retries = max(1, int(max_retries))
        self.timeout = timeout
        self._session = patch_requests(
            requests.Session(), timeout=timeout, use_proxy=True, source="wencai"
        )

    # ── 基础属性 ──

    @property
    def name(self) -> str:
        return "wencai"

    @property
    def priority(self) -> int:
        return self.PRIORITY

    @property
    def cookie(self) -> str:
        raw = self._cookie_override
        if raw is None:
            raw = _env_str("FUSION_WENCAI_COOKIE")
        return (raw or "").strip()

    @property
    def configured(self) -> bool:
        return bool(self.cookie)

    def health_check(self) -> bool:
        """配置齐全且 SDK 可用即视为健康；不对第三方站点发探测请求。"""
        if not self.configured:
            return False
        try:
            import pywencai  # noqa: F401
        except ImportError:
            return False
        return True

    # ── 内部工具 ──

    def _require_ready(self) -> Any:
        if not self.configured:
            raise NotImplementedError("wencai 未配置 FUSION_WENCAI_COOKIE，本 provider 不参与取数")
        try:
            import pywencai  # type: ignore
        except ImportError as exc:
            raise NotImplementedError(
                "pywencai 未安装（M1 必需依赖，见设计文档 §4.1.2）：uv pip install pywencai"
            ) from exc
        self._bind_pywencai_session(pywencai)
        return pywencai

    def _bind_pywencai_session(self, pywencai: Any) -> None:
        """把 pywencai 内部使用的 ``rq`` 指向本 provider 打了补丁的会话。

        pywencai 不接收自定义 Session，但它所有请求都走模块内的 ``rq.request(...)``；
        改这一个引用后，默认头 / 超时 / 代理注入都落在 ``patch_requests`` 同一处，
        不再另写一套请求包装。绑定失败不阻断查询，只留一条 debug。
        """
        try:
            from pywencai import wencai as _impl
        except Exception as exc:  # noqa: BLE001 - SDK 布局变化不能阻断取数
            logger.debug("pywencai 内部模块不可用，代理粘贴不上：%s", type(exc).__name__)
            return
        if getattr(_impl, "rq", None) is not self._session:
            _impl.rq = self._session

    def _call_pywencai(self, question: str, limit: int) -> Any:
        pywencai = self._require_ready()
        return pywencai.get(query=question, loop=False, cookie=self.cookie)

    # ── 选股入口（供 M1 复用） ──

    def query_rows(self, question: str, limit: int = DEFAULT_LIMIT) -> List[Dict[str, Any]]:
        """执行一次问财查询，返回标准化后的行列表（NaN → None，数值保持原样）。"""
        text = str(question or "").strip()
        if not text:
            raise ValueError("问财查询语句不能为空")
        fetch = retry_on_failure(max_retries=self.max_retries, base_delay=1.0)(self._call_pywencai)
        frame = fetch(text, limit)
        if frame is None:
            raise NotImplementedError(f"问财未返回「{text}」的结果（登录态可能失效）")
        return _to_records(frame, limit)

    def query(self, question: str, limit: int = DEFAULT_LIMIT) -> str:
        """执行一次问财查询，返回 ``{"question":.., "count":.., "rows":[..]}`` 的 JSON 字符串。"""
        records = self.query_rows(question, limit=limit)
        return json.dumps(
            {"question": str(question).strip(), "count": len(records), "rows": records},
            ensure_ascii=False,
        )

    # ── 底座抽象方法：本 provider 只做选股，其余快速失败 ──

    def get_stock_data(self, symbol: str, start_date: str, end_date: str) -> str:
        self._require_ready()
        raise NotImplementedError("wencai 只提供选股查询，行情由 vendor 链其他源承接")

    def get_indicators(
        self, symbol: str, indicator: str, curr_date: str, look_back_days: int
    ) -> str:
        self._require_ready()
        raise NotImplementedError("wencai 不计算技术指标，由 vendor 链其他源承接")

    def get_fundamentals(self, ticker: str, curr_date: str = None) -> str:
        self._require_ready()
        raise NotImplementedError("wencai 不提供基本面数据，由 vendor 链其他源承接")

    def get_balance_sheet(
        self, ticker: str, freq: str = "quarterly", curr_date: str = None
    ) -> str:
        self._require_ready()
        raise NotImplementedError("wencai 不提供资产负债表，由 vendor 链其他源承接")

    def get_cashflow(self, ticker: str, freq: str = "quarterly", curr_date: str = None) -> str:
        self._require_ready()
        raise NotImplementedError("wencai 不提供现金流量表，由 vendor 链其他源承接")

    def get_income_statement(
        self, ticker: str, freq: str = "quarterly", curr_date: str = None
    ) -> str:
        self._require_ready()
        raise NotImplementedError("wencai 不提供利润表，由 vendor 链其他源承接")

    def get_news(self, ticker: str, start_date: str, end_date: str) -> str:
        self._require_ready()
        raise NotImplementedError("wencai 不提供新闻数据，由 vendor 链其他源承接")

    def get_global_news(self, curr_date: str, look_back_days: int = 7, limit: int = 50) -> str:
        self._require_ready()
        raise NotImplementedError("wencai 不提供全球新闻，由 vendor 链其他源承接")

    def get_insider_transactions(self, symbol: str, curr_date: str = None) -> str:
        self._require_ready()
        raise NotImplementedError("wencai 不提供内部人交易数据，由 vendor 链其他源承接")


def _to_records(frame: Any, limit: int) -> List[Dict[str, Any]]:
    """把 pywencai 返回的 DataFrame / dict / list 统一成行列表。"""
    if hasattr(frame, "to_dict"):
        try:
            records = frame.head(max(1, int(limit))).to_dict(orient="records")
        except Exception:  # DataFrame 之外的对象（如 dict）单独处理
            records = None
        if records is not None:
            return [_clean_row(row) for row in records]
    if isinstance(frame, dict):
        return [_clean_row(frame)]
    if isinstance(frame, list):
        return [_clean_row(row) for row in frame[: max(1, int(limit))] if isinstance(row, dict)]
    raise NotImplementedError(f"问财返回结构无法识别：{type(frame).__name__}")


def _clean_row(row: Dict[str, Any]) -> Dict[str, Any]:
    cleaned: Dict[str, Any] = {}
    for key, value in row.items():
        if value is None:
            cleaned[str(key)] = None
            continue
        try:
            if value != value:  # NaN
                cleaned[str(key)] = None
                continue
        except Exception:
            pass
        if hasattr(value, "item"):
            try:
                value = value.item()
            except Exception:
                pass
        cleaned[str(key)] = value
    return cleaned

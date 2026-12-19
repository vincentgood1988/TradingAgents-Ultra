"""三年日线历史回补（逐只拉取 → 写 ``fusion_daily_kline``）。

口径与硬约束：

- 时间跨度 :data:`YEARS` 年：结束日取最近一个已收盘交易日，起始日为其三年前同一天；
- 每只标的两路各取一次：价格序列不复权（开高低收、昨收、量额、换手率），涨跌幅取前复权
  序列的「涨跌幅」一列；两路按交易日对齐，前复权缺某天就把该天置空并记进失败标的说明，
  不许拿不复权价格反推；
- 按标的切分片（默认 :data:`DEFAULT_SHARD_SIZE` 只一片），一片一条事务；写入走唯一键
  upsert，已存在的行连同涨跌幅一起覆盖；
- 每片跑完把状态写进 ``fusion_daily_backfill_shard``。分片键带取数版本
  :data:`FETCH_VERSION`：版本一变旧进度就匹配不上，整批自动重跑，不靠手工清表；
  当前版本状态为 ``done`` 的片重跑时跳过，有失败标的的片记为 ``partial``、下次重试；
- 单只失败只记进失败清单，单片的写库异常只回滚该片，都不中断整批，跑完在汇总里报出；
- 每片报「写入行数 + 失败标的数」，全部跑完报总计与全表读数。

本模块不自带定时循环；触发方式由调用方决定（本卡为人工执行）。
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import date
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import text

from fusion import db
from fusion.picker.base import normalize_symbol
from fusion.trading_days import normalize_trade_date, resolve_trade_date

from . import daily_store

logger = logging.getLogger(__name__)

#: 回补时间跨度（年）：结束日往前推三年同日。
YEARS = 3

#: 默认单片标的数；片内一次事务提交。
DEFAULT_SHARD_SIZE = 50

#: 取数版本：口径变化时加一。版本写进分片键，旧版本写下的 ``done`` 进度不再匹配，
#: 整批自动重跑，不靠手工清表或删进度记录。v1 的涨跌幅取的是不复权序列，
#: v2 起价格取不复权、涨跌幅取前复权。
FETCH_VERSION = 2

#: 分片进度表：一片一行，当前取数版本下 ``done`` 的片重跑时跳过。
STATE_TABLE = "fusion_daily_backfill_shard"

STATUS_DONE = "done"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"

STATE_COLUMNS: Sequence[str] = (
    "shard_key",
    "status",
    "row_count",
    "failed_count",
    "failed_symbols",
    "started_at",
    "finished_at",
)

STATE_DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_daily_backfill_shard (
        shard_key      VARCHAR(191) NOT NULL,
        status         VARCHAR(16) NOT NULL,
        row_count      INTEGER NOT NULL DEFAULT 0,
        failed_count   INTEGER NOT NULL DEFAULT 0,
        failed_symbols TEXT,
        started_at     VARCHAR(191),
        finished_at    VARCHAR(191),
        PRIMARY KEY (shard_key)
    )
    """,
)

#: akshare ``stock_zh_a_hist`` 的真实列名。价格列缺列直接判该标的失败；
#: 涨跌幅列只从前复权那一路要求，缺了同样判失败。
HIST_DATE = "日期"
HIST_SYMBOL = "股票代码"
HIST_OPEN = "开盘"
HIST_HIGH = "最高"
HIST_LOW = "最低"
HIST_CLOSE = "收盘"
HIST_PCT = "涨跌幅"
HIST_CHANGE = "涨跌额"
HIST_VOLUME = "成交量"
HIST_AMOUNT = "成交额"
HIST_TURNOVER = "换手率"

#: 不复权价格序列必须带的列。
REQUIRED_PRICE_COLUMNS = (
    HIST_DATE,
    HIST_OPEN,
    HIST_HIGH,
    HIST_LOW,
    HIST_CLOSE,
    HIST_VOLUME,
    HIST_AMOUNT,
    HIST_TURNOVER,
)

#: 前复权序列只用两列：日期对齐 + 涨跌幅本身。
REQUIRED_PCT_COLUMNS = (
    HIST_DATE,
    HIST_PCT,
)


def ensure_schema(engine: Any = None) -> Any:
    """建日线表与分片进度表；同一引擎只下发一次。"""
    daily_store.ensure_schema(engine=engine)
    return db.ensure_schema(STATE_DDL, engine=engine)


def _records(table: Any) -> List[Dict[str, Any]]:
    """把 DataFrame / 行字典列表统一成行字典列表；拿不到行就返回空表。"""
    if table is None:
        return []
    to_dict = getattr(table, "to_dict", None)
    if callable(to_dict):
        try:
            rows = to_dict("records")
        except Exception:
            return []
        return [dict(row) for row in rows if isinstance(row, Mapping)]
    if isinstance(table, Mapping):
        return [dict(table)]
    if isinstance(table, (list, tuple)):
        return [dict(row) for row in table if isinstance(row, Mapping)]
    return []


def daily_rows(
    prices: Any, pct_table: Any, symbol: str = ""
) -> List[Dict[str, Any]]:
    """把两路历史行情对齐成 :data:`daily_store.COLUMNS` 形状的行。

    ``prices`` 是不复权序列，价格、昨收、量额、换手率全从这一路取；``pct_table`` 是
    前复权序列，只取「涨跌幅」一列，前复权价本身不入库。两路按交易日对齐：某天没有
    前复权涨跌幅就把该天置空，不许拿不复权价格反推。``pct_table`` 传 ``None`` 表示这一路
    整条取数失败，全部置空（调用方会把这些标的记进失败清单等下次重试）。

    价格序列缺列、或前复权序列缺「涨跌幅」列，直接抛 ``ValueError``（该标的记为失败）：
    宁可让一只标的上报，也不许悄悄写出只有价格的行。单行日期或收盘读不出时跳过该行。
    """
    rows = _records(prices)
    if not rows:
        return []
    columns = set(rows[0])
    missing = [name for name in REQUIRED_PRICE_COLUMNS if name not in columns]
    if missing:
        raise ValueError(f"历史日线缺少列：{','.join(missing)}")

    pct_by_day: Dict[str, Optional[float]] = {}
    if pct_table is not None:
        pct_rows = _records(pct_table)
        if pct_rows:
            pct_columns = set(pct_rows[0])
            missing = [name for name in REQUIRED_PCT_COLUMNS if name not in pct_columns]
            if missing:
                raise ValueError(f"前复权日线缺少列：{','.join(missing)}")
        for row in pct_rows:
            day = normalize_trade_date(row.get(HIST_DATE))
            if day:
                pct_by_day[day] = db.finite_number(row.get(HIST_PCT))

    normalized: List[Dict[str, Any]] = []
    for row in rows:
        day = normalize_trade_date(row.get(HIST_DATE))
        close = db.finite_number(row.get(HIST_CLOSE))
        if not day or close is None:
            continue
        code = normalize_symbol(row.get(HIST_SYMBOL)) or symbol
        if not code:
            continue
        change = db.finite_number(row.get(HIST_CHANGE))
        normalized.append(
            {
                "symbol": code,
                "trade_date": day,
                "open_price": db.finite_number(row.get(HIST_OPEN)),
                "high_price": db.finite_number(row.get(HIST_HIGH)),
                "low_price": db.finite_number(row.get(HIST_LOW)),
                "close_price": close,
                "prev_close": close - change if change is not None else None,
                "pct_chg": pct_by_day.get(day),
                "volume": db.finite_number(row.get(HIST_VOLUME)),
                "amount": db.finite_number(row.get(HIST_AMOUNT)),
                "turnover_rate": db.finite_number(row.get(HIST_TURNOVER)),
            }
        )
    return normalized


class _Gateway:
    """akshare 的唯一注入点：测试替换 :attr:`_module` 或整个 gateway。"""

    _module: Any = None

    @classmethod
    def module(cls) -> Any:
        if cls._module is None:
            import akshare as ak

            cls._module = ak
        return cls._module

    @classmethod
    def market_symbols(cls) -> List[str]:
        """全市场代码：现价表（同一来源，一次请求）。"""
        table = cls.module().stock_zh_a_spot_em()
        codes = []
        for row in _records(table):
            code = normalize_symbol(row.get("代码"))
            if code:
                codes.append(code)
        return codes

    @classmethod
    def price_table(cls, symbol: str, start: str, end: str) -> Any:
        """单只不复权价格序列；``start`` / ``end`` 为 ``YYYY-MM-DD``。"""
        return cls.module().stock_zh_a_hist(
            symbol=symbol,
            period="daily",
            start_date=str(start).replace("-", ""),
            end_date=str(end).replace("-", ""),
            adjust="",
        )

    @classmethod
    def pct_table(cls, symbol: str, start: str, end: str) -> Any:
        """单只前复权序列：只取它的「涨跌幅」一列，价格不从这里入库。"""
        return cls.module().stock_zh_a_hist(
            symbol=symbol,
            period="daily",
            start_date=str(start).replace("-", ""),
            end_date=str(end).replace("-", ""),
            adjust="qfq",
        )


def _three_year_window(end_date: str) -> Tuple[str, str]:
    """结束日 →（三年前同日, 结束日），均为 ``YYYY-MM-DD``。"""
    end = date.fromisoformat(normalize_trade_date(end_date))
    try:
        start = end.replace(year=end.year - YEARS)
    except ValueError:  # 2 月 29 日：三年前没有这一天，退到 2 月 28 日
        start = end.replace(year=end.year - YEARS, day=28)
    return start.isoformat(), end.isoformat()


def _shard_key(chunk: Sequence[str]) -> str:
    """分片键：取数版本 + 首尾代码；按代码排序后切片，键稳定、可读。

    版本进键就是版本失效机制：口径一改，旧版本写下的 ``done`` 行匹配不上新键，
    这些片自然被视为未完成而重跑，不需要人去清表或删进度。
    """
    return f"v{FETCH_VERSION}|{chunk[0]}:{chunk[-1]}"


class BackfillService:
    """三年回补执行器：注入 gateway（取数）与 engine（写库）。"""

    def __init__(self, gateway: Any = None, engine: Any = None) -> None:
        self.gateway = gateway if gateway is not None else _Gateway
        self.engine = engine

    def window(self, end_date: Optional[str] = None) -> Tuple[str, str]:
        """回流补区间；未指定结束日时取最近一个已收盘交易日。"""
        return _three_year_window(end_date or resolve_trade_date())

    def symbols(self) -> List[str]:
        """全市场标的：归一、去重、排序。"""
        codes = {normalize_symbol(code) for code in self.gateway.market_symbols()}
        return sorted(code for code in codes if code)

    def run(
        self,
        symbols: Optional[Iterable[str]] = None,
        *,
        shard_size: int = DEFAULT_SHARD_SIZE,
        force: bool = False,
        end_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """跑回补：返回本次汇总（片数、写入行数、失败清单与全表读数）。

        ``force`` 为真时忽略已完成标记，重跑全部片（upsert 保证行数不变）。
        """
        if shard_size < 1:
            raise ValueError("shard_size 至少为 1")
        start, end = self.window(end_date)
        if symbols is None:
            symbols = self.symbols()
        codes = sorted({normalize_symbol(code) for code in symbols})
        codes = [code for code in codes if code]
        ensure_schema(engine=self.engine)
        logger.info(
            "回补取数版本 v%d：分片键带版本前缀，旧版本进度一律视为未完成",
            FETCH_VERSION,
        )

        chunks = [
            codes[index : index + shard_size]
            for index in range(0, len(codes), shard_size)
        ]
        summary: Dict[str, Any] = {
            "start_date": start,
            "end_date": end,
            "shards": len(chunks),
            "ran": 0,
            "skipped": 0,
            "failed_shards": [],
            "rows_written": 0,
            "failed_symbols": [],
        }
        for chunk in chunks:
            key = _shard_key(chunk)
            if not force and self._status(key) == STATUS_DONE:
                summary["skipped"] += 1
                logger.info("分片 %s（取数版本 v%d）已完成，跳过", key, FETCH_VERSION)
                continue

            started = db.now_iso()
            try:
                rows, failed = self._fetch(chunk, start, end)
                written = daily_store.write_rows(rows, engine=self.engine)
                self._mark(
                    key,
                    STATUS_PARTIAL if failed else STATUS_DONE,
                    written,
                    failed,
                    started=started,
                )
            except Exception as exc:  # noqa: BLE001 - 一片失败不许拖垮整批
                summary["failed_shards"].append(key)
                logger.error(
                    "分片 %s 失败，本片回滚，其余片继续：%s: %s",
                    key,
                    type(exc).__name__,
                    exc,
                )
                self._mark_failed(key, started)
                continue
            summary["ran"] += 1
            summary["rows_written"] += written
            summary["failed_symbols"].extend(failed)
            logger.info(
                "分片 %s 写入 %d 行，失败标的 %d 只%s",
                key,
                written,
                len(failed),
                f"：{','.join(failed)}" if failed else "",
            )

        stats = daily_store.table_stats(engine=self.engine)
        summary.update(
            table_rows=stats["rows"],
            first_date=stats["first_date"],
            last_date=stats["last_date"],
            table_symbols=stats["symbols"],
        )
        logger.info(
            "回补汇总：片 %d（执行 %d / 跳过 %d / 失败 %d），本次写入 %d 行，"
            "失败标的 %d 只；全表 %d 行，%s ~ %s，%d 只标的",
            summary["shards"],
            summary["ran"],
            summary["skipped"],
            len(summary["failed_shards"]),
            summary["rows_written"],
            len(summary["failed_symbols"]),
            summary["table_rows"],
            summary["first_date"],
            summary["last_date"],
            summary["table_symbols"],
        )
        return summary

    def _fetch(
        self, chunk: Sequence[str], start: str, end: str
    ) -> Tuple[List[Dict[str, Any]], List[str]]:
        """逐只取一片：返回（行, 失败代码）。

        每只标的两路各取一次；单只任一路异常只记失败，不向上抛。价格取到了但前复权
        整条失败时，价格行照写、涨跌幅全部置空，该标的仍记进失败清单等下次重试；
        价格行里某天缺前复权涨跌幅，只置空该天，同样记进失败清单。
        """
        rows: List[Dict[str, Any]] = []
        failed: List[str] = []
        for code in chunk:
            try:
                prices = self.gateway.price_table(code, start, end)
            except Exception as exc:  # noqa: BLE001 - 单只失败不中断整批，最后汇总
                failed.append(code)
                logger.warning(
                    "标的 %s 取不复权价格失败：%s: %s", code, type(exc).__name__, exc
                )
                continue

            pct_table: Any = None
            try:
                pct_table = self.gateway.pct_table(code, start, end)
            except Exception as exc:  # noqa: BLE001 - 涨跌幅整条缺就全部置空，价格照写
                logger.warning(
                    "标的 %s 取前复权涨跌幅失败，本只涨跌幅全部置空：%s: %s",
                    code,
                    type(exc).__name__,
                    exc,
                )

            try:
                symbol_rows = daily_rows(prices, pct_table, code)
            except Exception as exc:  # noqa: BLE001 - 列缺失算该只失败
                failed.append(code)
                logger.warning(
                    "标的 %s 历史日线不可用：%s: %s", code, type(exc).__name__, exc
                )
                continue

            rows.extend(symbol_rows)
            missing = [row["trade_date"] for row in symbol_rows if row["pct_chg"] is None]
            if missing:
                failed.append(code)
                logger.warning(
                    "标的 %s 有 %d 天缺前复权涨跌幅，已置空：%s",
                    code,
                    len(missing),
                    ",".join(missing[:10]) + ("…" if len(missing) > 10 else ""),
                )
        return rows, failed

    def increment(self, start: str, end: str) -> int:
        """按给定窗口补数，返回写入行数：补的是本地最新到应有交易日之间的缺口。

        与 :meth:`run` 的区别只有两点：窗口由调用方给定（通常是最近一个交易日），
        不按三年窗口切片，也不读写 ``fusion_daily_backfill_shard`` 的进度键——进度键
        不含日期，拿它判「今天补过没有」会永远跳过。逐只取数、对齐与 upsert 全部复用
        本类既有实现，不新增第二套取数入口。
        """
        first = normalize_trade_date(start)
        last = normalize_trade_date(end)
        if not first or not last or first > last:
            return 0
        symbols = self.symbols()
        if not symbols:
            return 0
        rows, failed = self._fetch(symbols, first, last)
        written = daily_store.write_rows(rows, engine=self.engine)
        if failed:
            logger.warning(
                "窗口 %s~%s 补数有 %d 只失败，其余已写入", first, last, len(failed)
            )
        return written

    def _status(self, key: str) -> str:
        row = db.fetch_one(
            f"SELECT status FROM {STATE_TABLE} WHERE shard_key = :key",
            {"key": key},
            engine=self.engine,
        )
        return str((row or {}).get("status") or "")

    def _mark_failed(self, key: str, started: str) -> None:
        """落一片的失败标记；落不上（多半是库也连不上）只记日志，下次仍会重跑。"""
        try:
            self._mark(key, STATUS_FAILED, 0, [], started=started)
        except Exception as exc:  # noqa: BLE001 - 标记失败不改变「本片没跑成」这个事实
            logger.warning("分片 %s 的失败标记也写不进去：%s: %s", key, type(exc).__name__, exc)

    def _mark(
        self,
        key: str,
        status: str,
        row_count: int,
        failed: Sequence[str],
        *,
        started: str,
    ) -> None:
        """落一片的状态：``done`` 才会被下次跳过，``partial`` 下次重试。"""
        target = self.engine if self.engine is not None else db.get_engine()
        statement = db.upsert_sql(
            STATE_TABLE, STATE_COLUMNS, conflict_columns=("shard_key",)
        )
        payload = {
            "shard_key": key,
            "status": status,
            "row_count": int(row_count),
            "failed_count": len(failed),
            "failed_symbols": db.dump_json(list(failed)),
            "started_at": started,
            "finished_at": db.now_iso(),
        }
        with target.begin() as conn:
            conn.execute(text(statement), payload)


def main(argv: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """人工触发入口：``python -m fusion.market.backfill [--symbols ...]``。"""
    parser = argparse.ArgumentParser(description="三年日线历史回补")
    parser.add_argument("--symbols", help="逗号分隔；不给就是全市场")
    parser.add_argument("--shard-size", type=int, default=DEFAULT_SHARD_SIZE)
    parser.add_argument("--end-date", help="结束日 YYYY-MM-DD；缺省取最近交易日")
    parser.add_argument("--force", action="store_true", help="忽略已完成标记重跑")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    codes = args.symbols.split(",") if args.symbols else None
    summary = BackfillService().run(
        codes,
        shard_size=args.shard_size,
        force=args.force,
        end_date=args.end_date,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""把东财行业板块与成分股灌进本地映射表（线上只读这两张表，不调东财实时接口）。

行业归属是慢变数据，所以落库；本脚本只在能访问东财的机器上跑（线上 6401 出口被封）。

用法：
    .venv/bin/python scripts/sync_industry_map.py
    .venv/bin/python scripts/sync_industry_map.py --limit 3   # 冒烟：只同步前 3 个板块

口径：
- 板块列表取 ``ak.stock_board_industry_name_em()``，每个板块的成分股取
  ``ak.stock_board_industry_cons_em(symbol=板块名)``。
- 每个板块一段事务：板块行按板块名 upsert，成分股先按板块名删净再插入；重复跑不产生
  重复行，板块调出的标的也不会留在表里。
- 单板块取数失败只记日志并继续；跑完打印成功板块数 / 失败板块数 / 写入行数。
- 没有失败退出码 0，有失败退出码 1（便于 cron 察觉，直接重跑即可）。
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fusion import db  # noqa: E402  —— 先补 sys.path，脚本从仓库根的 venv 直接执行也能导入
from fusion.picker import industry_map_store as store
from fusion.picker.base import normalize_symbol

logger = logging.getLogger(__name__)

BOARD_NAME_KEYS = ("板块名称", "name")
BOARD_CODE_KEYS = ("板块代码", "code")
SYMBOL_KEYS = ("代码", "股票代码", "code")


def _records(table: Any) -> List[Dict[str, Any]]:
    """DataFrame / 行字典列表统一成行字典列表；认不出的形状按空表处理。"""
    if table is None:
        return []
    to_dict = getattr(table, "to_dict", None)
    if callable(to_dict):
        try:
            rows = to_dict("records")
        except Exception:
            logger.warning("表格转行字典失败，按空表处理", exc_info=True)
            return []
        return [dict(row) for row in rows if isinstance(row, Mapping)]
    if isinstance(table, Mapping):
        return [dict(table)]
    if isinstance(table, (list, tuple)):
        return [dict(row) for row in table if isinstance(row, Mapping)]
    return []


def _text(row: Mapping[str, Any], keys: Iterable[str]) -> str:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def fetch_boards(ak: Any) -> List[Tuple[str, str]]:
    """东财行业板块列表：``[(板块名, 板块代码)]``，没有名字的行跳过。"""
    boards: List[Tuple[str, str]] = []
    for row in _records(ak.stock_board_industry_name_em()):
        name = _text(row, BOARD_NAME_KEYS)
        if name:
            boards.append((name, _text(row, BOARD_CODE_KEYS)))
    return boards


def fetch_constituents(ak: Any, board: str) -> set:
    """指定板块的成分股六位代码集合。"""
    codes = set()
    for row in _records(ak.stock_board_industry_cons_em(symbol=board)):
        code = normalize_symbol(_text(row, SYMBOL_KEYS))
        if code:
            codes.add(code)
    return codes


def write_board(engine: Any, board: str, board_code: str, codes: Iterable[str]) -> int:
    """覆盖写一个板块：板块行 upsert + 成分股整块替换，返回写入的成分股行数。"""
    symbols = sorted(set(codes))
    with engine.begin() as conn:
        conn.execute(
            text(
                db.upsert_sql(
                    store.BOARD_TABLE,
                    (store.BOARD_NAME_COLUMN, store.BOARD_CODE_COLUMN),
                    conflict_columns=(store.BOARD_NAME_COLUMN,),
                )
            ),
            {store.BOARD_NAME_COLUMN: board, store.BOARD_CODE_COLUMN: board_code},
        )
        conn.execute(
            text(
                f"DELETE FROM {store.MEMBER_TABLE} "
                f"WHERE {store.MEMBER_NAME_COLUMN} = :board_name"
            ),
            {"board_name": board},
        )
        if symbols:
            conn.execute(
                text(
                    f"INSERT INTO {store.MEMBER_TABLE} "
                    f"({store.MEMBER_NAME_COLUMN}, {store.MEMBER_SYMBOL_COLUMN}) "
                    "VALUES (:board_name, :symbol)"
                ),
                [{"board_name": board, "symbol": symbol} for symbol in symbols],
            )
    return len(symbols)


def sync(ak: Any = None, engine: Any = None, limit: Optional[int] = None) -> Dict[str, int]:
    """同步全部（或前 ``limit`` 个）板块，返回三个计数；单板块失败不中断。"""
    akshare = ak if ak is not None else _akshare()
    target = engine if engine is not None else db.get_engine()
    store.ensure_schema(target)

    boards = fetch_boards(akshare)
    if not boards:
        raise RuntimeError("行业板块列表返回空表，未写入任何板块")
    if limit is not None:
        boards = boards[: max(0, int(limit))]

    ok = failed = rows = 0
    for name, code in boards:
        try:
            codes = fetch_constituents(akshare, name)
            # 空表可能是接口抖动：不能拿它覆盖已有成分股，否则整块被删空且看不出异常。
            if not codes:
                raise RuntimeError("成分股返回空表")
            rows += write_board(target, name, code, codes)
            ok += 1
        except Exception as exc:  # noqa: BLE001 - 单板块失败只记日志，继续下一个
            failed += 1
            logger.warning("板块 %s 同步失败：%s: %s", name, type(exc).__name__, exc)
    return {"boards_ok": ok, "boards_failed": failed, "rows": rows}


def _akshare() -> Any:
    import akshare

    return akshare


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="同步东财行业板块与成分股到本地映射表")
    parser.add_argument("--limit", type=int, default=None, help="只同步前 N 个板块（冒烟用）")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        summary = sync(limit=args.limit)
    except Exception as exc:  # noqa: BLE001 - 板块列表都取不到时打印原因后退出
        logger.error("行业映射同步失败：%s: %s", type(exc).__name__, exc)
        return 1
    print(f"成功板块数: {summary['boards_ok']}")
    print(f"失败板块数: {summary['boards_failed']}")
    print(f"写入行数: {summary['rows']}")
    return 1 if summary["boards_failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

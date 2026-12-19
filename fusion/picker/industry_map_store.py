"""行业板块与成分股映射表：线上解析行业条件只读这里，不再调东财实时接口。

行业归属是慢变数据（东财一年调整一两次），所以落成本地两张表：

- :data:`BOARD_TABLE`：板块名 + 板块代码，板块名唯一；
- :data:`MEMBER_TABLE`：板块名 + 六位代码，复合主键。

两张表的建表语句是本模块的 :data:`DDL`，生产由 ``sql/init.sql`` 建好；数据由
``scripts/sync_industry_map.py`` 在能访问东财的机器上灌入。线上只读，不写。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Set

from sqlalchemy import text

from fusion import db

from .base import normalize_symbol

logger = logging.getLogger(__name__)

BOARD_TABLE = "fusion_industry_board"
BOARD_NAME_COLUMN = "board_name"
BOARD_CODE_COLUMN = "board_code"

MEMBER_TABLE = "fusion_industry_member"
MEMBER_NAME_COLUMN = "board_name"
MEMBER_SYMBOL_COLUMN = "symbol"

DDL = (
    """
    CREATE TABLE IF NOT EXISTS fusion_industry_board (
        board_name VARCHAR(64) NOT NULL,
        board_code VARCHAR(32) NOT NULL,
        PRIMARY KEY (board_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fusion_industry_member (
        board_name VARCHAR(64) NOT NULL,
        symbol     VARCHAR(10) NOT NULL,
        PRIMARY KEY (board_name, symbol)
    )
    """,
)


def ensure_schema(engine: Any = None) -> Any:
    """把两张映射表建起来（幂等）：取数脚本与测试用，线上由 ``sql/init.sql`` 建。"""
    return db.ensure_schema(DDL, engine)


def load_industry_map(engine: Any = None) -> Dict[str, Set[str]]:
    """整张映射表读成 ``{板块名: {六位代码}}``；表不存在或表为空都返回 ``{}``。

    只有「表不存在」与「表为空」收敛成空字典：连接断、权限不足这类读不到的情况原样
    抛出，由调用方报取数失败，不伪装成「映射表没初始化」。
    """
    target = engine if engine is not None else db.get_engine()
    with target.begin() as conn:
        if not db.table_exists(conn, MEMBER_TABLE):
            logger.warning("行业成分股映射表 %s 不存在，行业条件无法解析", MEMBER_TABLE)
            return {}
        rows = conn.execute(
            text(f"SELECT {MEMBER_NAME_COLUMN}, {MEMBER_SYMBOL_COLUMN} FROM {MEMBER_TABLE}")
        ).fetchall()

    mapping: Dict[str, Set[str]] = {}
    for row in rows:
        name = str(row[0] or "").strip()
        code = normalize_symbol(row[1])
        if name and code:
            mapping.setdefault(name, set()).add(code)
    return mapping

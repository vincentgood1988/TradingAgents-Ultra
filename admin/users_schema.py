"""``users`` 表的只读检查：库里缺哪些列，只读不改库。

列清单照抄建库脚本 ``sql/init.sql`` 的 ``users`` 表，与 ``api/database.py`` 的 ``UserDB``
同一份 27 列：建库脚本是唯一真源，这里只用于判断一个库是否已经具备全部列。
库结构由 ``sql/init.sql`` / ``Base.metadata.create_all`` 建出来，没有运行期补列这条路径。
"""

from __future__ import annotations

from typing import Any, List, Tuple

from fusion import db as fusion_db

TABLE = "users"

#: ``sql/init.sql`` 里 ``users`` 表的 27 列，顺序与脚本一致。
COLUMNS: Tuple[str, ...] = (
    "id",
    "email",
    "is_active",
    "created_at",
    "updated_at",
    "last_login_at",
    "last_login_ip",
    "email_report_enabled",
    "wecom_report_enabled",
    "phone",
    "nickname",
    "role",
    "permissions",
    "is_deleted",
    "password_hash",
    "password_updated_at",
    "must_change_password",
    "failed_login_count",
    "locked_until",
    "totp_secret_encrypted",
    "totp_enabled",
    "token_version",
    "invite_code",
    "inviter_user_id",
    "registered_at",
    "register_channel",
    "commission_ratio_bp_override",
)


def column_names() -> List[str]:
    """``users`` 表应有的列名，顺序同建库脚本。"""
    return list(COLUMNS)


def _table_exists(conn: Any, name: str) -> bool:
    return fusion_db.table_exists(conn, name)


def _columns(conn: Any) -> List[str]:
    return fusion_db.column_names(conn, TABLE)


def missing_columns(engine: Any) -> List[str]:
    """当前库还缺哪些列；表不存在时返回全部列名。"""
    with engine.begin() as conn:
        if not _table_exists(conn, TABLE):
            return column_names()
        present = set(_columns(conn))
    return [name for name in column_names() if name not in present]


def is_ready(engine: Any) -> bool:
    return not missing_columns(engine)


__all__ = [
    "COLUMNS",
    "TABLE",
    "column_names",
    "is_ready",
    "missing_columns",
]

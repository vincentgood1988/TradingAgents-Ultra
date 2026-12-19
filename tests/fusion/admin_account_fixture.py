"""运营端测试共用的账号落库与表结构读数，避免各测试文件各写一份。"""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy import text

from admin import rbac

STAMP = "2026-03-12 09:41:00.000000"


def insert_user(engine, **values):
    """直接落一行账号：接口层的读写用例不必先跑一遍创建流程。"""
    row = {
        "id": values.pop("id", str(uuid4())),
        "email": values.pop("email", f"user-{uuid4().hex[:8]}@example.com"),
        "is_active": values.pop("is_active", 1),
        "is_deleted": values.pop("is_deleted", 0),
        "role": values.pop("role", rbac.ROLE_USER),
        "permissions": values.pop("permissions", None),
        "created_at": values.pop("created_at", STAMP),
        "updated_at": values.pop("updated_at", STAMP),
        "must_change_password": values.pop("must_change_password", 0),
        "totp_enabled": values.pop("totp_enabled", 0),
        "token_version": values.pop("token_version", 0),
        **values,
    }
    with engine.begin() as conn:
        conn.execute(
            text(f"INSERT INTO users ({', '.join(row)}) VALUES ({', '.join(':' + name for name in row)})"),
            row,
        )
    return row["id"]


def grant_admin(engine, email: str, role, permissions=None) -> None:
    """把一行运营账号改成指定角色与权限点；行不存在时补一行。

    运营端身份只认 ``admin_accounts``：往 ``users`` 表里写同邮箱行不会影响运营端判定。
    """
    from admin import accounts_schema

    payload = {"role": role, "permissions": permissions}
    if accounts_schema.get(email, engine=engine) is not None:
        accounts_schema.update(email, payload, engine=engine)
        return
    accounts_schema.insert(accounts_schema.new_row(email, **payload), engine=engine)


def insert_row(engine, table: str, row: dict) -> dict:
    """按字典整行落库：列名与取值都由调用方给，夹具只负责拼一条 INSERT。"""
    with engine.begin() as conn:
        conn.execute(
            text(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(':' + name for name in row)})"),
            row,
        )
    return row


def insert_defaults(engine, table: str, defaults: dict, overrides: dict, key: str = "id") -> str:
    """按「默认行 + 覆盖值」落一行，返回主键；夹具只写默认数据，拼装交给这里。"""
    row = {**defaults, **overrides}
    insert_row(engine, table, row)
    return str(row[key])


#: 读表结构的两个入口都走 ``information_schema``：MySQL 没有 ``PRAGMA table_info`` /
#: ``PRAGMA index_list``，列序按 ``ORDINAL_POSITION`` 复原，索引按名字去重。
COLUMNS_SQL = (
    "SELECT column_name FROM information_schema.columns "
    "WHERE table_schema = DATABASE() AND table_name = :table ORDER BY ordinal_position"
)
INDEXES_SQL = (
    "SELECT DISTINCT index_name FROM information_schema.statistics "
    "WHERE table_schema = DATABASE() AND table_name = :table ORDER BY index_name"
)


def columns_of(engine, table="users"):
    with engine.begin() as conn:
        return [row[0] for row in conn.execute(text(COLUMNS_SQL), {"table": table}).fetchall()]


def indexes_of(engine, table):
    with engine.begin() as conn:
        return [row[0] for row in conn.execute(text(INDEXES_SQL), {"table": table}).fetchall()]


__all__ = ["STAMP", "columns_of", "grant_admin", "indexes_of", "insert_defaults", "insert_row", "insert_user"]

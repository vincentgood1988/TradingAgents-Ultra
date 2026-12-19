#!/usr/bin/env python3
"""把参数表里的引导超管字段搬进 ``admin_accounts``，随后删掉 ``admin.super.*`` 这组键。

迁移只做三件事：按前缀读出遗留键、按邮箱落一行、删掉整组键。
同邮箱已有运营账号时原样保留、只删遗留键；重复执行不重复插入，也不覆盖任何账号。
没有遗留键时一行都不改——脚本可以在每次部署后无条件跑一遍。

摘要里两个条数分开口径：``keys_to_delete`` 是「真跑会删几个键」，预演与真跑都报；
``keys_deleted`` 是「这次真删掉了几个」，预演恒为 0。遗留角色原样留在 ``role.legacy``，
真正写进新表的是 ``role.effective``（过 ``rbac.normalize_role``）；两者不同时
``role.normalized`` 为真，改了什么在摘要里点得出来。缺 ``admin.super.role`` 时按
``rbac.ROLE_USER`` 落库（``role.missing`` 为真，``warnings`` 点名），不给最高权限。

用法：
  .venv/bin/python scripts/migrate_admin_super.py              # 用应用自己的库
  .venv/bin/python scripts/migrate_admin_super.py --dry-run    # 只报会发生什么
  .venv/bin/python scripts/migrate_admin_super.py --url mysql+pymysql://…
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from admin import accounts_schema  # noqa: E402
from admin import rbac  # noqa: E402
from admin import store  # noqa: E402

PREFIX = "admin.super."
KEY_EMAIL = PREFIX + "email"
KEY_ROLE = PREFIX + "role"
KEY_PASSWORD_HASH = PREFIX + "password_hash"
KEY_TOTP_SECRET = PREFIX + "totp_secret"
KEY_TOTP_ENABLED = PREFIX + "totp_enabled"
KEY_MUST_CHANGE = PREFIX + "must_change_password"
KEY_FAILED_COUNT = PREFIX + "failed_count"
KEY_LOCKED_UNTIL = PREFIX + "locked_until"
KEY_TOKEN_VERSION = PREFIX + "token_version"

#: 缺 ``admin.super.role`` 时落最低权限：缺值不许比错值更宽松。
MISSING_ROLE = rbac.ROLE_USER

REASON_NO_LEGACY = "no_legacy_keys"
REASON_NO_EMAIL = "legacy_email_missing"
REASON_INSERTED = "inserted"
REASON_PRESENT = "account_exists"
REASON_ROLE_MISSING = "legacy_role_missing"


def _truthy(raw: Any) -> bool:
    return str(raw if raw is not None else "").strip().lower() in ("1", "true", "yes", "on")


def _as_int(raw: Any) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return 0


def legacy_keys(engine: Any = None) -> Dict[str, str]:
    """参数表里 ``admin.super.`` 开头的键值；表不存在时按空处理。"""
    return store.config_get_many(PREFIX, engine=engine)


def role_from_legacy(values: Dict[str, str]) -> Tuple[str, str]:
    """遗留角色 →（原值, 归一键值）。

    遗留值可能是手改过的 ``admin`` / ``root`` 这类不在 ``rbac.ROLES`` 里的写法。写进新表之前
    必须过 :func:`rbac.normalize_role`：授权那一侧只认 ``ROLES``，其余一律当 ``user``，
    原样搬过去就会在授权时被静默降级，账面上还看不出差别。归一结果与遗留值不同时由调用方
    写进返回摘要，点名原值与归一键值——不静默改，也不假装没发生。

    键缺失或写成空值时落 :data:`MISSING_ROLE`（最低权限），不是最高权限：这份配置只写了
    邮箱、没写角色，凭它造出超管等于凭空提权；与错值同口径降级，由摘要里的 ``missing`` 点名。
    """
    raw = (values.get(KEY_ROLE) or "").strip()
    if not raw:
        return "", MISSING_ROLE
    return raw, rbac.normalize_role(raw)


def row_from_legacy(values: Dict[str, str], email: str) -> Dict[str, Any]:
    """遗产字段 → 一行运营账号；口令散列与动态口令密文原样搬，不解密也不重算。

    角色取归一后的键值（:func:`role_from_legacy` 的第二项），与授权判定同一口径。
    """
    return accounts_schema.new_row(
        email,
        role=role_from_legacy(values)[1],
        permissions=None,
        password_hash=values.get(KEY_PASSWORD_HASH) or None,
        totp_secret=values.get(KEY_TOTP_SECRET) or None,
        totp_enabled=1 if _truthy(values.get(KEY_TOTP_ENABLED)) else 0,
        must_change_password=1 if _truthy(values.get(KEY_MUST_CHANGE)) else 0,
        failed_count=_as_int(values.get(KEY_FAILED_COUNT)),
        locked_until=values.get(KEY_LOCKED_UNTIL) or None,
        token_version=_as_int(values.get(KEY_TOKEN_VERSION)),
    )


def migrate(engine: Any = None, *, dry_run: bool = False) -> Dict[str, Any]:
    """搬一次遗留键；返回本次读到、写入与删除了什么。"""
    target = accounts_schema.ensure_tables(engine)
    values = legacy_keys(target)
    email = (values.get(KEY_EMAIL) or "").strip().lower()
    summary: Dict[str, Any] = {
        "email": email,
        "legacy_keys": sorted(values),
        "inserted": False,
        "keys_deleted": 0,
        "keys_to_delete": 0,
        "dry_run": dry_run,
        "reason": REASON_NO_LEGACY,
        "warnings": [],
    }
    if not values:
        return summary
    if not email:
        summary["reason"] = REASON_NO_EMAIL
        return summary

    legacy_role, role = role_from_legacy(values)
    missing_role = not legacy_role
    summary["role"] = {
        "legacy": legacy_role,
        "effective": role,
        "normalized": role != legacy_role,
        "missing": missing_role,
    }
    if missing_role:
        summary["warnings"].append(f"{REASON_ROLE_MISSING}: 缺 {KEY_ROLE}，按 {role} 落库")
    # 预演与真跑同一个口径：真跑会把遗留键整组删掉，预演要在动手之前就报出这个条数，
    # 否则操作者拿 ``--dry-run`` 判风险时读到的是「什么都不删」的假读数。
    summary["keys_to_delete"] = len(values)

    if accounts_schema.get(email, engine=target) is None:
        if dry_run:
            summary["inserted"] = True
            summary["reason"] = REASON_INSERTED
            return summary
        summary["inserted"] = accounts_schema.insert(row_from_legacy(values, email), engine=target)
        summary["reason"] = REASON_INSERTED if summary["inserted"] else REASON_PRESENT
    else:
        summary["reason"] = REASON_PRESENT

    if not dry_run:
        summary["keys_deleted"] = sum(
            1 for key in sorted(values) if store.config_delete(key, engine=target)
        )
    return summary


def _engine_from_url(url: Optional[str]) -> Any:
    """命令行指定库时现建一个引擎；不指定就交给应用自己的引擎。"""
    if not url:
        return None
    from sqlalchemy import create_engine

    return create_engine(url)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="把 admin_config 的引导超管搬进 admin_accounts")
    parser.add_argument("--dry-run", action="store_true", help="只报会发生什么，不写库")
    parser.add_argument("--url", default="", help="库连接串；缺省用应用自己的引擎")
    options = parser.parse_args(argv)
    engine = _engine_from_url(options.url or None)
    try:
        summary = migrate(engine, dry_run=options.dry_run)
    finally:
        if engine is not None:
            engine.dispose()
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

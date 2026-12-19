"""顶层测试的公共夹具：真 MySQL 临时库。

``mysql_scratch`` 定义在 ``tests/fusion/conftest.py``（24 个文件在用）；
顶层测试同样要开临时库，这里把它注册到 ``tests/`` 作用域，避免各文件各写一份。
"""

from datetime import datetime, timezone
from uuid import uuid4

from tests.fusion.conftest import mysql_scratch, temporary_mysql_database  # noqa: F401


def create_user_token(email_prefix: str) -> str:
    """在默认库中按前缀建一个可用用户，返回其访问令牌。"""
    from api.database import UserDB, get_db_ctx, init_db
    from api.services import auth_service

    init_db()
    email = auth_service.normalize_email(f"{email_prefix}-{uuid4().hex[:8]}@test.com")
    now = datetime.now(timezone.utc)
    with get_db_ctx() as db:
        user = auth_service.get_user_by_email(db, email)
        if not user:
            user = UserDB(
                id=str(uuid4()),
                email=email,
                is_active=True,
                created_at=now,
                updated_at=now,
                last_login_at=now,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
    return auth_service.create_access_token(user)

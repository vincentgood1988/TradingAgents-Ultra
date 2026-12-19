"""小时桶与日桶的共用助手：配额相关的用例文件都从这里取，不各写一份。

抬开小时桶的覆盖值、抬开动作、按额度读日桶、以及「同一份载荷连发两次」的前 / 中 / 后读数，
以及选股那条链路上的公共脚手架（路由常量、服务替身、一次性客户端、真库用户与引擎夹具），
都只有这一份实现。文件名以下划线开头，pytest 不会把它当测试文件收集；各用例文件直接
import 名称本身，不再把测试文件当模块互相引用——收集顺序、循环依赖、单跑一个文件的行为
都不再取决于别的文件。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from importlib import import_module
from types import SimpleNamespace
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from admin import quota_store
from api.fusion import deps
from api.fusion.router import router as fusion_router
from fusion import db as fusion_db
from fusion.config import registry, reload_config

#: 把小时桶抬到触不到顶的覆盖值：100 是运营端允许的上限，等于「本小时不限」。
HOURLY_OFF: Dict[str, str] = {
    "FUSION_FREE_ANALYSIS_HOURLY": "100",
    "FUSION_FREE_PICKER_HOURLY": "100",
}


def hourly_off() -> None:
    """把小时桶抬开：写运营端同一条覆盖层，收尾由用例文件自己的清理夹具负责。

    从用例体里调用而不是做成夹具：有的文件建库时就会清一次覆盖层并重读配置，
    夹具先后顺序没写进代码，「先抬开再被清掉」这种失败只在跑起来之后才看得见。
    """
    registry.save_overrides(HOURLY_OFF)
    reload_config()


def day_rows(engine: Any, user_id: str) -> List[Tuple[str, int]]:
    """该用户当日各额度的（kind, used）：直接查库，不经被测代码的封装。"""
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                f"SELECT kind, used FROM {quota_store.TABLE} "
                "WHERE user_id = :user_id AND usage_date = :usage_date ORDER BY kind"
            ),
            {"user_id": user_id, "usage_date": quota_store.usage_date()},
        ).all()
    return [(str(row[0]), int(row[1])) for row in rows]


def used_of(engine: Any, user_id: str, kind: str = quota_store.KIND_PICKER) -> int:
    """该用户当日某一类额度的已用次数；没有行就是 0。"""
    return dict(day_rows(engine, user_id)).get(kind, 0)


class Ladder(NamedTuple):
    """连跑两次的读数：日桶与小时桶各三级，另加两次响应。"""

    before: int
    middle: int
    after: int
    hour_before: int
    hour_middle: int
    hour_after: int
    first: Any
    second: Any


def same_payload_twice(
    *,
    client: Any,
    url: str,
    payload: Dict[str, Any],
    engine: Any,
    user_id: str,
    kind: str,
) -> Ladder:
    """同一份载荷连发两次，按序读日桶与小时桶的前 / 中 / 后读数。"""
    before = used_of(engine, user_id, kind)
    hour_before = quota_store.used_in_hour(user_id, kind)
    first = client.post(url, json=payload)
    middle = used_of(engine, user_id, kind)
    hour_middle = quota_store.used_in_hour(user_id, kind)
    second = client.post(url, json=payload)
    after = used_of(engine, user_id, kind)
    hour_after = quota_store.used_in_hour(user_id, kind)
    return Ladder(before, middle, after, hour_before, hour_middle, hour_after, first, second)


# ── 选股那条链路的公共脚手架 ──────────────────────────────

PICKER_URL = "/v1/fusion/picker/run"

picker_module = import_module("api.fusion.stock_picker")


class _PickerStub:
    """选股服务替身：``failure`` 为空就回结果，否则原样抛出它，不发任何外部请求。"""

    def __init__(self) -> None:
        self.failure: Optional[Exception] = None

    async def run(self, **_kwargs: Any) -> Dict[str, Any]:
        if self.failure is not None:
            raise self.failure
        return {"items": [], "count": 0, "source": "stub", "parsed": {"badges": []}}


def picker_client(user_id: str, stub: _PickerStub) -> TestClient:
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(
        id=user_id, email=f"{user_id}@example.com", is_active=True
    )
    app.dependency_overrides[picker_module.get_picker_service] = lambda: stub
    return TestClient(app)


def readout(label: str, before: int, after: int, response: Any) -> None:
    """把请求前后的读数打出来：判据要的是原始读数，不只是断言通过。"""
    print(f"\n[{label}] HTTP {response.status_code} | used 请求前={before} 请求后={after}")


def seed_mysql_user(engine: Any, user_id: str, *, own_key: bool = False, days_ago: float = 0.0) -> str:
    """在真库里造一个免费期内的用户；``own_key`` 另造一条模型 Key 配置行。"""
    now = datetime.now(timezone.utc)
    stamp = (now - timedelta(days=days_ago)).isoformat()
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
        conn.execute(
            text(
                "INSERT INTO users (id, email, is_active, created_at, registered_at) "
                "VALUES (:id, :email, 1, :now, :stamp)"
            ),
            {"id": user_id, "email": f"{user_id}@example.com", "now": now.replace(tzinfo=None), "stamp": stamp},
        )
        conn.execute(text("DELETE FROM user_llm_configs WHERE user_id = :id"), {"id": user_id})
        if own_key:
            conn.execute(
                text("INSERT INTO user_llm_configs (user_id, api_key_encrypted) VALUES (:id, :key)"),
                {"id": user_id, "key": "encrypted-key"},
            )
    return user_id


@pytest.fixture
def mysql_quota(mysql_engine):
    """把融合层的全局引擎指到真 MySQL：接口里的计次与退款都落到这台库的同张表。"""
    quota_store.reset_ready()
    fusion_db.set_engine(mysql_engine)
    quota_store.ensure(mysql_engine)
    registry.clear_overrides()
    reload_config()
    with mysql_engine.begin() as conn:
        conn.execute(text(f"DELETE FROM {quota_store.TABLE}"))
        conn.execute(text("DELETE FROM users"))
        conn.execute(text("DELETE FROM user_llm_configs"))
    try:
        yield mysql_engine
    finally:
        registry.clear_overrides()
        reload_config()
        fusion_db.set_engine(None)
        quota_store.reset_ready()
